import asyncio
import base64
import contextlib
import inspect
import logging
from collections.abc import Coroutine, Generator
from typing import Any, override
from uuid import UUID

from aiohttp import ClientError, ClientSession
from chip.clusters.ClusterObjects import ClusterAttributeDescriptor, ClusterCommand
from chip.clusters.Objects import ClosureControl, Identify, OperationalCredentials, OperationalState
from majordom_integration_sdk import (
    STABLE_RUN,
    AbstractController,
    CommandRejectedError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    IntegrationError,
    IntegrationUnavailableError,
    InvalidCommandError,
    Need,
    NoSettings,
    PeripheralChange,
    Platform,
)
from majordom_integration_sdk.capabilities import BLE_ROUTER, BLEDiscoveryInfo, BLERouter
from majordom_integration_sdk.schemas.base import NonEmptyStr
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import CredentialsType, Discovery, ParameterState, ProvidedCredentials
from majordom_integration_sdk.schemas.event import DeviceParameterChange
from majordom_integration_sdk.schemas.parameter import ParameterDataType, ParameterRole, ParameterVisibility
from matter_server.client.exceptions import InvalidState, NotConnected, TransportError
from matter_server.client.models.node import MatterNode
from matter_server.common.errors import NodeNotExists, NodeNotReady, NodeNotResolving, SDKStackError, UnknownError
from matter_server.common.models import CommissionableNodeData, EventType, MatterNodeData

from majordom_matter.ble_delegate import MatterServerBLEDelegate
from majordom_matter.client import MatterClient

from .exceptions import MatterUnexpectedError
from .mapper import MatterMapper
from .matter_spec import (
    CLOSURE_MAIN_STATE,
    COMMAND_WRITTEN_ATTRIBUTES,
    MAIN_PARAMETER_BY_CLUSTER,
    WRITE_COMMANDS,
    AttributeKey,
    DefaultParams,
    MainParameterSpec,
)
from .model import (
    MatterDevice,
    MatterDeviceState,
    MatterParameter,
    MatterParameterIntegrationData,
    MatterParameterState,
    MatterParameterTypeEnum,
)


@contextlib.contextmanager
def _server_call(call: str) -> Generator[None]:
    """A call matterjs-server answers. python-matter-server cancels every one still waiting once matterjs-server goes
    away (or Matter stops): such a cancel, one nobody asked of the task, is a lost connection."""
    try:
        yield
    except asyncio.CancelledError:
        if (task := asyncio.current_task()) and task.cancelling():
            raise
        raise IntegrationUnavailableError(f"The connection to matterjs-server ended during {call}") from None


UNSAVED_PAIRING_TIMEOUT = (
    120.0  # seconds a paired node waits for the Hub to save and fetch it before it is offered again
)
_DAC_ATTEMPTS = 2
_DAC_REQUEST = OperationalCredentials.Commands.CertificateChainRequest(
    certificateType=OperationalCredentials.Enums.CertificateChainTypeEnum(1)  # the DAC
)
_DAC_RETRY_DELAY = 1.0


class MatterController(AbstractController[MatterDevice, MatterParameter, NoSettings, MatterDeviceState]):
    """Bridges the Hub to Matter devices through a Matter controller server (matterjs-server).

    matterjs-server owns the Matter fabric and commissioning, over the hub's Bluetooth
    (`MatterServerBLEDelegate`), or an adapter of its own when no Bluetooth router runs, and a Thread
    border router; this controller adapts it to the Hub's AbstractController contract, talking to it
    over its WebSocket API. On-network devices are discovered via matterjs-server; BLE-only
    commissionable devices are discovered via the Bluetooth router, or, with an adapter of its own,
    found by matterjs-server from the pairing code entered. See readme.md.
    """

    # matter: matterjs-server's base URL (its API at /ws, its BLE proxy at /ble);
    # ble: the router, which MatterServerBLEDelegate lends matterjs-server for commissioning
    needs = [Need("matter", ["matter-server"]), BLE_ROUTER(is_required=False)]

    _matter_client: MatterClient | None = None  # once connected, until stop()
    _matter_client_session: ClientSession
    _majordom_descoveries: dict[UUID, Discovery]
    _mapper: MatterMapper

    # Matter commissionable BLE service (spec 5.4.2.5.6) — devices in commissioning mode advertise
    # this service + its service-data payload. discover_commissionable_nodes only surfaces IP/mDNS
    # devices, so BLE-only devices (a factory-fresh bulb not yet on any network) are discovered here
    # via the Bluetooth router instead.
    _MATTER_COMMISSIONABLE_SERVICE = UUID("0000fff6-0000-1000-8000-00805f9b34fb")

    _RECONNECT_DELAY = 1.0  # doubles per attempt until a connection holds, up to _RECONNECT_DELAY_MAX
    _RECONNECT_DELAY_MAX = 30.0
    _UNREACHABLE_AFTER = 15.0  # of outage before the user hears of it: a container recreated on purpose is back by then
    # matterjs-server shows a fresh node available before its first subscription is up, and removes a node without
    # one locally only, leaving the device holding our fabric. Measured to subscription: Thread 1.6-1.8 s, IP < 0.1 s
    _NEW_NODE_SETTLE = 3.0
    # an outage is over only once a reconnect held this long, so drops in a row add up: a matterjs-server that sends its
    # node list and drops every time is reported
    _STABLE_CONNECTION = STABLE_RUN
    # what an outage raises: matterjs-server away, refusing the connection, or dropping it before it spoke
    _CONNECTION_ERRORS = (TransportError, NotConnected, InvalidState, IntegrationUnavailableError, ClientError, OSError)
    # what send_command hands on as the device or matterjs-server not answering
    _DEVICE_UNREACHABLE_ERRORS = (NodeNotReady, NodeNotResolving, SDKStackError)
    _SERVER_UNAVAILABLE_ERRORS = (TransportError, NotConnected, InvalidState, ClientError)
    # a command-written attribute not reported this long after its command is read back: see _send_write_command
    _REPORT_WINDOW = 3.0

    def __init__(self, platform: Platform, *, settings: NoSettings | None = None):
        super().__init__(platform, settings=settings)
        # Instance state (not class-level): the mapper is wired with the framework's UUID
        # generators, and the discoveries dict must not be shared across instances.
        self._mapper = MatterMapper(self.device_uuid, self.parameter_uuid)
        self._majordom_descoveries = dict()

    # -------------------------------------------------------------------------
    # AbstractController interface
    # -------------------------------------------------------------------------

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return self._majordom_descoveries

    @property
    @override
    def device_type(self) -> type[MatterDevice]:
        return MatterDevice

    @property
    @override
    def device_state_type(self) -> type[MatterDeviceState]:
        return MatterDeviceState

    @property
    @override
    def parameter_type(self) -> type[MatterParameter]:
        return MatterParameter

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    async def start(self):
        self._background_tasks: list[asyncio.Task] = []
        self._node_availability: dict[UUID, bool] = {}
        self._unsaved_pairings: dict[int, asyncio.Task[None]] = {}  # by node id: waiting for the Hub's fetch
        self._commissioned_at: dict[int, float] = {}  # by node id: loop time, see _NEW_NODE_SETTLE
        self._subscribed: dict[UUID, MatterClient] = {}  # the client each device's callbacks are on
        self._awaiting_reports: dict[UUID, asyncio.Event] = {}  # by parameter id: see _send_write_command
        self._matter_client_session = ClientSession()
        listener = await self._connect()
        self._background_tasks.append(listener)  # stop() ends it also after a start that fails below
        self._background_tasks.append(asyncio.create_task(self._matter_discovery_loop()))

        # BLE discovery for commissionable devices not yet on any IP network (the mDNS-based
        # discovery loop above can't see them). None without the router (no Bluetooth on this hub).
        self._ble_addresses: dict[UUID, set[str]] = {}  # discovery_id -> live BLE addresses
        self._ble_cancel = None
        if self.peripherals.endpoint("matter").params.get("adapter"):
            # matterjs-server holds an adapter of its own and scans inside commission_with_code; it can't list
            # commissionable BLE devices, so one generic discovery takes the pairing code
            await self._offer_commissioning_by_code()
        elif router := self.peripherals.instance(BLE_ROUTER):
            self._lend_router(router)

        await self._sync_with_server()
        self._background_tasks.append(asyncio.create_task(self._stay_connected(listener)))

    async def _sync_with_server(self):
        """Hands matterjs-server the networks and follows the devices on its fabric; on every (re)connect."""
        # Networks new devices get commissioned onto.
        await self._hand_over_networks()

        client = self._require_matter_client()
        device_nodes: list[int] = []
        nodes = {node.node_id: node for node in client.get_nodes()}  # get_node raises for a missing one
        async with self.platform.device_repository(self) as device_repository:
            devices = await device_repository.get_all(as_=MatterDevice)
        for device in devices:
            if node := nodes.get(device.integration_data.node_id):
                self._subscription(device.physical_id, node)
                device_nodes.append(device.integration_data.node_id)
            else:  # gone from the fabric: a commissioning that failed, a reset matterjs-server
                await self.output.controller_did_lose_device(self, physical_id=device.physical_id)

        for node in client.get_nodes():
            if node.node_id not in device_nodes:
                await self._offer_fabric_node(node)
        # the Hub, or a lost server, made them unavailable; a copy: a pairing may land meanwhile
        for physical_id, available in list(self._node_availability.items()):
            if available:
                await self.output.controller_did_connect_device(self, physical_id=physical_id)

    async def _offer_fabric_node(self, node: MatterNode):
        """A node on the fabric without a device: pair_device adds it as it is, without a code."""
        if (discovery := self._fabric_discovery(node)) is None:
            logging.info(f"[{self.name}] node {node.node_id} isn't interviewed yet: offered at the next start")
            return
        self._majordom_descoveries[discovery.id] = discovery
        await self.output.controller_did_receive_discovery(self, discovery)

    def _cancel_unsaved_pairing(self, node_id: int):
        if (waiting := self._unsaved_pairings.pop(node_id, None)) is not None:
            waiting.cancel()

    async def _offer_unless_saved(self, node: MatterNode):
        await asyncio.sleep(UNSAVED_PAIRING_TIMEOUT)
        self._unsaved_pairings.pop(node.node_id, None)
        await self._offer_fabric_node(node)

    def _fabric_discovery(self, node: MatterNode) -> Discovery | None:
        if 0 not in node.endpoints:
            return None
        return Discovery(
            id=self._fabric_discovery_id(node.node_id),
            integration=NonEmptyStr(self.key),
            expected_credentials_options=[CredentialsType.none],
            expiration=None,
            transport=NonEmptyStr("IP"),
            device_name=NonEmptyStr(node.device_info.productName or "Unknown"),
            device_manufacturer=node.device_info.vendorName or str(node.device_info.vendorID),
            device_category=None,
            device_icon=None,
        )

    async def stop(self):
        self._majordom_descoveries.clear()
        getattr(self, "_unsaved_pairings", {}).clear()  # the tasks are among the background ones
        client, self._matter_client = self._matter_client, None

        if cancel := getattr(self, "_ble_cancel", None):
            cancel()
            self._ble_cancel = None

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        # Cancel the discovery loop and listener started in start() — otherwise they keep
        # running against a matter client/event loop that stop() is about to tear down,
        # which surfaces as "Future attached to a different loop" once the next test/run
        # starts a fresh event loop. cancel() is safe to call across loops.
        #
        # Whether we then AWAIT them — and tear the matter client down — depends on the
        # loop. If stop() runs on a different loop than start() did (e.g. invoked via a sync
        # TestClient, whose portal runs on its own loop), awaiting any of these loop-bound
        # futures (the tasks, or the ws client's disconnect/close, which awaits the same
        # loop-A websocket) itself raises "attached to a different loop". There, cancel()
        # above is the meaningful cleanup and we skip the awaits; the normal same-loop
        # lifecycle does the full teardown.
        background_tasks = getattr(self, "_background_tasks", [])
        for task in background_tasks:
            task.cancel()
        on_owning_loop = running_loop is not None and (
            not background_tasks or background_tasks[0].get_loop() is running_loop
        )
        self._background_tasks = []

        if not on_owning_loop:
            return

        # one may have ended with an error long ago (a listener _stay_connected got over): it must not cut stop() short
        await asyncio.gather(*background_tasks, return_exceptions=True)

        try:
            if client:  # none before a first connection
                await client.disconnect()
        finally:
            if session := getattr(self, "_matter_client_session", None):  # none before a first start
                await session.close()

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Runs it in a task stop() ends; kept, as the event loop holds its tasks only weakly."""
        self._background_tasks = [task for task in self._background_tasks if not task.done()]
        task = asyncio.create_task(coroutine)
        self._background_tasks.append(task)
        return task

    async def _hand_over_networks(self):
        """A network matterjs-server refuses is only logged: Matter still serves every device it has, and still
        commissions Wi-Fi and Ethernet ones."""
        try:
            client = self._require_matter_client()
            with _server_call("the networks' hand-over"):
                if wifi := self.platform.wifi:
                    await client.set_wifi_credentials(wifi.ssid, wifi.password)
                if dataset := self.platform.thread_dataset:
                    await client.set_thread_operational_dataset(dataset)
        except self._CONNECTION_ERRORS as e:  # away: _stay_connected hands them over once it is back
            logging.info(f"[{self.name}] the networks wait for matterjs-server: {e!r}")
        except Exception as e:
            logging.warning(f"[{self.name}] matterjs-server refused the networks: {e!r}")

    def _lend_router(self, router: BLERouter):
        # matterjs-server commissions over Bluetooth through the hub's radios, not its own
        ble_delegate = MatterServerBLEDelegate(f"{self._server_url}/ble", router, self._matter_client_session)
        self._background_tasks.append(asyncio.create_task(ble_delegate.run()))
        self._ble_cancel = router.register(self, {self._MATTER_COMMISSIONABLE_SERVICE})

    @property
    def _server_url(self) -> str:
        return self.peripherals.endpoint("matter").url.rstrip("/")

    async def _connect(self) -> asyncio.Task:
        """Connects a fresh client to matterjs-server, current once it is ready; the returned listener runs until
        matterjs-server goes away."""
        client = MatterClient(f"{self._server_url}/ws", self._matter_client_session)
        await client.connect()

        init_ready = asyncio.Event()
        listener = asyncio.create_task(client.start_listening(init_ready=init_ready))
        ready = asyncio.create_task(init_ready.wait())
        try:
            await asyncio.wait({ready, listener}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel()
            if not init_ready.is_set():
                listener.cancel()
        if not init_ready.is_set():
            raise IntegrationUnavailableError("matterjs-server went away before it was ready")
        # not before: start_listening would take the answer to a call made meanwhile (a hand-over) for its node dump
        self._matter_client = client
        return listener

    async def _stay_connected(self, listener: asyncio.Task):
        """Reconnects whenever matterjs-server goes away (e.g. its container is recreated) until stop() cancels it,
        so the integration heals by itself instead of being restarted by the hub."""
        loop = asyncio.get_running_loop()
        outage_since: float | None = None
        try:
            while True:
                connected_at = loop.time()
                try:
                    await listener
                except Exception as e:
                    logging.warning(f"[{self.name}] matterjs-server listener failed: {e!r}")
                failed_at = loop.time()
                if outage_since is None or failed_at - connected_at >= self._STABLE_CONNECTION:
                    outage_since, delay = failed_at, self._RECONNECT_DELAY  # a new outage, else its delay grows on
                for physical_id, available in list(self._node_availability.items()):  # a pairing may land meanwhile
                    if available:
                        await self.output.controller_did_lose_device(self, physical_id=physical_id)
                self._node_availability = dict.fromkeys(self._node_availability, False)

                is_reported = False
                while True:
                    # on each failure, the drop too: one soon after a reconnect is the same outage
                    if not is_reported and failed_at - outage_since > self._UNREACHABLE_AFTER:
                        error = IntegrationError(
                            "server-unreachable", "Lost the connection to the Matter server, reconnecting."
                        )
                        await self.output.controller_did_encounter_error(self, error)
                        is_reported = True
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, self._RECONNECT_DELAY_MAX)
                    try:
                        listener = await self._connect()
                        break
                    except self._CONNECTION_ERRORS as e:  # also a connection dropped before matterjs-server spoke
                        failed_at = loop.time()
                        logging.info(f"[{self.name}] matterjs-server is not back yet: {e!r}")
                await self._sync_with_server()
                logging.info(f"[{self.name}] reconnected to matterjs-server")
                if is_reported:  # the devices work again; the outage goes on until the connection held
                    await self.output.controller_did_resolve_error(self, "server-unreachable")
        except Exception:  # a bug rather than an outage: the runtime restarts Matter, then gives up on it
            logging.exception(f"[{self.name}] stopped following matterjs-server")
            message = "The connection to the Matter server broke unexpectedly."
            await self.output.controller_did_encounter_error(
                self, IntegrationError("crashed", message, is_still_running=False)
            )
        finally:
            listener.cancel()

    # -------------------------------------------------------------------------
    # Peripheral hooks
    # -------------------------------------------------------------------------

    @override
    async def needed_peripheral_did_change(self, change: PeripheralChange) -> bool:
        """The router coming up once Matter runs is taken as at the start, in place, and with an adapter of its own
        matterjs-server doesn't use the router at all; anything else restarts Matter."""
        if change.family != BLE_ROUTER.family:
            return False
        if self.peripherals.endpoint("matter").params.get("adapter"):
            return True
        if change.before is not None or (router := self.peripherals.instance(BLE_ROUTER)) is None:
            return False
        self._lend_router(router)
        return True

    @override
    async def platform_facts_did_change(self, before: Platform) -> bool:
        """A new Thread network or Wi-Fi reaches matterjs-server in place, for the devices commissioned next."""
        if (self.platform.wifi, self.platform.thread_dataset) != (before.wifi, before.thread_dataset):
            # in a task: the runtime waits for this hook, while matterjs-server may be away or not answer
            self._spawn(self._hand_over_networks())
        return True

    # -------------------------------------------------------------------------
    # Hub -> device operations
    # -------------------------------------------------------------------------

    async def _commission(self, value: str, network_only: bool) -> MatterNodeData:
        """Route by what the user typed, whichever credentials type the UI collected it under.

        `MT:` is a QR payload; 11 or 21 digits are a manual pairing code; 8 digits are the raw
        setup PIN, which only commission_on_network takes and which carries no discriminator
        for finding a BLE-only device.
        """
        client = self._require_matter_client()
        if value.strip().upper().startswith("MT:"):
            return await client.commission_with_code(value.strip(), network_only=network_only)
        digits = "".join(char for char in value if char.isdigit())
        match len(digits):
            case 8:
                if not network_only:
                    raise ValueError(
                        "A raw 8-digit setup PIN only works for devices already on the network; "
                        "enter the 11-digit manual pairing code or scan the QR code for a Bluetooth device"
                    )
                return await client.commission_on_network(int(digits))
            case 11 | 21:
                return await client.commission_with_code(digits, network_only=network_only)
            case _:
                raise ValueError(
                    f"Unrecognised Matter pairing code ({len(digits)} digits): expected an 11- or 21-digit "
                    "manual pairing code, an 8-digit setup PIN, or an MT: QR payload"
                )

    @override
    async def pair_device(
        self, discovery: Discovery, draft: MatterDeviceState, credentials: ProvidedCredentials | None
    ) -> MatterDeviceState:
        client = self._require_matter_client()
        # a node on the fabric without a device (a pairing that ended before the save, a device deleted since) is
        # offered under an id of its node id and taken as it is; any other discovery is commissioned with its code
        on_fabric = {self._fabric_discovery_id(n.node_id): n for n in client.get_nodes()}
        if (node := on_fabric.get(discovery.id)) is not None:
            return await self._fill_draft(discovery, draft, node)
        with _server_call("the pairing"):
            commissioned = await self._commission_discovery(discovery, credentials)
        self._commissioned_at[commissioned.node_id] = asyncio.get_running_loop().time()
        node = client.get_node(commissioned.node_id)
        try:
            return await self._fill_draft(discovery, draft, node)
        except Exception:  # a taken id too. On the fabric now, no longer commissionable: offered as it is, to retry
            if discovery.id != self._by_code_id:
                self._majordom_descoveries.pop(discovery.id, None)
                await self.output.controller_did_lose_discovery(self, discovery.id)
            await self._offer_fabric_node(node)
            raise

    async def _fill_draft(self, discovery: Discovery, draft: MatterDeviceState, node: MatterNode) -> MatterDeviceState:
        """Fills the draft the Hub gave with the node's identity; the Hub saves it and fetches the device after."""
        if (physical_id := await self._resolve_node_device_id(node)) is None:
            raise MatterUnexpectedError(
                f"Node {node.node_id} reports neither a SerialNumber nor a UniqueID, and its attestation certificate "
                "couldn't be read"
            )
        draft.physical_id = physical_id
        await self.check_device_id(physical_id, draft)
        draft.available = node.available
        # Manufacturer-provided, read-only description (BasicInformation product label).
        draft.description = getattr(node.device_info, "productLabel", None) or None
        draft.integration_data.node_id = node.node_id
        self._majordom_descoveries.pop(discovery.id, None)
        # Not offered while the Hub saves the device (it fetches it then): one it never saves is offered as it is
        if self._matter_client is not None:
            self._cancel_unsaved_pairing(node.node_id)
            self._unsaved_pairings[node.node_id] = self._spawn(self._offer_unless_saved(node))
        # a pairing landing after stop() keeps its device rather than failing: the node is commissioned onto the fabric
        if discovery.id == self._by_code_id and self._matter_client is not None:
            await self._offer_commissioning_by_code()  # the next device is added the same way
        return draft

    async def _commission_discovery(
        self, discovery: Discovery, credentials: ProvidedCredentials | None
    ) -> MatterNodeData:
        if not credentials or credentials.type not in discovery.expected_credentials_options:
            raise MatterUnexpectedError(
                f"Credentials type {credentials.type if credentials else None!r} is not one of the "
                f"types this discovery advertised: {discovery.expected_credentials_options}"
            )

        # Every commissioning path below needs the pairing code/QR payload; a missing value is an
        # unexpected caller error, not something to stringify into "None" or crash on int(None).
        if credentials.value is None:
            raise MatterUnexpectedError("Matter commissioning requires a pairing code, but none was provided")

        # matterjs-server may run without a Bluetooth adapter; then a non-network_only commission fails
        # with "Bluetooth commissioning is not available", so only BLE discoveries may use BLE.
        network_only = discovery.transport != "BLE"

        # Compare by value (==), not identity (is): `credentials.type` can arrive through a
        # schema layer that resolved CredentialsType via a different import path, yielding a
        # distinct enum class where `is` would never match. `==` on a str-enum compares the
        # underlying value and is robust to that (and semantically what we want anyway).
        if credentials.type not in (CredentialsType.qr, CredentialsType.code):
            raise MatterUnexpectedError("This credentials type is not supported")
        return await self._commission(str(credentials.value), network_only=network_only)

    async def unpair(self, device: MatterDevice):
        client = self._require_matter_client()
        node = next((node for node in client.get_nodes() if node.node_id == device.node_id), None)
        if device.node_id in self._unsaved_pairings:
            # The Hub's rollback of a pairing it didn't save: the node stays on the fabric, offered at once to retry
            self._cancel_unsaved_pairing(device.node_id)
            if node is not None:
                await self._offer_fabric_node(node)
            return
        if self._fabric_discovery_id(device.node_id) in self._majordom_descoveries:
            return  # rolled back already: offered as its fabric node, not a device to remove
        # a device that never finished commissioning (or that matterjs-server lost) has no node to remove
        if node is not None:
            if not node.available:  # removing it now would forget a node the device still holds the fabric of
                raise DeviceUnreachableError(f"Matter node {device.node_id} doesn't answer")
            if (commissioned_at := self._commissioned_at.pop(device.node_id, None)) is not None:
                await asyncio.sleep(commissioned_at + self._NEW_NODE_SETTLE - asyncio.get_running_loop().time())
            with _server_call("the unpairing"):
                await client.remove_node(device.node_id)
        self._subscribed.pop(device.physical_id, None)
        self._node_availability.pop(device.physical_id, None)

    async def identify(self, device: MatterDevice):
        command = Identify.Commands.Identify()
        node = self._require_node(device)
        with _server_call("the identification"):
            for endpoint_id in node.endpoints:
                if node.has_cluster(3, endpoint_id):
                    await self._require_matter_client().send_device_command(device.node_id, endpoint_id, command)

    async def fetch(self, device: MatterDevice) -> MatterDeviceState | None:
        self._cancel_unsaved_pairing(device.node_id)
        self._majordom_descoveries.pop(self._fabric_discovery_id(device.node_id), None)
        node = self._require_node(device)
        self._subscription(device.physical_id, node)
        if not node.available:
            return None  # asleep or away: the availability callback tells the Hub once it answers
        state = MatterDeviceState.model_validate({**device.model_dump(), "available": True, "parameters": []})
        self._read_parameters(state, node)
        return state

    def _read_parameters(self, state: MatterDeviceState, node: MatterNode):
        """Maps the node's clusters into the parameters of ``state``, with their current values, and picks its main
        parameter; those the device refused (``black_list``) are left out."""
        physical_id = state.physical_id
        parameters: list[ParameterState[MatterParameterIntegrationData]] = []
        for endpoint_id, endpoint in node.endpoints.items():
            for cluster_id, cluster in endpoint.clusters.items():
                if hasattr(cluster, "Commands"):
                    for parameter in self._mapper.parse_commands(physical_id, endpoint_id, cluster_id, cluster, node):
                        parameters.append(MatterParameterState(**parameter.__dict__, value=None))

                if hasattr(cluster, "Attributes"):
                    for parameter in self._mapper.parse_attributes(
                        physical_id, endpoint_id, cluster_id, cluster, endpoint, node
                    ):
                        attribute_id = parameter.integration_data.attribute_id
                        if attribute_id is None:
                            raise MatterUnexpectedError(
                                f"Attribute parameter {parameter.name!r} has no attribute_id "
                                f"(endpoint {endpoint_id}, cluster {cluster_id})"
                            )
                        value = node.get_attribute_value(endpoint_id, cluster_id, attribute_id)
                        parameters.append(
                            MatterParameterState(
                                **parameter.__dict__,
                                value=self._mapper.attribute_value(cluster_id, attribute_id, value),
                            )
                        )

        black_list = set(state.integration_data.black_list)
        parameters = [parameter for parameter in parameters if parameter.id not in black_list]
        main_parameter, default_value = self._get_main_parameter(physical_id, node, parameters)
        state.main_parameter = main_parameter.id if main_parameter is not None else None
        if main_parameter is not None and default_value is not None:
            if main_parameter.integration_data.type is MatterParameterTypeEnum.attribute:
                main_parameter.default_value = self._mapper.normalize_value(default_value)
            elif isinstance(default_value, dict):
                # A command main parameter is tapped with a fixed argument set (a dict).
                main_parameter.integration_data.default_arguments = default_value
            else:
                raise MatterUnexpectedError(
                    f"Command main parameter {main_parameter.id} expected dict default arguments, "
                    f"got {type(default_value).__name__}: {default_value!r}"
                )
        if main_parameter is not None and main_parameter.data_type is ParameterDataType.struct:
            # A struct is a one-tap main parameter only with a default_value: the id-keyed
            # arguments a tap sends.
            arguments = main_parameter.integration_data.default_arguments or {}
            main_parameter.default_value = {
                str(f.id): arguments[f.name] for f in main_parameter.fields or () if f.name in arguments
            }
        state.parameters = parameters

    async def send_command(self, command: DeviceCommand, device: MatterDevice, parameter: MatterParameter):
        try:
            node = self._require_node(device)

            endpoint_id = parameter.integration_data.endpoint_id
            endpoint = node.endpoints.get(endpoint_id)
            if not endpoint:
                raise InvalidCommandError(f"Endpoint {endpoint_id} not found on node {node.node_id}")

            cluster_id = parameter.integration_data.cluster_id
            cluster = endpoint.clusters.get(cluster_id)
            if not cluster:
                raise InvalidCommandError(f"Cluster {cluster_id} not found on endpoint {endpoint_id}")

            with _server_call("the command"):
                if parameter.integration_data.type is MatterParameterTypeEnum.command:
                    await self._execute_cluster_command(device, node, endpoint_id, cluster, parameter, command)
                elif parameter.integration_data.type is MatterParameterTypeEnum.attribute:
                    attribute_id = parameter.integration_data.attribute_id
                    if (
                        attribute_id is not None
                        and AttributeKey(cluster_id, attribute_id) in COMMAND_WRITTEN_ATTRIBUTES
                    ):
                        await self._send_write_command(
                            device, node, endpoint_id, cluster, attribute_id, parameter, command
                        )
                    else:
                        await self._write_cluster_attribute(node, endpoint_id, cluster_id, parameter, command)
        except UnknownError as e:
            error = str(e)

            error_map = {
                "0x8b": "not found on device",
                "0x81": "not supported by device",
            }

            message = next((msg for code, msg in error_map.items() if code in error), None)
            if message is None:
                # Unknown/unmapped Matter error (e.g. Busy 0x9c) — don't swallow it
                logging.error(f"Command '{parameter.name}' failed with unmapped error: {error}")
                raise CommandRejectedError(f"Command '{parameter.name}' was rejected: {error}") from e

            async with self.platform.device_repository(self) as device_repository:
                if await device_repository.get(physical_id=device.physical_id) is not None:
                    # get() returns None only if the device was unpaired/removed out from under us;
                    # nothing to prune then — just surface the original command error below.
                    # The next fetch leaves the parameter out: the Hub drops it then.
                    device.integration_data.black_list.append(parameter.id)
                    await device_repository.save(device)
                else:
                    logging.warning(
                        f"Device {device.physical_id} is gone; skipped blacklisting parameter {parameter.id}"
                    )

            logging.error(f"Command '{parameter.name}' is {message} and will be removed")
            raise CommandRejectedError(f"Command '{parameter.name}' failed: {message}") from e
        except NodeNotExists as e:
            raise DeviceNotFoundError(f"Node {device.node_id} not found") from e
        except self._DEVICE_UNREACHABLE_ERRORS as e:
            raise DeviceUnreachableError(f"Node {device.node_id} didn't answer") from e
        except self._SERVER_UNAVAILABLE_ERRORS as e:
            raise IntegrationUnavailableError("matterjs-server is unavailable") from e

    # -------------------------------------------------------------------------
    # Device -> Hub: discovery (mDNS / on-network)
    # -------------------------------------------------------------------------

    async def _matter_discovery_loop(self, interval: int = 5):
        # On-network (mDNS) discovery is polled from matterjs-server rather than routed through the
        # Hub's shared Zeroconf service on purpose: matterjs-server already parses the Matter `_matterc`
        # TXT records into clean, structured CommissionableNodeData (discriminator, vendor/product,
        # commissioning mode, pairing hints). Re-deriving that on the raw Zeroconf service would just
        # duplicate matterjs-server's parser. BLE-only devices, which mDNS can't see, ARE discovered via
        # the Bluetooth router instead (see the BLE discovery section below) — so the "our
        # discovery + SDK for pairing" split is used exactly where it adds value.
        is_away = False  # matterjs-server: an outage is logged once
        while True:
            try:
                client = self._require_matter_client()
                with _server_call("the discovery"):
                    nodes: list[CommissionableNodeData] = await client.discover_commissionable_nodes()
                is_away = False
                for node in nodes:
                    await self._async_matter_did_discover(node)
            except self._CONNECTION_ERRORS as e:
                if not is_away:
                    logging.warning(f"[{self.name}] discovery waits for matterjs-server: {e!r}")
                is_away = True
            except Exception as e:
                logging.error(f"[{self.name}] discovery error: {e}")
            await asyncio.sleep(interval)

    async def _async_matter_did_discover(self, node: CommissionableNodeData):
        discovery_id = self._mapper.discovery_uuid(
            node.instance_name
            or f"{node.vendor_id}_{node.product_id}_{node.addresses[0] if node.addresses else 'unknown'}"
        )
        discovery = Discovery(
            id=discovery_id,
            integration=NonEmptyStr(self.key),
            expected_credentials_options=self._mapper.define_credentials_options(
                node.commissioning_mode, node.pairing_hint, node.pairing_instruction, bool(node.addresses)
            ),
            expiration=None,
            transport=NonEmptyStr("IP" if node.addresses else "BLE"),
            device_name=NonEmptyStr(node.device_name or node.instance_name or "Unknown"),
            device_manufacturer=f"Vendor {node.vendor_id}" if node.vendor_id else None,
            device_category=str(node.device_type),
            device_icon=None,
        )
        self._majordom_descoveries[discovery_id] = discovery
        await self.output.controller_did_receive_discovery(self, discovery)

    # -------------------------------------------------------------------------
    # Device -> Hub: commissioning by code — matterjs-server holds an adapter of its own
    # -------------------------------------------------------------------------

    @property
    def _by_code_id(self) -> UUID:
        return self._mapper.discovery_uuid("matter-ble-by-code")

    async def _offer_commissioning_by_code(self):
        """One discovery to pair with a manual pairing code or QR: matterjs-server finds the device over Bluetooth by
        the code's discriminator. Like any discovery, the Hub seeds its device row under this id when pairing starts,
        and pair_device renames it to the commissioned node's."""
        discovery = Discovery(
            id=self._by_code_id,
            integration=NonEmptyStr(self.key),
            expected_credentials_options=[CredentialsType.code.with_mask("DDDD-DDD-DDDD"), CredentialsType.qr],
            expiration=None,
            transport=NonEmptyStr("BLE"),
            device_name=NonEmptyStr("Matter device (enter its pairing code)"),
            device_manufacturer=None,
            device_category=None,
            device_icon=None,
        )
        self._majordom_descoveries[discovery.id] = discovery
        await self.output.controller_did_receive_discovery(self, discovery)

    # -------------------------------------------------------------------------
    # Device -> Hub: BLE discovery (BLEDiscoveryListener) — commissionable devices not yet on IP, through the router
    # -------------------------------------------------------------------------

    async def ble_did_discover_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        await self._matter_did_discover_ble(info)

    async def ble_did_update_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        await self._matter_did_discover_ble(info)

    async def ble_did_remove_device(self, ble: BLERouter, info: BLEDiscoveryInfo):
        # Intentionally keep the discovery. Commissionable devices rotate their BLE address while the
        # window is open (~minutes), so the scanner's short not-seen eviction (~11s) fires constantly
        # even while the device is very much present — dropping the discovery here would race
        # commissioning. pair_device removes it on success; stop() clears the rest.
        return

    async def _matter_did_discover_ble(self, info: BLEDiscoveryInfo):
        parsed = self._parse_commissionable_ble(info)
        if not parsed:
            return
        discriminator, vendor_id, product_id = parsed
        discovery_id = self._ble_discovery_id(discriminator, vendor_id, product_id)
        self._ble_addresses.setdefault(discovery_id, set()).add(info.device.address)
        if discovery_id in self._majordom_descoveries:
            return  # already advertised; the device keeps beaconing while its window is open
        discovery = Discovery(
            id=discovery_id,
            integration=NonEmptyStr(self.key),
            # A commissionable device accepts its manual pairing code (or QR). pair_device's BLE
            # branch feeds the code to commission_with_code, which does its own BLE scan by discriminator.
            expected_credentials_options=[CredentialsType.code.with_mask("DDDD-DDD-DDDD"), CredentialsType.qr],
            expiration=None,
            transport=NonEmptyStr("BLE"),
            device_name=NonEmptyStr(info.advertisement.local_name or f"Matter {vendor_id:04x}:{product_id:04x}"),
            device_manufacturer=f"Vendor {vendor_id}",
            device_category=None,
            device_icon=None,
        )
        self._majordom_descoveries[discovery_id] = discovery
        await self.output.controller_did_receive_discovery(self, discovery)

    @staticmethod
    def _parse_commissionable_ble(info: BLEDiscoveryInfo) -> tuple[int, int, int] | None:
        """Decode a Matter commissionable BLE advert's service-data payload → (discriminator, vid, pid).

        Payload (Matter spec 5.4.2.5.6): [0]=opcode(0x00 Commissionable), [1:3]=discriminator (u16 LE,
        low 12 bits), [3:5]=vendor id (u16 LE), [5:7]=product id (u16 LE), [7]=additional-data flag.
        """
        data = info.advertisement.service_data.get("0000fff6-0000-1000-8000-00805f9b34fb")
        if not data or len(data) < 7 or data[0] != 0x00:
            return None
        discriminator = (data[1] | (data[2] << 8)) & 0x0FFF
        vendor_id = data[3] | (data[4] << 8)
        product_id = data[5] | (data[6] << 8)
        return discriminator, vendor_id, product_id

    def _ble_discovery_id(self, discriminator: int, vendor_id: int, product_id: int) -> UUID:
        # Stable across the device's (possibly changing) BLE address and across mDNS re-discovery
        # after it joins Thread — keyed on the commissioning identity, not the transport address.
        return self._mapper.discovery_uuid(f"ble_{vendor_id:04x}_{product_id:04x}_{discriminator:03x}")

    # -------------------------------------------------------------------------
    # Device -> Hub: subscriptions & availability
    # -------------------------------------------------------------------------

    def _subscription(self, physical_id: UUID, node: MatterNode):
        """
        Registers attribute-change callbacks for every attribute on the node.
        Uses _make_callback to capture (physical_id, parameter_id) by value —
        without it all callbacks would share the last loop iteration's values.
        """
        client = self._require_matter_client()
        if self._subscribed.get(physical_id) is client:
            return
        self._subscribed[physical_id] = client
        for endpoint_id, endpoint in node.endpoints.items():
            for cluster_id, cluster in endpoint.clusters.items():
                if not hasattr(cluster, "Attributes"):
                    continue
                for _, attribute in inspect.getmembers(cluster.Attributes, inspect.isclass):
                    if not issubclass(attribute, ClusterAttributeDescriptor):
                        continue
                    attribute_path = f"{endpoint_id}/{cluster_id}/{attribute.attribute_id}"
                    parameter_id = self._mapper.attribute_parameter_uuid(
                        physical_id, endpoint_id, cluster_id, attribute.attribute_id
                    )
                    client.subscribe_events(
                        self._make_callback(physical_id, parameter_id, cluster_id, attribute.attribute_id),
                        EventType.ATTRIBUTE_UPDATED,
                        node.node_id,
                        attribute_path,
                    )

        # node.available flips when the device drops off/rejoins the Matter fabric while
        # the Hub keeps running (not just at Hub startup) — NODE_UPDATED fires on that and
        # other node-info changes, so track the last known value and only act on a real
        # transition instead of re-signalling on every unrelated update.
        self._node_availability[physical_id] = node.available
        client.subscribe_events(
            self._make_availability_callback(physical_id),
            EventType.NODE_UPDATED,
            node.node_id,
        )

    def _make_callback(self, physical_id: UUID, parameter_id: UUID, cluster_id: int, attribute_id: int):
        def callback(event_type, new_value):
            if (reported := self._awaiting_reports.get(parameter_id)) is not None:
                reported.set()
            event = self._parameter_change(physical_id, parameter_id, cluster_id, attribute_id, new_value)
            self._spawn(self.output.controller_did_receive_events(self, [event]))

        return callback

    def _parameter_change(
        self, physical_id: UUID, parameter_id: UUID, cluster_id: int, attribute_id: int, raw: Any
    ) -> DeviceParameterChange:
        """An attribute value matterjs-server sent (a report, a read) as the Hub stores it."""
        value = self._mapper.attribute_value(
            cluster_id, attribute_id, self._mapper.parse_raw_attribute(cluster_id, attribute_id, raw)
        )
        return DeviceParameterChange(physical_id=physical_id, parameter_id=parameter_id, value=value)

    def _make_availability_callback(self, physical_id: UUID):
        def callback(event_type, updated_node: MatterNode):
            was_available = self._node_availability.get(physical_id)
            is_available = updated_node.available
            if is_available == was_available:
                return
            self._node_availability[physical_id] = is_available
            if is_available:
                self._spawn(self.output.controller_did_connect_device(self, physical_id=physical_id))
            else:
                self._spawn(self.output.controller_did_lose_device(self, physical_id=physical_id))

        return callback

    # -------------------------------------------------------------------------
    # Private helpers
    # -------------------------------------------------------------------------

    def _require_matter_client(self) -> MatterClient:
        if not self._matter_client:
            raise IntegrationUnavailableError("Matter client is not started")
        return self._matter_client

    def _node_device_id(self, node: MatterNode) -> UUID | None:
        """None for a node matterjs-server hasn't interviewed yet: without its attributes it has no device info."""
        if 0 not in node.endpoints:
            return None
        info = node.device_info
        by_info = self._mapper.device_uuid(info.vendorID, info.productID, info.serialNumber, info.uniqueID)
        return by_info

    def _fabric_discovery_id(self, node_id: int) -> UUID:
        """A node on the fabric is offered under this, whatever its physical id: that is read (a DAC needs a call to the
        node) only when it is paired. Stable as long as the node is on the fabric."""
        return self._mapper.discovery_uuid(f"matter-fabric-node-{node_id}")

    async def _resolve_node_device_id(self, node: MatterNode) -> UUID | None:
        """_node_device_id, else the node's Device Attestation Certificate: no serial, no unique id."""
        if (device_id := self._node_device_id(node)) is not None or 0 not in node.endpoints:
            return device_id
        for attempt in range(_DAC_ATTEMPTS):
            try:
                # the first call right after a power loss may find the channel closed
                response = await self._require_matter_client().send_device_command(node.node_id, 0, _DAC_REQUEST)
                certificate = response["certificate"] if isinstance(response, dict) else response.certificate
                device_id = self._mapper.dac_uuid(base64.b64decode(certificate))
            except Exception as e:
                logging.info(
                    f"[{self.name}] node {node.node_id}: attestation certificate read {attempt + 1} failed: {e!r}"
                )
                await asyncio.sleep(_DAC_RETRY_DELAY)
            else:
                return device_id
        return None

    def _require_node(self, device: MatterDevice) -> MatterNode:
        node = self._require_matter_client().get_node(device.node_id)
        if not node:
            raise DeviceNotFoundError(f"Node {device.node_id} not found")
        return node

    async def _execute_cluster_command(
        self, device: MatterDevice, node, endpoint_id: int, cluster, parameter: MatterParameter, command: DeviceCommand
    ):
        command_id = parameter.integration_data.command_id
        if command_id is None or command_id < 0:
            raise InvalidCommandError(f"Invalid command_id: {command_id}")

        if not hasattr(cluster, "Commands"):
            raise InvalidCommandError(f"Cluster {cluster.id} has no commands")

        # A value-less send (e.g. tapping the main parameter) falls back to the arguments this
        # command was set up with as a main parameter — see integration_data.default_arguments.
        arguments = command.value if command.value is not None else parameter.integration_data.default_arguments

        for _, cmd_class in inspect.getmembers(cluster.Commands, inspect.isclass):
            if not issubclass(cmd_class, ClusterCommand):
                continue
            if getattr(cmd_class, "command_id", -1) != command_id:
                continue

            # Only send client-side commands
            if not getattr(cmd_class, "is_client", True):
                continue

            time_requested_timeout = 1000 if cmd_class.must_use_timed_invoke else None
            if isinstance(arguments, dict):
                arguments = self._mapper.arguments_by_name(
                    device.physical_id, endpoint_id, cluster.id, command_id, cmd_class, arguments
                )
                data = self._mapper.parse_data_for_command(cmd_class, arguments)
                await self._require_matter_client().send_device_command(
                    node.node_id, endpoint_id, cmd_class(**data), timed_request_timeout_ms=time_requested_timeout
                )
            else:
                await self._require_matter_client().send_device_command(
                    node.node_id, endpoint_id, cmd_class(), timed_request_timeout_ms=time_requested_timeout
                )
            return

        raise InvalidCommandError(f"Command {command_id} not found on cluster {cluster.id}")

    async def _send_write_command(
        self,
        device: MatterDevice,
        node: MatterNode,
        endpoint_id: int,
        cluster,
        attribute_id: int,
        parameter: MatterParameter,
        command: DeviceCommand,
    ):
        """Sends the command that sets a read-only state attribute. The Hub shows the value at once; a subscription
        reports changes only, so a command the device ignored leaves it silent: then the attribute is read back,
        which puts the device's real value in place of the one shown."""
        cluster_command = self._write_command(node, endpoint_id, cluster, attribute_id, command.value)
        if cluster_command is None:
            return
        # before the command: its report may come before its answer
        reported = self._awaiting_reports[parameter.id] = asyncio.Event()
        await self._require_matter_client().send_device_command(
            node.node_id,
            endpoint_id,
            cluster_command,
            timed_request_timeout_ms=1000 if cluster_command.must_use_timed_invoke else None,
        )
        self._spawn(
            self._read_back_unreported(
                device.physical_id, node.node_id, parameter.id, endpoint_id, cluster.id, attribute_id, reported
            )
        )

    async def _read_back_unreported(
        self,
        physical_id: UUID,
        node_id: int,
        parameter_id: UUID,
        endpoint_id: int,
        cluster_id: int,
        attribute_id: int,
        reported: asyncio.Event,
    ):
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._REPORT_WINDOW):
                await reported.wait()
        if self._awaiting_reports.get(parameter_id) is reported:
            del self._awaiting_reports[parameter_id]
        if reported.is_set():
            return
        attribute_path = f"{endpoint_id}/{cluster_id}/{attribute_id}"
        try:
            with _server_call("the read-back"):
                values = await self._require_matter_client().read_attribute(node_id, attribute_path)
            event = self._parameter_change(physical_id, parameter_id, cluster_id, attribute_id, values[attribute_path])
        except Exception as e:  # the shown value stays until the device reports one
            logging.info(f"[{self.name}] node {node_id}: {attribute_path} couldn't be read back: {e!r}")
            return
        await self.output.controller_did_receive_events(self, [event])

    def _write_command(
        self, node: MatterNode, endpoint_id: int, cluster, attribute_id: int, value
    ) -> ClusterCommand | None:
        """The command that sets a read-only state attribute to `value` (see COMMAND_WRITTEN_ATTRIBUTES); None when
        a toggle finds it set already."""
        current = node.get_attribute_value(endpoint_id, cluster.id, attribute_id)
        key = AttributeKey(cluster.id, attribute_id)
        if key == CLOSURE_MAIN_STATE:
            if current in (
                ClosureControl.Enums.MainStateEnum.kMoving,
                ClosureControl.Enums.MainStateEnum.kWaitingForMotion,
            ):
                return ClosureControl.Commands.Stop()
            overall = node.get_attribute_value(
                endpoint_id, cluster.id, ClosureControl.Attributes.OverallCurrentState.attribute_id
            )
            closed = getattr(overall, "position", None) == ClosureControl.Enums.CurrentPositionEnum.kFullyClosed
            target = ClosureControl.Enums.TargetPositionEnum
            return ClosureControl.Commands.MoveTo(
                position=target(target.kMoveToFullyOpen if closed else target.kMoveToFullyClosed)
            )
        if key == AttributeKey(
            OperationalState.id, OperationalState.Attributes.OperationalState.attribute_id
        ) and current not in (
            OperationalState.Enums.OperationalStateEnum.kRunning,
            OperationalState.Enums.OperationalStateEnum.kPaused,
        ):
            raise InvalidCommandError(
                "OperationalState only pauses or resumes a running cycle; it never starts one from idle"
            )
        write = WRITE_COMMANDS[key]
        if (command_id := write.by_value.get(value)) is not None:
            accepted_command_ids: list[int] = node.get_attribute_value(endpoint_id, cluster.id, 0xFFF9) or []
            if accepted_command_ids and command_id not in accepted_command_ids and write.toggle in accepted_command_ids:
                if value == current:
                    return None
                command_id = write.toggle
            return self._command_class(cluster, command_id)()
        if write.command_id is None:
            raise InvalidCommandError(f"{cluster.__class__.__name__} state {value!r} cannot be set from MajorDom")
        command_class = self._command_class(cluster, write.command_id)
        return command_class(
            **self._mapper.parse_data_for_command(command_class, {**write.arguments, write.field: value})
        )

    @staticmethod
    def _command_class(cluster, command_id: int) -> type[ClusterCommand]:
        return next(
            command_class
            for _, command_class in inspect.getmembers(cluster.Commands, inspect.isclass)
            if issubclass(command_class, ClusterCommand)
            and getattr(command_class, "is_client", True)
            and command_class.command_id == command_id
        )

    async def _write_cluster_attribute(
        self, node, endpoint_id: int, cluster_id: int, parameter: MatterParameter, command: DeviceCommand
    ):
        if parameter.role != ParameterRole.control:
            raise InvalidCommandError(f"Parameter '{parameter.name}' is not writable")

        attribute_path = f"{endpoint_id}/{cluster_id}/{parameter.integration_data.attribute_id}"
        if attribute_path not in node.node_data.attributes:
            raise InvalidCommandError(f"Attribute {attribute_path} not found on node {node.node_id}")

        endpoint = node.endpoints[endpoint_id]
        cluster = endpoint.clusters[cluster_id]
        attribute_cls = next(
            (
                a
                for _, a in inspect.getmembers(cluster.Attributes, inspect.isclass)
                if issubclass(a, ClusterAttributeDescriptor)
                and getattr(a, "attribute_id", -1) == parameter.integration_data.attribute_id
            ),
            None,
        )

        value = self._mapper.parse_data_for_attribute(attribute_cls, command.value) if attribute_cls else command.value
        await self._require_matter_client().write_attribute(node.node_id, attribute_path, value)

    def _get_main_parameter(
        self, physical_id: UUID, node: MatterNode, parameters: list[ParameterState[MatterParameterIntegrationData]]
    ) -> tuple[ParameterState[MatterParameterIntegrationData] | None, DefaultParams]:
        # Only `user` parameters can be main (see can_be_main_parameter, which also needs the
        # default_value set from these defaults) — skip hidden ones so they don't shadow a later match.
        candidates = {p.id: p for p in parameters if p.visibility is ParameterVisibility.user}
        for endpoint_id, endpoint in node.endpoints.items():
            for cluster_id, cluster_spec in MAIN_PARAMETER_BY_CLUSTER.items():
                if cluster_id not in endpoint.clusters:
                    continue
                # An empty list means the device didn't report it: assume supported.
                supported_attribute_ids: list[int] = node.get_attribute_value(endpoint_id, cluster_id, 0xFFFB) or []
                accepted_command_ids: list[int] = node.get_attribute_value(endpoint_id, cluster_id, 0xFFF9) or []
                spec: MainParameterSpec | None = cluster_spec
                while spec is not None:
                    spec_id = spec.command_or_attribute_id
                    default_params = spec.default_params
                    if spec.is_attribute:
                        # A state toggle also needs every command it taps through.
                        write = WRITE_COMMANDS.get(AttributeKey(cluster_id, spec_id))
                        supported = (not supported_attribute_ids or spec_id in supported_attribute_ids) and (
                            write is None or write.taps(accepted_command_ids)
                        )
                        if spec.mode_tags:
                            default_params = self._mapper.tagged_modes(
                                endpoint, AttributeKey(cluster_id, spec_id), spec.mode_tags
                            )
                            supported = supported and default_params is not None
                        parameter_id = self._mapper.attribute_parameter_uuid(
                            physical_id, endpoint_id, cluster_id, spec_id
                        )
                    else:
                        supported = not accepted_command_ids or spec_id in accepted_command_ids
                        parameter_id = self._mapper.command_parameter_uuid(
                            physical_id, endpoint_id, cluster_id, spec_id
                        )
                    if supported and parameter_id in candidates:
                        return candidates[parameter_id], default_params
                    spec = spec.fallback
        return None, None
