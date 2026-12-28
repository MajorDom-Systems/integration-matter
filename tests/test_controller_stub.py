"""Controller wiring tests against the in-process FakeMatterClient — no matterjs-server, no MVD.

These run in the default (non-docker) CI. They exercise discovery, pairing + parameter mapping,
commands, and attribute events through the REAL controller and mapper against a faithful canned
on-off-light node. The heavy real-device coverage (all 30 device types, real commissioning) lives
in the dockerized MVD suite, test_controller.py.
"""

import asyncio
import base64
import hashlib
import logging
from dataclasses import replace
from functools import partial
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from majordom_integration_sdk import (
    AbstractController,
    CommandRejectedError,
    DeviceIdTakenError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    Endpoint,
    IntegrationError,
    IntegrationUnavailableError,
    InvalidCommandError,
    Peripherals,
    Platform,
    WifiCredentials,
)
from majordom_integration_sdk.capabilities import BLEDiscoveryInfo
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import (
    CredentialsOption,
    CredentialsType,
    Discovery,
    ProductIdentity,
    ProvidedCredentials,
)
from majordom_integration_sdk.testing import RecordingControllerOutput, build_test_platform
from matter_server.client.exceptions import CannotConnect, InvalidState, NotConnected
from matter_server.client.models.node import MatterNode
from matter_server.common.errors import NodeNotExists, NodeNotReady, UnknownError
from matter_server.common.models import CommissionableNodeData

from majordom_matter import MatterController
from majordom_matter.exceptions import MatterUnexpectedError
from majordom_matter.mapper import MatterMapper
from majordom_matter.model import MatterDevice, MatterDeviceIntegrationData, MatterDeviceState, MatterParameterTypeEnum
from majordom_matter.testing import FakeMatterClient, FakeMatterServer, draft_for, load_on_off_light_node

FAKE_NODE_ID = 46  # matches fixtures/on_off_light_node.json

SERVER = Peripherals({"matter": Endpoint("matter", "matter-server", "ws://matter-server")})


def _matter(platform: Platform) -> MatterController:
    controller = MatterController(platform)
    controller.peripherals = SERVER
    controller.output = RecordingControllerOutput()
    return controller


@pytest_asyncio.fixture
async def controller(monkeypatch):
    """A started MatterController whose matterjs-server client is the in-process fake."""
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FakeMatterClient, server=FakeMatterServer()))
    monkeypatch.setattr(MatterController, "_RECONNECT_DELAY", 0.01)
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.0)  # at the first failed reconnect
    monkeypatch.setattr(MatterController, "_NEW_NODE_SETTLE", 0.0)
    controller = _matter(build_test_platform())
    await controller.start()
    yield controller, controller.output
    await controller.stop()


async def _wait(predicate, timeout: float = 5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def _commission(controller) -> UUID:
    """Pair as the Hub does: returns the real device id."""
    await _wait(lambda: bool(controller.discoveries))
    discovery = next(iter(controller.discoveries.values()))
    draft = await _pair(controller, discovery, ProvidedCredentials(type=CredentialsType.code, value="20202021"))
    return draft.physical_id


async def _pair(controller, discovery: Discovery, credentials: ProvidedCredentials | None) -> MatterDeviceState:
    """The Hub's side of a pairing: the draft goes in, then it saves what comes back, connects, fetches and saves
    what the fetch read."""
    draft = await controller.pair_device(discovery, draft_for(discovery), credentials)
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(draft)
    if draft.available:
        await controller.output.controller_did_connect_device(controller, physical_id=draft.physical_id)
    if (read := await controller.fetch(draft)) is None:
        return draft
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(read)
    return read


async def test_discovers_the_canned_node(controller):
    ctrl, _output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    discovery = next(iter(ctrl.discoveries.values()))
    assert discovery.integration == "matter"
    assert discovery.transport == "IP"
    assert CredentialsType.code in discovery.expected_credentials_options


async def test_pairs_and_maps_parameters(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)

    assert output.connected_devices == [device_id]
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id)
    assert device is not None and device.integration_data.node_id == FAKE_NODE_ID
    # The on-off-light exposes the OnOff cluster (endpoint 13) → at least a toggle command maps.
    assert state is not None and len(state.parameters) > 0


async def test_send_command_reaches_the_client(controller):
    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)

    command_param = next(p for p in state.parameters if p.integration_data.type is MatterParameterTypeEnum.command)
    await ctrl.send_command(
        DeviceCommand(device_id=device_id, parameter_id=command_param.id, value=None), device, command_param
    )
    # The fake records the outgoing command against the node's endpoint.
    assert ctrl._matter_client.sent_commands, "send_command should reach the matter client"
    node_id, endpoint_id, _cmd = ctrl._matter_client.sent_commands[-1]
    assert node_id == FAKE_NODE_ID and endpoint_id == command_param.integration_data.endpoint_id


async def test_attribute_update_becomes_an_event(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    before = len(output.events)

    # Simulate the device pushing a new OnOff value; the subscription should surface an event.
    ctrl._matter_client.fire_attribute_update("13/6/0", True)
    await _wait(lambda: len(output.events) > before)

    event = output.events[-1]
    assert event.physical_id == device_id


async def test_unpair_removes_the_node(controller):
    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)

    await ctrl.unpair(device)
    assert FAKE_NODE_ID in ctrl._matter_client.removed_nodes


async def test_unpair_right_after_pairing_waits_for_the_node_to_settle(controller, monkeypatch):
    ctrl, _output = controller
    monkeypatch.setattr(MatterController, "_NEW_NODE_SETTLE", 0.3)
    loop = asyncio.get_running_loop()
    pairing_started = loop.time()
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    removed_at: list[float] = []
    client = cast(FakeMatterClient, ctrl._matter_client)
    remove_node = client.remove_node

    async def timed_remove_node(node_id: int):
        removed_at.append(loop.time())
        await remove_node(node_id)

    monkeypatch.setattr(client, "remove_node", timed_remove_node)
    await ctrl.unpair(device)
    assert removed_at and removed_at[0] - pairing_started >= 0.3 and client.removed_nodes == [FAKE_NODE_ID]


async def test_unpair_long_after_pairing_does_not_wait(controller, monkeypatch):
    ctrl, _output = controller
    monkeypatch.setattr(MatterController, "_NEW_NODE_SETTLE", 0.3)
    device_id = await _commission(ctrl)
    await asyncio.sleep(0.3)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    async with asyncio.timeout(0.1):
        await ctrl.unpair(device)
    assert ctrl._matter_client.removed_nodes == [FAKE_NODE_ID]


async def test_fetch_returns_the_read_device_and_reports_nothing(controller):
    from chip.clusters.Objects import OnOff

    ctrl, output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    ctrl._matter_client.fire_attribute_update("13/6/0", True)

    before = len(output.events)
    read = await ctrl.fetch(device)
    assert len(output.events) == before, "fetch returns what it read: events are for changes the device starts"
    assert read is not None and (read.id, read.physical_id, read.available) == (device.id, device_id, True)
    on_off = ctrl._mapper.attribute_parameter_uuid(device_id, 13, OnOff.id, OnOff.Attributes.OnOff.attribute_id)
    assert read.parameters_dict[on_off].value is True
    assert read.main_parameter in read.parameters_dict


@pytest.mark.parametrize(("chosen", "seconds"), [({}, 5), ({"seconds": 20}, 20)])
async def test_identify_sends_identify_command(controller, chosen, seconds):
    from chip.clusters.Objects import Identify

    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)

    await ctrl.identify(device, **chosen)
    # The on-off-light carries the Identify cluster (3) on its application endpoint.
    sent = [cmd for _n, _ep, cmd in ctrl._matter_client.sent_commands if isinstance(cmd, Identify.Commands.Identify)]
    assert sent, "identify should send an Identify command to the node's Identify cluster"
    assert all(cmd.identifyTime == seconds for cmd in sent)  # 0 would stop it


async def test_identify_of_a_device_that_cannot_says_so(controller, monkeypatch):
    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    monkeypatch.setattr(type(ctrl._require_node(device)), "has_cluster", lambda *_: False)

    with pytest.raises(InvalidCommandError, match="can't identify itself"):
        await ctrl.identify(device)


async def test_start_populates_discoveries_and_stop_clears(controller):
    # start() ran in the fixture and should have surfaced the canned node as a discovery;
    # stop() must clear that state (background tasks + discoveries) without error.
    ctrl, _output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    assert ctrl.discoveries, "start() should surface the discovered node"

    await ctrl.stop()
    assert ctrl.discoveries == {}, "stop() should clear discoveries"


async def _move_to_level_parameter(ctrl, device_id: UUID):
    from chip.clusters.Objects import LevelControl

    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    param_id = ctrl._mapper.command_parameter_uuid(
        device_id, 13, LevelControl.id, LevelControl.Commands.MoveToLevel.command_id
    )
    return device, state, next(p for p in state.parameters if p.id == param_id)


async def test_command_with_arguments_is_a_struct(controller):
    from majordom_integration_sdk.schemas.parameter import ParameterDataType

    ctrl, _output = controller
    device_id = await _commission(ctrl)
    _device, _state, param = await _move_to_level_parameter(ctrl, device_id)
    assert param.data_type == ParameterDataType.struct
    assert param.fields


async def test_struct_value_reaches_the_device_by_field_id_or_name(controller):
    from chip.clusters.Objects import LevelControl
    from chip.tlv import uint

    ctrl, _output = controller
    device_id = await _commission(ctrl)
    device, _state, param = await _move_to_level_parameter(ctrl, device_id)
    field_id = ctrl._mapper.command_field_uuid(device_id, 13, LevelControl.id, 0x00, "level")

    for value in ({str(field_id): 7}, {"level": 7}):
        await ctrl.send_command(DeviceCommand(device_id=device_id, parameter_id=param.id, value=value), device, param)
        _node_id, _endpoint_id, cmd = ctrl._matter_client.sent_commands[-1]
        assert cmd == LevelControl.Commands.MoveToLevel(level=uint(7))


async def test_struct_command_main_parameter_taps_its_default_arguments(controller, monkeypatch):
    from chip.clusters.Objects import LevelControl
    from chip.tlv import uint

    from majordom_matter.matter_spec import MainParameterSpec

    monkeypatch.setattr(
        "majordom_matter.controller.MAIN_PARAMETER_BY_CLUSTER",
        {LevelControl.id: MainParameterSpec(0x00, {"level": 9})},
    )
    # MoveToLevel is hidden behind CurrentLevel: shown here as a struct command a user taps
    monkeypatch.setattr("majordom_matter.mapper.SYSTEM_COMMANDS", set())
    monkeypatch.setattr("majordom_matter.mapper.EVERYDAY_COMMANDS", {(LevelControl.id, 0x00)})
    ctrl, _output = controller
    device_id = await _commission(ctrl)
    device, state, param = await _move_to_level_parameter(ctrl, device_id)
    assert state.main_parameter == param.id and state.can_set_main_parameter(param.id)
    field_id = ctrl._mapper.command_field_uuid(device_id, 13, LevelControl.id, 0x00, "level")
    assert param.default_value == {str(field_id): 9}
    assert MatterDeviceState.model_validate(state.model_dump(mode="json")).parameters_dict[param.id].default_value == (
        {str(field_id): 9}
    )

    tap = param.main_cycle[0]
    await ctrl.send_command(DeviceCommand(device_id=device_id, parameter_id=param.id, value=tap), device, param)
    assert ctrl._matter_client.sent_commands[-1][2] == LevelControl.Commands.MoveToLevel(level=uint(9))


async def _discovery_over(ctrl, transport: str) -> Discovery:
    """The canned node's discovery re-advertised over `transport`, offering both code and QR."""
    await _wait(lambda: bool(ctrl.discoveries))
    discovery = next(iter(ctrl.discoveries.values())).model_copy(
        update={"transport": transport, "expected_credentials_options": [CredentialsType.code, CredentialsType.qr]}
    )
    ctrl._majordom_descoveries[discovery.id] = discovery
    return discovery


def _spy_commissioning(ctrl) -> tuple[AsyncMock, AsyncMock]:
    client = ctrl._matter_client
    client.commission_with_code = AsyncMock(wraps=client.commission_with_code)
    client.commission_on_network = AsyncMock(wraps=client.commission_on_network)
    return client.commission_with_code, client.commission_on_network


async def test_qr_on_network_discovery_commissions_network_only(controller):
    # matterjs-server may run without Bluetooth; a non-network_only QR
    # commission fails there with "Bluetooth commissioning is not available".
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "IP")
    with_code, _on_network = _spy_commissioning(ctrl)

    await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.qr, value="MT:Y.K9042C00KA0648G00"))
    with_code.assert_awaited_once_with("MT:Y.K9042C00KA0648G00", network_only=True)


async def test_qr_on_ble_discovery_keeps_ble_commissioning(controller):
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "BLE")
    with_code, _on_network = _spy_commissioning(ctrl)

    await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.qr, value="MT:Y.K9042C00KA0648G00"))
    with_code.assert_awaited_once()
    assert with_code.await_args is not None and with_code.await_args.kwargs.get("network_only", False) is False


async def test_code_on_network_discovery_commissions_manual_code_network_only(controller):
    # commission_on_network takes the raw setup PIN, not the 11-digit manual pairing code.
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "IP")
    with_code, on_network = _spy_commissioning(ctrl)

    await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value="3497-011-2332"))
    with_code.assert_awaited_once_with("34970112332", network_only=True)
    on_network.assert_not_awaited()


@pytest.mark.parametrize(("pairing_hint", "is_on_network"), [(None, True), (0x0002, False)])
def test_code_option_offers_the_matter_manual_code_mask(pairing_hint: int | None, is_on_network: bool):
    mapper = MatterMapper(lambda s: uuid4(), lambda d, s: uuid4())
    options = mapper.define_credentials_options(1, pairing_hint, is_on_network=is_on_network)
    assert options == [CredentialsType.code]
    assert isinstance(options[0], CredentialsOption)
    assert options[0].mask == "DDDD-DDD-DDDD"


async def test_raw_setup_pin_on_network_discovery_commissions_on_network(controller):
    # 8 digits is the raw setup PIN, which only commission_on_network accepts.
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "IP")
    with_code, on_network = _spy_commissioning(ctrl)

    await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value="2020-2021"))
    on_network.assert_awaited_once_with(20202021)
    with_code.assert_not_awaited()


async def test_raw_setup_pin_on_ble_discovery_is_rejected(controller):
    # A BLE-only device has no IP yet, and a raw PIN carries no discriminator for a BLE scan.
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "BLE")
    with_code, on_network = _spy_commissioning(ctrl)

    with pytest.raises(ValueError, match="setup PIN"):
        await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value="20202021"))
    with_code.assert_not_awaited()
    on_network.assert_not_awaited()


@pytest.mark.parametrize(
    ("transport", "value", "expected_code"),
    [
        ("BLE", "3497-011-2332", "34970112332"),
        ("IP", "3497 0112 3320 0000 0001 2", "349701123320000000012"),
        ("IP", "MT:Y.K9042C00KA0648G00", "MT:Y.K9042C00KA0648G00"),
    ],
)
async def test_manual_and_qr_codes_entered_as_code_commission_with_code(
    controller, transport: str, value: str, expected_code: str
):
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, transport)
    with_code, on_network = _spy_commissioning(ctrl)

    await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value=value))
    with_code.assert_awaited_once_with(expected_code, network_only=transport != "BLE")
    on_network.assert_not_awaited()


@pytest.mark.parametrize("value", ["12345", "123456789012", "not a code"])
async def test_pairing_code_of_unknown_length_is_rejected(controller, value: str):
    ctrl, _output = controller
    discovery = await _discovery_over(ctrl, "IP")
    with_code, on_network = _spy_commissioning(ctrl)

    with pytest.raises(ValueError, match="pairing code"):
        await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value=value))
    with_code.assert_not_awaited()
    on_network.assert_not_awaited()


async def test_timed_invoke_follows_the_command(controller, monkeypatch):
    from chip.clusters.Objects import AdministratorCommissioning, OnOff

    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    timeouts: list[int | None] = []

    async def send_device_command(node_id, endpoint_id, command, timed_request_timeout_ms=None, **kwargs):
        timeouts.append(timed_request_timeout_ms)

    monkeypatch.setattr(ctrl._matter_client, "send_device_command", send_device_command)
    for endpoint_id, cluster_id, command_id in (
        (0, AdministratorCommissioning.id, AdministratorCommissioning.Commands.RevokeCommissioning.command_id),
        (13, OnOff.id, OnOff.Commands.Toggle.command_id),
    ):
        param_id = ctrl._mapper.command_parameter_uuid(device_id, endpoint_id, cluster_id, command_id)
        param = next(p for p in state.parameters if p.id == param_id)
        await ctrl.send_command(DeviceCommand(device_id=device_id, parameter_id=param.id, value=None), device, param)
    assert timeouts == [1000, None]


async def test_hidden_main_candidate_does_not_block_a_visible_one(controller, monkeypatch):
    from chip.clusters.Objects import LevelControl, OnOff

    from majordom_matter.matter_spec import MainParameterSpec

    monkeypatch.setattr(
        "majordom_matter.controller.MAIN_PARAMETER_BY_CLUSTER",
        {
            LevelControl.id: MainParameterSpec(LevelControl.Commands.Step.command_id, None),  # a `setting`
            OnOff.id: MainParameterSpec(OnOff.Attributes.OnOff.attribute_id, None, is_attribute=True),
        },
    )
    ctrl, _output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    assert state.main_parameter == ctrl._mapper.attribute_parameter_uuid(device_id, 13, OnOff.id, 0x00)
    assert state.can_set_main_parameter(state.main_parameter)


async def test_fetch_normalizes_values_like_the_subscription(controller):
    from chip.clusters.Objects import BasicInformation, Descriptor, NetworkCommissioning

    ctrl, output = controller
    device_id = await _commission(ctrl)
    output.events.clear()  # the pairing's fetch
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    last_network_id = ctrl._mapper.attribute_parameter_uuid(device_id, 0, NetworkCommissioning.id, 0x06)
    server_list = ctrl._mapper.attribute_parameter_uuid(device_id, 0, Descriptor.id, 0x01)
    capability_minima = ctrl._mapper.attribute_parameter_uuid(device_id, 0, BasicInformation.id, 0x13)

    ctrl._matter_client.fire_attribute_update("0/49/6", b"\x01\x02\xff")  # bytes
    await _wait(lambda: any(e.parameter_id == last_network_id for e in output.events))
    subscribed = next(e.value for e in output.events if e.parameter_id == last_network_id)
    fetched = {p.id: p.value for p in (await ctrl.fetch(device)).parameters}

    assert fetched[last_network_id] == subscribed == "AQL/"
    assert fetched[server_list] == [29, 31, 40, 42, 48, 49, 50, 51, 52, 60, 62, 63, 64]
    assert fetched[capability_minima] == {"caseSessionsPerFabric": 3, "subscriptionsPerFabric": 65535}


async def test_subscription_parses_raw_json_like_fetch(controller):
    from chip.clusters.Objects import BasicInformation, ElectricalEnergyMeasurement
    from matter_server.common.models import EventType

    ctrl, output = controller
    device_id = await _commission(ctrl)
    output.events.clear()  # the pairing's fetch
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)

    def subscribed(parameter_id: UUID):
        return next((e.value for e in reversed(output.events) if e.parameter_id == parameter_id), None)

    # matterjs-server pushes raw JSON: a struct keyed by field id, not by name.
    capability_minima = ctrl._mapper.attribute_parameter_uuid(device_id, 0, BasicInformation.id, 0x13)
    ctrl._matter_client.fire_attribute_update("0/40/19", {"0": 4, "1": 3})
    await _wait(lambda: subscribed(capability_minima) is not None)
    pushed = subscribed(capability_minima)
    fetched = {p.id: p.value for p in (await ctrl.fetch(device)).parameters}
    assert pushed == fetched[capability_minima]
    assert fetched[capability_minima] == {"caseSessionsPerFabric": 4, "subscriptionsPerFabric": 3}

    # A scaled struct: the energy (mWh) is unwrapped and scaled to kWh, as pairing/fetch do.
    cluster_id = ElectricalEnergyMeasurement.id
    energy = ctrl._mapper.attribute_parameter_uuid(device_id, 1, cluster_id, 0x01)
    ctrl._make_callback(device_id, energy, cluster_id, 0x01)(EventType.ATTRIBUTE_UPDATED, {"0": 5_000_000})
    await _wait(lambda: subscribed(energy) is not None)
    parsed = ElectricalEnergyMeasurement.Structs.EnergyMeasurementStruct(energy=5_000_000)
    assert subscribed(energy) == ctrl._mapper.attribute_value(cluster_id, 0x01, parsed) == 5


async def test_start_hands_the_hub_networks_to_matter_server(monkeypatch):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    controller = _matter(build_test_platform(wifi=WifiCredentials("home", "secret"), thread_dataset="0e08abcd"))
    await controller.start()
    assert cast(FakeMatterClient, controller._matter_client).networks == {
        "wifi": ("home", "secret"),
        "thread": "0e08abcd",
    }
    await controller.stop()


async def _refuse(self: FakeMatterClient, *args: Any):
    raise UnknownError("refused")  # matterjs-server answers with an error


async def test_a_network_matterjs_server_refuses_at_start_leaves_matter_running(monkeypatch):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    monkeypatch.setattr(FakeMatterClient, "set_thread_operational_dataset", _refuse)
    controller = _matter(build_test_platform(thread_dataset="0e08abcd"))
    await controller.start()  # it still serves every device it has, and Wi-Fi and Ethernet ones
    await _wait(lambda: bool(controller.discoveries))
    await controller.stop()


async def test_a_network_matterjs_server_refuses_on_reconnect_leaves_matter_connected(controller, monkeypatch):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    monkeypatch.setattr(FakeMatterClient, "set_wifi_credentials", _refuse)
    before, ctrl.platform = ctrl.platform, replace(ctrl.platform, wifi=WifiCredentials("home", "secret"))
    assert await ctrl.platform_facts_did_change(before)  # in place
    output.connected_devices.clear()
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    lost.server.restore()  # its container recreated
    await _wait(lambda: output.connected_devices == [device_id])
    assert ctrl._matter_client is not lost
    assert output.error_log == []


@pytest.mark.parametrize(
    ("facts", "networks"),
    [
        ({"thread_dataset": "0e08abcd"}, {"thread": "0e08abcd"}),
        ({"wifi": WifiCredentials("home", "secret")}, {"wifi": ("home", "secret")}),
    ],
)
async def test_a_new_network_reaches_matter_server_in_place(
    controller, facts: dict[str, Any], networks: dict[str, Any]
):
    ctrl, _ = controller
    before, ctrl.platform = ctrl.platform, replace(ctrl.platform, **facts)
    assert await ctrl.platform_facts_did_change(before)
    await _wait(lambda: cast(FakeMatterClient, ctrl._matter_client).networks == networks)


async def test_a_new_network_matter_server_doesnt_answer_holds_neither_the_hook_nor_matter(controller):
    ctrl, output = controller
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.is_answering = False  # busy or hung, its connection open
    before, ctrl.platform = ctrl.platform, replace(ctrl.platform, thread_dataset="0e08abcd")
    assert await asyncio.wait_for(ctrl.platform_facts_did_change(before), 1)

    server.lose()  # with the call still waiting for its answer
    await _wait(lambda: "server-unreachable" in output.errors)
    server.is_answering = True
    server.restore()
    await _wait(lambda: "server-unreachable" not in output.errors)
    assert cast(FakeMatterClient, ctrl._matter_client).networks == {"thread": "0e08abcd"}


async def test_a_new_network_during_a_reconnect_reaches_the_new_connection(controller, monkeypatch):
    ctrl, _ = controller
    lost = cast(FakeMatterClient, ctrl._matter_client)
    is_listening, is_dumped = asyncio.Event(), asyncio.Event()  # the node dump makes a new connection ready
    start_listening = FakeMatterClient.start_listening

    async def dumping_nodes(self: FakeMatterClient, init_ready: asyncio.Event | None = None):
        is_listening.set()
        await is_dumped.wait()
        await start_listening(self, init_ready)

    monkeypatch.setattr(FakeMatterClient, "start_listening", dumping_nodes)
    lost.lose_server()
    lost.server.restore()
    await asyncio.wait_for(is_listening.wait(), 1)

    before, ctrl.platform = ctrl.platform, replace(ctrl.platform, thread_dataset="0e08abcd")
    assert await ctrl.platform_facts_did_change(before)
    assert ctrl._matter_client is lost  # not the new connection before it is ready: its node dump comes first
    is_dumped.set()
    await _wait(lambda: cast(FakeMatterClient, ctrl._matter_client).networks == {"thread": "0e08abcd"})
    assert lost.networks == {}


async def test_a_new_thread_network_reaches_a_lost_matter_server_once_it_is_back(controller):
    ctrl, output = controller
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    await _wait(lambda: "server-unreachable" in output.errors)
    before, ctrl.platform = ctrl.platform, replace(ctrl.platform, thread_dataset="0e08abcd")
    assert await ctrl.platform_facts_did_change(before)
    lost.server.restore()
    await _wait(lambda: "server-unreachable" not in output.errors)
    assert cast(FakeMatterClient, ctrl._matter_client).networks == {"thread": "0e08abcd"}


async def test_a_device_whose_node_is_gone_doesnt_stop_matter_from_starting(monkeypatch):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    controller = _matter(build_test_platform())
    # left by a commissioning that failed, or a reset matterjs-server
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(
            MatterDeviceState(
                id=UUID(int=7),
                physical_id=UUID(int=70),
                name="Bulb",
                room_id=UUID(int=1),
                transport="BLE",
                integration="matter",
                manufacturer=None,
                parameters=[],
                integration_data=MatterDeviceIntegrationData(node_id=0),
            )
        )
    await controller.start()
    assert cast(RecordingControllerOutput, controller.output).lost_devices == [UUID(int=70)]  # the app hears it too
    await controller.stop()


@pytest.mark.parametrize("credentials", [None, ProvidedCredentials(type=CredentialsType.none)])
async def test_a_node_on_the_fabric_without_a_device_is_added_as_it_is(monkeypatch, credentials):
    server = FakeMatterServer()
    server.commissioned = True  # by a pairing that ended before its device was saved, or a device deleted since
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FakeMatterClient, server=server))
    controller = _matter(build_test_platform())
    await controller.start()
    (discovery,) = controller.discoveries.values()
    assert discovery.expected_credentials_options == [CredentialsType.none]

    paired = await _pair(controller, discovery, credentials)
    async with controller.platform.device_repository(controller) as repo:
        device = await repo.get(physical_id=paired.physical_id, as_=MatterDevice)
    assert device is not None and device.integration_data.node_id == FAKE_NODE_ID
    assert paired.physical_id != discovery.id
    assert cast(RecordingControllerOutput, controller.output).connected_devices == [paired.physical_id]
    assert controller.discoveries == {}
    await controller.stop()


async def test_a_device_that_never_finished_commissioning_unpairs(controller):
    controller, _ = controller
    device = MatterDevice(
        id=UUID(int=8),
        physical_id=UUID(int=80),
        name="Bulb",
        room_id=UUID(int=1),
        transport="BLE",
        integration="matter",
        manufacturer=None,
        integration_data=MatterDeviceIntegrationData(node_id=0),
    )
    await controller.unpair(device)
    assert controller._matter_client.removed_nodes == []


async def test_matter_reconnects_once_a_lost_matter_server_is_back(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    output.connected_devices.clear()
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    await _wait(lambda: output.lost_devices == [device_id])
    await asyncio.sleep(0.1)  # a few failed attempts
    lost.server.restore()
    await _wait(lambda: output.connected_devices == [device_id])
    lost_server = IntegrationError("server-unreachable", "Lost the connection to the Matter server, reconnecting.")
    assert output.error_log == [lost_server, "server-unreachable"]  # reported, then resolved

    output.events.clear()
    cast(FakeMatterClient, ctrl._matter_client).fire_attribute_update("13/6/0", True)
    await _wait(lambda: bool(output.events))  # subscribed again on the new connection


async def test_a_matter_server_back_at_the_first_reconnect_reports_no_error(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    output.connected_devices.clear()
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    lost.server.restore()  # e.g. its container recreated
    await _wait(lambda: output.connected_devices == [device_id])
    assert output.error_log == []


async def test_a_lost_matter_server_is_reported_only_once_the_outage_lasted(controller, monkeypatch):
    ctrl, output = controller
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.3)  # 15 s on a hub
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost_at = asyncio.get_running_loop().time()
    lost.lose_server()
    await asyncio.sleep(0.1)  # a few failed attempts: an outage, yet maybe a container recreated
    assert output.error_log == []
    await _wait(lambda: "server-unreachable" in output.errors)
    assert asyncio.get_running_loop().time() - lost_at >= 0.3
    lost.server.restore()
    await _wait(lambda: "server-unreachable" not in output.errors)


async def test_a_matter_server_dropping_every_connection_after_its_node_list_is_reported(controller, monkeypatch):
    """Each connection holds for a moment only: the drops add up to one outage, until a connection holds."""
    ctrl, output = controller
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.3)

    async def dropping(self: FakeMatterClient, init_ready: asyncio.Event | None = None):
        if init_ready is not None:
            init_ready.set()  # its node list
        await asyncio.sleep(0.05)

    monkeypatch.setattr(FakeMatterClient, "start_listening", dropping)
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.lose()
    server.restore()
    await _wait(lambda: "server-unreachable" in output.error_log)  # reported, and cleared at the next reconnect
    lost_server = IntegrationError("server-unreachable", "Lost the connection to the Matter server, reconnecting.")
    assert output.error_log[:2] == [lost_server, "server-unreachable"]


async def test_a_matter_server_dropping_every_connection_is_tried_less_and_less_often(controller, monkeypatch):
    ctrl, _ = controller
    connections = 0

    async def dropping(self: FakeMatterClient, init_ready: asyncio.Event | None = None):
        nonlocal connections
        connections += 1
        if init_ready is not None:
            init_ready.set()  # its node list, then it drops

    monkeypatch.setattr(FakeMatterClient, "start_listening", dropping)
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.lose()
    server.restore()
    await asyncio.sleep(0.3)
    assert connections <= 6  # one outage: back after 0.01, 0.03, 0.07, 0.15 s, not every 10 ms


async def test_a_matter_server_lost_again_soon_after_it_came_back_is_reported_at_once(controller, monkeypatch):
    ctrl, output = controller
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.3)
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.lose()
    await _wait(lambda: "server-unreachable" in output.errors)
    server.restore()
    await _wait(lambda: "server-unreachable" not in output.errors)  # the devices work again

    server.lose()  # the same outage: the connection didn't hold
    await asyncio.sleep(0.05)
    assert "server-unreachable" in output.errors


async def test_a_matter_server_lost_long_after_it_came_back_is_a_new_outage(controller, monkeypatch):
    ctrl, output = controller
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.3)
    monkeypatch.setattr(MatterController, "_STABLE_CONNECTION", 0.2)  # STABLE_RUN (5 min) on a hub
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.lose()
    await _wait(lambda: "server-unreachable" in output.errors)
    server.restore()
    await _wait(lambda: "server-unreachable" not in output.errors)
    await asyncio.sleep(0.3)  # held: the outage ended

    server.lose()
    await asyncio.sleep(0.05)
    assert "server-unreachable" not in output.errors  # not yet: this outage only began


async def test_a_matter_server_dropping_every_connection_before_it_speaks_is_unreachable(controller, monkeypatch):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    output.connected_devices.clear()
    start_listening = FakeMatterClient.start_listening

    async def dropped(self: FakeMatterClient, init_ready: asyncio.Event | None = None):
        return None  # accepted, then closed before its node dump

    monkeypatch.setattr(FakeMatterClient, "start_listening", dropped)
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    lost.server.restore()
    await _wait(lambda: "server-unreachable" in output.errors)
    assert output.lost_devices == [device_id] and output.connected_devices == []

    monkeypatch.setattr(FakeMatterClient, "start_listening", start_listening)
    await _wait(lambda: "server-unreachable" not in output.errors)
    assert output.connected_devices == [device_id]


async def test_a_start_reports_the_devices_on_the_fabric_connected(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    await ctrl.stop()  # the Hub marks its devices unavailable
    output.connected_devices.clear()
    await ctrl.start()
    assert output.connected_devices == [device_id]


async def test_a_start_leaves_a_device_matterjs_server_cant_reach_as_the_hub_marked_it(controller):
    ctrl, output = controller
    await _commission(ctrl)
    server = cast(FakeMatterClient, ctrl._matter_client).server
    await ctrl.stop()  # the Hub marks its devices unavailable, and every device at boot
    output.connected_devices.clear()
    server.node.node_data.available = False  # unplugged meanwhile
    await ctrl.start()
    assert output.connected_devices == [] and output.lost_devices == []  # reported once it is back


async def test_stopping_matter_while_it_reconnects(monkeypatch):
    server = FakeMatterServer()
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FakeMatterClient, server=server))
    monkeypatch.setattr(MatterController, "_RECONNECT_DELAY", 0.01)
    monkeypatch.setattr(MatterController, "_UNREACHABLE_AFTER", 0.0)
    controller = _matter(build_test_platform())
    await controller.start()
    server.lose()
    output = cast(RecordingControllerOutput, controller.output)
    await _wait(lambda: bool(output.errors))
    await asyncio.sleep(0.1)  # a few failed attempts
    await asyncio.wait_for(controller.stop(), 2)
    assert list(output.errors) == ["server-unreachable"]


async def test_a_matter_server_gone_before_it_is_ready_fails_the_start(monkeypatch):
    class GoneAtOnce(FakeMatterClient):
        async def start_listening(self, init_ready: asyncio.Event | None = None):
            return None

    monkeypatch.setattr("majordom_matter.controller.MatterClient", GoneAtOnce)
    controller = _matter(build_test_platform())

    with pytest.raises(IntegrationUnavailableError):
        await asyncio.wait_for(controller.start(), 2)
    await controller.stop()  # as the runtime does after a failed start


async def test_stopping_matter_after_a_start_that_failed_late_leaves_nothing_running(monkeypatch):
    def unreadable(self: FakeMatterClient) -> list:
        raise RuntimeError("unreadable node dump")

    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    monkeypatch.setattr(FakeMatterClient, "get_nodes", unreadable)
    controller = _matter(build_test_platform())
    before = asyncio.all_tasks()

    with pytest.raises(RuntimeError):
        await controller.start()
    await controller.stop()
    assert [task for task in asyncio.all_tasks() - before if not task.done()] == []


async def test_stopping_matter_after_its_first_listener_failed(monkeypatch):
    class FailingListener(FakeMatterClient):
        async def start_listening(self, init_ready: asyncio.Event | None = None):
            await super().start_listening(init_ready)
            raise RuntimeError("listening failed")  # once its matterjs-server went away

    server = FakeMatterServer()
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FailingListener, server=server))
    monkeypatch.setattr(MatterController, "_RECONNECT_DELAY", 0.01)
    controller = _matter(build_test_platform())
    await controller.start()
    first = controller._matter_client
    server.lose()
    server.restore()
    await _wait(lambda: controller._matter_client is not first)
    await asyncio.wait_for(controller.stop(), 2)


async def test_stopping_matter_reports_no_error(monkeypatch):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    controller = _matter(build_test_platform())
    await controller.start()
    await controller.stop()
    await asyncio.sleep(0.1)
    assert cast(RecordingControllerOutput, controller.output).error_log == []


async def test_stopping_matter_ends_the_reports_a_device_started(controller):
    ctrl, _ = controller
    await _commission(ctrl)
    is_reporting, is_ended = asyncio.Event(), asyncio.Event()

    class Hung(RecordingControllerOutput):
        async def controller_did_receive_events(self, controller: AbstractController, events: Any):
            is_reporting.set()
            try:
                await asyncio.Event().wait()
            finally:
                is_ended.set()

    ctrl.output = Hung()
    cast(FakeMatterClient, ctrl._matter_client).fire_attribute_update("13/6/0", True)
    await asyncio.wait_for(is_reporting.wait(), 1)
    await ctrl.stop()
    assert is_ended.is_set()


async def test_stopping_matter_after_a_first_start_that_couldnt_connect_closes_its_session(monkeypatch):
    server = FakeMatterServer()
    server.up = False  # its port answers, its /ws doesn't yet
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FakeMatterClient, server=server))
    controller = _matter(build_test_platform())
    with pytest.raises(CannotConnect):
        await controller.start()
    session = controller._matter_client_session
    await controller.stop()  # as the runtime does after a failed start
    assert session.closed


async def test_stopping_matter_before_it_started(monkeypatch):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    await _matter(build_test_platform()).stop()  # the runtime stops one whose start never ran


async def test_stopping_matter_closes_its_session_though_the_client_fails_to_disconnect(monkeypatch):
    async def failing(self: FakeMatterClient):
        raise ConnectionResetError("matterjs-server reset the connection")

    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    monkeypatch.setattr(FakeMatterClient, "disconnect", failing)
    controller = _matter(build_test_platform())
    await controller.start()
    session = controller._matter_client_session
    with pytest.raises(ConnectionResetError):
        await controller.stop()
    assert session.closed


async def test_a_stopped_matter_says_it_isnt_started(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    discovery = next(iter(ctrl.discoveries.values()))
    await ctrl.stop()
    with pytest.raises(IntegrationUnavailableError):
        await ctrl.pair_device(
            discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
        )


async def test_a_reconnect_that_breaks_reports_matter_crashed(controller):
    ctrl, _ = controller
    await _commission(ctrl)

    class Locked(RecordingControllerOutput):
        async def controller_did_lose_device(
            self, controller: AbstractController, *, physical_id: UUID | None = None, device_id: UUID | None = None
        ):
            raise RuntimeError("database is locked")  # the Hub's

    output = ctrl.output = Locked()
    cast(FakeMatterClient, ctrl._matter_client).lose_server()
    await _wait(lambda: "crashed" in output.errors)
    assert not output.errors["crashed"].is_still_running  # the runtime restarts Matter


async def test_a_failure_other_than_an_outage_on_reconnect_reports_matter_crashed(controller, monkeypatch):
    ctrl, output = controller
    lost = cast(FakeMatterClient, ctrl._matter_client)

    def unreadable(self: FakeMatterClient) -> list:
        raise RuntimeError("unreadable node dump")

    monkeypatch.setattr(FakeMatterClient, "get_nodes", unreadable)
    lost.lose_server()
    lost.server.restore()
    await _wait(lambda: "crashed" in output.errors)
    assert "server-unreachable" not in output.errors  # not an outage: no reconnecting forever


async def test_a_pairing_landing_while_matter_reports_its_losses_leaves_it_reconnecting(controller, monkeypatch):
    ctrl, output = controller
    first = await _commission(ctrl)
    second = load_on_off_light_node({"0/40/15": "OTHER_SN"})
    second.node_data.node_id = FAKE_NODE_ID + 1  # on the fabric without a device: added as it is
    on_fabric = FakeMatterClient.get_nodes
    monkeypatch.setattr(FakeMatterClient, "get_nodes", lambda self: [*on_fabric(self), second])
    second_id = ctrl._fabric_discovery_id(second.node_id)
    discovery = output.received_discoveries[0].model_copy(
        update={"id": second_id, "expected_credentials_options": [CredentialsType.none]}
    )
    ctrl.discoveries[second_id] = discovery  # as offered at a start

    is_reporting = asyncio.Event()

    class Slow(RecordingControllerOutput):
        async def controller_did_lose_device(
            self, controller: AbstractController, *, physical_id: UUID | None = None, device_id: UUID | None = None
        ):
            is_reporting.set()
            await asyncio.sleep(0.1)  # the Hub's write and send

    output = ctrl.output = Slow()
    lost = cast(FakeMatterClient, ctrl._matter_client)
    lost.lose_server()
    await asyncio.wait_for(is_reporting.wait(), 1)
    draft = await ctrl.pair_device(discovery, draft_for(discovery), None)  # quick: nothing to commission
    assert draft.physical_id == ctrl._node_device_id(second)
    lost.server.restore()
    await _wait(lambda: set(output.connected_devices) == {first} and ctrl._matter_client is not lost)
    assert output.error_log == []


async def _pairing_in_flight(ctrl: MatterController) -> asyncio.Task:
    """A pairing whose commissioning waits for matterjs-server (a Thread one takes a minute)."""
    await _wait(lambda: bool(ctrl.discoveries))
    discovery = next(iter(ctrl.discoveries.values()))
    cast(FakeMatterClient, ctrl._matter_client).server.is_answering = False
    credentials = ProvidedCredentials(type=CredentialsType.code, value="20202021")
    pairing = asyncio.create_task(_pair(ctrl, discovery, credentials))
    await asyncio.sleep(0.05)
    return pairing


async def test_a_pairing_cut_short_by_a_lost_matterjs_server_says_why(controller):
    ctrl, _ = controller
    pairing = await _pairing_in_flight(ctrl)
    cast(FakeMatterClient, ctrl._matter_client).lose_server()  # the client cancels the calls waiting for an answer
    with pytest.raises(IntegrationUnavailableError, match="ended during the pairing"):  # the app says why
        await pairing


async def test_a_pairing_cancelled_itself_stays_cancelled(controller):
    ctrl, _ = controller
    pairing = await _pairing_in_flight(ctrl)
    pairing.cancel()  # the Hub's request ended
    with pytest.raises(asyncio.CancelledError):
        await pairing


@pytest.mark.parametrize(
    ("call", "during"),
    [("send_command", "the command"), ("identify", "the identification"), ("unpair", "the unpairing")],
)
async def test_a_call_cut_short_by_a_lost_matterjs_server_says_why(controller, call: str, during: str):
    ctrl, _ = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    toggle = next(p for p in state.parameters if p.integration_data.type is MatterParameterTypeEnum.command)
    command = DeviceCommand(device_id=device_id, parameter_id=toggle.id, value=None)
    calls = {
        "send_command": lambda: ctrl.send_command(command, device, toggle),
        "identify": lambda: ctrl.identify(device),
        "unpair": lambda: ctrl.unpair(device),
    }
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.is_answering = False
    waiting = asyncio.create_task(calls[call]())
    await asyncio.sleep(0.05)
    server.lose()  # the client cancels the calls waiting for an answer
    with pytest.raises(IntegrationUnavailableError, match=f"ended during {during}$"):
        await waiting


async def test_a_matter_server_gone_during_the_hand_over_on_reconnect_is_reconnected(monkeypatch):
    server = FakeMatterServer()
    monkeypatch.setattr("majordom_matter.controller.MatterClient", partial(FakeMatterClient, server=server))
    monkeypatch.setattr(MatterController, "_RECONNECT_DELAY", 0.01)
    controller = _matter(build_test_platform(thread_dataset="0e08abcd"))
    await controller.start()
    first = controller._matter_client
    server.is_answering = False
    server.lose()
    server.restore()
    await _wait(lambda: controller._matter_client is not first)  # its hand-over waits for an answer
    second = controller._matter_client
    server.is_answering = True
    server.lose()  # the client cancels the hand-over
    server.restore()
    await _wait(lambda: controller._matter_client is not second)
    assert cast(FakeMatterClient, controller._matter_client).networks == {"thread": "0e08abcd"}
    await controller.stop()


async def test_mdns_discovery_goes_on_after_matter_server_went_away_mid_call(controller):
    ctrl, _ = controller
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.is_answering = False
    discovering = asyncio.create_task(ctrl._matter_discovery_loop(interval=0.01))
    await asyncio.sleep(0.05)
    server.lose()  # the client cancels the listing waiting for an answer
    await asyncio.sleep(0.05)
    assert not discovering.done()
    discovering.cancel()


async def test_mdns_discovery_logs_each_outage_once_as_a_warning(controller, caplog):
    ctrl, _ = controller
    server = cast(FakeMatterClient, ctrl._matter_client).server
    server.lose()
    discovering = asyncio.create_task(ctrl._matter_discovery_loop(interval=0.01))
    await asyncio.sleep(0.1)  # some listings fail
    server.restore()
    await asyncio.sleep(0.1)  # reconnected: listed again
    server.lose()
    await asyncio.sleep(0.1)
    discovering.cancel()
    assert [r.levelno for r in caplog.records if "discovery" in r.getMessage()] == [logging.WARNING] * 2


@pytest.fixture
def uninterviewed(monkeypatch) -> MatterNode:
    """A node on the fabric matterjs-server hasn't interviewed yet: no attributes, so no device info."""
    node = MatterNode(replace(load_on_off_light_node().node_data, node_id=9, attributes={}))
    on_fabric = FakeMatterClient.get_nodes
    monkeypatch.setattr(FakeMatterClient, "get_nodes", lambda self: [*on_fabric(self), node])
    return node


async def test_a_node_matterjs_server_hasnt_interviewed_is_left_out_at_start(monkeypatch, uninterviewed):
    monkeypatch.setattr("majordom_matter.controller.MatterClient", FakeMatterClient)
    controller = _matter(build_test_platform())
    await controller.start()
    await _wait(lambda: bool(controller.discoveries))
    assert [d.device_name for d in controller.discoveries.values()] == ["TEST_PRODUCT"]  # the commissionable one
    await controller.stop()


async def test_a_node_matterjs_server_hasnt_interviewed_doesnt_stop_a_pairing(controller, uninterviewed):
    ctrl, output = controller
    await _commission(ctrl)
    assert output.connected_devices


async def test_a_pairing_reports_and_saves_nothing_it_is_the_hubs_to_do(controller):
    ctrl, output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    draft = await ctrl.pair_device(
        discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )
    node = cast(FakeMatterClient, ctrl._matter_client).get_node(FAKE_NODE_ID)
    assert draft.physical_id == ctrl._node_device_id(node)
    assert draft.integration_data.node_id == FAKE_NODE_ID and draft.available
    assert draft.parameters == [] and draft.main_parameter is None  # fetch reads them, once the Hub saved it
    assert output.connected_devices == [] and output.events == []
    async with ctrl.platform.device_repository(ctrl) as repo:
        assert await repo.get(physical_id=draft.physical_id) is None


async def test_a_failure_after_the_commissioning_leaves_the_node_on_the_fabric_to_retry(controller, monkeypatch):
    ctrl, output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()

    with monkeypatch.context() as patched:
        patched.setattr(MatterController, "_resolve_node_device_id", AsyncMock(return_value=None))
        with pytest.raises(MatterUnexpectedError):
            await ctrl.pair_device(
                discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
            )

    client = cast(FakeMatterClient, ctrl._matter_client)
    assert client.removed_nodes == []  # nothing undone: the node stays on the fabric
    (fabric,) = ctrl.discoveries.values()  # no longer commissionable: offered as it is
    assert fabric.id != discovery.id and output.lost_discoveries == [discovery.id]
    device = await _pair(ctrl, fabric, None)  # the retry, from a Hub-side clean state
    assert device.integration_data.node_id == FAKE_NODE_ID and device.parameters
    assert ctrl.discoveries == {} and client.removed_nodes == []


async def test_a_paired_node_is_not_offered_while_the_hub_saves_it(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    await ctrl.pair_device(
        discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )
    assert ctrl.discoveries == {}


@pytest.mark.parametrize(
    "device_type, category",
    [
        (10, "security"),
        (514, "security"),
        (269, "light"),
        (263, "sensors"),
        (118, "fire_protection"),
        (66, "leak_protection"),
        (15, "other"),
        (266, None),  # a plug: what it drives may be a garage door
        (271, None),
        (0xFFF1, None),
        (None, None),
    ],
)
async def test_a_device_on_the_network_is_offered_under_its_category(controller, device_type, category):
    ctrl, _ = controller
    node = CommissionableNodeData(instance_name="TWIN", addresses=["fd00::2"], device_type=device_type)
    ctrl._heard_over_mdns(node, asyncio.get_running_loop().time())
    await ctrl._offer_advertisements()
    assert ctrl.discoveries[ctrl._mapper.discovery_uuid("TWIN")].device_category == category


@pytest.mark.parametrize(
    "types, category",
    [
        ({"13/29/0": [256]}, "light"),
        ({"13/29/0": [769, 10]}, "security"),
        ({"13/29/0": [263, 262]}, "sensors"),
        ({"13/29/0": [266], "14/29/0": [770]}, "climate"),  # a plug that measures the temperature
        ({"13/29/0": [266, 257]}, "light"),
        ({"13/29/0": [266, 10]}, "security"),
        ({"13/29/0": [15, 17]}, "other"),
        ({"13/29/0": [266], "14/29/0": [15]}, None),  # with a button
        ({"13/29/0": [266, 1296]}, None),  # a plug that meters what it drives
        ({"13/29/0": [17]}, None),  # a power source says nothing of what it powers
    ],
)
async def test_a_node_on_the_fabric_is_offered_under_its_endpoints_category(controller, types, category):
    ctrl, _ = controller
    listed = {path: [{"0": number, "1": 1} for number in numbers] for path, numbers in types.items()}
    offered = ctrl._fabric_discovery(load_on_off_light_node(listed))
    assert offered.device_category == category


async def test_a_pairing_the_hub_never_saved_is_offered_again_as_its_fabric_node(controller, monkeypatch):
    ctrl, output = controller
    monkeypatch.setattr("majordom_matter.controller.UNSAVED_PAIRING_TIMEOUT", 0.05)
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    first = await ctrl.pair_device(
        discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )
    # the Hub refused the id or failed to save: nothing saved, nothing undone

    fabric_id = ctrl._fabric_discovery_id(FAKE_NODE_ID)
    await _wait(lambda: fabric_id in ctrl.discoveries)
    assert fabric_id != first.physical_id
    again = await _pair(ctrl, ctrl.discoveries[fabric_id], None)

    assert again.physical_id == first.physical_id and again.integration_data.node_id == FAKE_NODE_ID
    assert ctrl.discoveries == {}  # saved and fetched: offered no more
    assert cast(FakeMatterClient, ctrl._matter_client).removed_nodes == []


async def test_a_rolled_back_pairing_is_offered_again_at_once_as_its_fabric_node(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    first = await ctrl.pair_device(
        discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )

    await ctrl.unpair(MatterDevice.model_validate(first.model_dump()))  # the Hub failed to save it
    await ctrl.unpair(MatterDevice.model_validate(first.model_dump()))  # and again: nothing more

    fabric_id = ctrl._fabric_discovery_id(FAKE_NODE_ID)
    assert fabric_id in ctrl.discoveries and not ctrl._unsaved_pairings
    assert cast(FakeMatterClient, ctrl._matter_client).removed_nodes == []
    again = await _pair(ctrl, ctrl.discoveries[fabric_id], None)
    assert again.physical_id == first.physical_id


async def test_a_fetch_of_the_paired_node_means_the_hub_saved_it(controller, monkeypatch):
    ctrl, _ = controller
    monkeypatch.setattr("majordom_matter.controller.UNSAVED_PAIRING_TIMEOUT", 0.05)
    await _commission(ctrl)  # pairs and fetches
    await asyncio.sleep(0.15)
    assert ctrl.discoveries == {}


async def test_an_id_another_record_holds_is_refused_before_anything_is_mapped(controller):
    ctrl, output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (commissionable,) = ctrl.discoveries.values()
    node = load_on_off_light_node()
    taken = ctrl._node_device_id(node)
    holder = uuid4()
    ctrl.platform = build_test_platform(
        store={holder: {"name": "Old bulb", "is_paired": False, "physical_id": str(taken)}}
    )

    draft = draft_for(commissionable)
    draft_id = draft.id
    with pytest.raises(DeviceIdTakenError) as refusal:
        await ctrl.pair_device(commissionable, draft, ProvidedCredentials(type=CredentialsType.code, value="20202021"))
    assert (refusal.value.physical_id, refusal.value.device_id, refusal.value.name, refusal.value.is_paired) == (
        taken,
        holder,
        "Old bulb",
        False,
    )
    assert draft.id == draft_id and draft.parameters == []
    # on the fabric now, no longer commissionable: offered as it is, for the user to merge into the record
    (offered,) = ctrl.discoveries.values()
    assert offered.id == ctrl._fabric_discovery_id(FAKE_NODE_ID) and offered.expected_credentials_options == [
        CredentialsType.none
    ]
    assert output.lost_discoveries == [commissionable.id]


async def test_the_record_the_user_picked_takes_the_node_in_place_of_its_old_one(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (commissionable,) = ctrl.discoveries.values()
    node = load_on_off_light_node()
    taken = ctrl._node_device_id(node)
    holder = uuid4()
    ctrl.platform = build_test_platform(store={holder: {"name": "Old bulb", "physical_id": str(taken)}})

    picked = draft_for(commissionable).model_copy(update={"id": holder, "physical_id": taken, "name": "Old bulb"})
    picked.integration_data.node_id = 7  # the node it had before a factory reset
    draft = await ctrl.pair_device(
        commissionable, picked, ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )
    assert (draft.id, draft.physical_id, draft.name, draft.integration_data.node_id) == (
        holder,
        taken,
        "Old bulb",
        FAKE_NODE_ID,
    )


async def test_fetch_follows_the_device_once_however_often_it_runs(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    client = cast(FakeMatterClient, ctrl._matter_client)
    subscriptions = len(client._subscriptions)
    assert subscriptions  # the first fetch subscribed

    await ctrl.fetch(device)
    await ctrl.fetch(device)
    assert len(client._subscriptions) == subscriptions
    output.events.clear()
    client.fire_attribute_update("13/6/0", True)
    await _wait(lambda: bool(output.events))
    await asyncio.sleep(0.05)
    assert len(output.events) == 1  # not once per fetch


async def test_fetch_of_a_node_that_does_not_answer_is_not_a_failure(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    ctrl._matter_client.get_node(FAKE_NODE_ID).node_data.available = False
    output.events.clear()
    assert await ctrl.fetch(device) is None  # the Hub keeps what it has
    assert output.events == []


async def test_unpair_of_a_node_that_does_not_answer_changes_nothing(controller):
    ctrl, output = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
    client = cast(FakeMatterClient, ctrl._matter_client)
    client.get_node(FAKE_NODE_ID).node_data.available = False

    with pytest.raises(DeviceUnreachableError):
        await ctrl.unpair(device)
    assert client.removed_nodes == [] and FAKE_NODE_ID in {node.node_id for node in client.get_nodes()}
    async with ctrl.platform.device_repository(ctrl) as repo:
        assert await repo.get(physical_id=device_id) is not None

    client.get_node(FAKE_NODE_ID).node_data.available = True
    await ctrl.fetch(device)  # the device kept: still followed once, not twice
    output.events.clear()
    client.fire_attribute_update("13/6/0", True)
    await _wait(lambda: bool(output.events))
    await asyncio.sleep(0.05)
    assert len(output.events) == 1


async def test_a_parameter_the_device_refuses_is_left_out_of_the_next_fetch(controller, monkeypatch):
    ctrl, _ = controller
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    toggle = next(p for p in state.parameters if p.integration_data.type is MatterParameterTypeEnum.command)
    refuse = AsyncMock(side_effect=UnknownError("Unsupported command (0x81)"))
    monkeypatch.setattr(ctrl._matter_client, "send_device_command", refuse)

    with pytest.raises(CommandRejectedError):
        await ctrl.send_command(DeviceCommand(device_id=device_id, parameter_id=toggle.id, value=None), device, toggle)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        assert (await repo.state(physical_id=device_id)).parameters_dict.keys() == state.parameters_dict.keys()
    assert device.integration_data.black_list == [toggle.id]
    read = await ctrl.fetch(device)
    assert toggle.id not in read.parameters_dict and read.parameters_dict.keys() < state.parameters_dict.keys()


async def _tap_toggle(ctrl):
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        state = await repo.state(physical_id=device_id, as_=MatterDeviceState)
    toggle = next(p for p in state.parameters if p.integration_data.type is MatterParameterTypeEnum.command)
    return device, toggle


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (NodeNotReady("not ready"), DeviceUnreachableError),
        (NodeNotExists("gone"), DeviceNotFoundError),
        (NotConnected("closed"), IntegrationUnavailableError),
        (UnknownError("Busy (0x9c)"), CommandRejectedError),
    ],
)
async def test_send_command_hands_a_library_error_on_as_its_device_error_family(
    controller, monkeypatch, raised, expected
):
    ctrl, _ = controller
    device, toggle = await _tap_toggle(ctrl)
    monkeypatch.setattr(ctrl._matter_client, "send_device_command", AsyncMock(side_effect=raised))

    with pytest.raises(expected) as caught:
        await ctrl.send_command(DeviceCommand(device_id=device.id, parameter_id=toggle.id, value=None), device, toggle)
    assert caught.value.__cause__ is raised
    async with ctrl.platform.device_repository(ctrl) as repo:
        assert (await repo.get(physical_id=device.physical_id, as_=MatterDevice)).integration_data.black_list == []


async def test_send_command_to_an_unknown_node_is_device_not_found(controller):
    ctrl, _ = controller
    device, toggle = await _tap_toggle(ctrl)
    device.integration_data.node_id += 1
    with pytest.raises(DeviceNotFoundError):
        await ctrl.send_command(DeviceCommand(device_id=device.id, parameter_id=toggle.id, value=None), device, toggle)


async def test_send_command_with_a_stopped_matter_is_integration_unavailable(controller):
    ctrl, _ = controller
    device, toggle = await _tap_toggle(ctrl)
    await ctrl.stop()
    with pytest.raises(IntegrationUnavailableError):
        await ctrl.send_command(DeviceCommand(device_id=device.id, parameter_id=toggle.id, value=None), device, toggle)


async def test_send_command_to_a_missing_endpoint_or_command_is_invalid(controller):
    ctrl, _ = controller
    device, toggle = await _tap_toggle(ctrl)
    command = DeviceCommand(device_id=device.id, parameter_id=toggle.id, value=None)

    missing_command = toggle.model_copy(deep=True)
    missing_command.integration_data.command_id = 0x7FFF
    with pytest.raises(InvalidCommandError, match="not found"):
        await ctrl.send_command(command, device, missing_command)

    missing_endpoint = toggle.model_copy(deep=True)
    missing_endpoint.integration_data.endpoint_id = 99
    with pytest.raises(InvalidCommandError, match="Endpoint 99"):
        await ctrl.send_command(command, device, missing_endpoint)


async def test_send_command_to_a_missing_attribute_is_invalid(controller):
    ctrl, _ = controller
    device, _ = await _tap_toggle(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        state = await repo.state(physical_id=device.physical_id, as_=MatterDeviceState)
    attribute = next(
        p
        for p in state.parameters
        if p.integration_data.type is MatterParameterTypeEnum.attribute and p.role.value == "control"
    ).model_copy(deep=True)
    attribute.integration_data.attribute_id = 0x7FFF
    with pytest.raises(InvalidCommandError, match="Attribute"):
        await ctrl.send_command(
            DeviceCommand(device_id=device.id, parameter_id=attribute.id, value=1), device, attribute
        )


async def test_hand_overs_in_place_leave_no_ended_tasks_behind(controller):
    ctrl, _ = controller
    running = len(ctrl._background_tasks)
    for dataset in ("0e08aaaa", "0e08bbbb", "0e08cccc"):
        before, ctrl.platform = ctrl.platform, replace(ctrl.platform, thread_dataset=dataset)
        assert await ctrl.platform_facts_did_change(before)
        await asyncio.sleep(0.02)
    assert len(ctrl._background_tasks) <= running + 1


async def test_identity_is_the_serial_number_and_survives_a_new_node_id(controller):
    ctrl, _ = controller
    node = load_on_off_light_node()
    before = ctrl._node_device_id(node)
    node.node_data.node_id += 1
    assert ctrl._node_device_id(node) == before


async def test_identity_falls_back_to_unique_id_without_a_serial_number(controller):
    ctrl, _ = controller
    with_serial = ctrl._node_device_id(load_on_off_light_node())
    by_unique_id = ctrl._node_device_id(load_on_off_light_node({"0/40/15": ""}))
    assert by_unique_id is not None and by_unique_id != with_serial
    assert ctrl._node_device_id(load_on_off_light_node({"0/40/15": "", "0/40/18": ""})) is None


async def test_the_same_serial_from_two_vendors_gets_two_ids(controller):
    ctrl, _ = controller
    assert ctrl._node_device_id(load_on_off_light_node()) != ctrl._node_device_id(
        load_on_off_light_node({"0/40/2": 4999})
    )


def _dac_node() -> MatterNode:
    return load_on_off_light_node({"0/40/15": "", "0/40/18": ""})


def _serve_dac(monkeypatch, ctrl, answers: list[Any]):
    calls: list[Any] = []

    async def send_device_command(node_id, endpoint_id, command, **kwargs):
        calls.append((node_id, endpoint_id, command))
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return {"certificate": base64.b64encode(answer).decode()}

    monkeypatch.setattr(ctrl._matter_client, "send_device_command", send_device_command)
    monkeypatch.setattr("majordom_matter.controller._DAC_RETRY_DELAY", 0)
    return calls


async def test_the_attestation_certificate_is_read_only_without_a_serial_number_and_unique_id(controller, monkeypatch):
    ctrl, _ = controller
    calls = _serve_dac(monkeypatch, ctrl, [b"dac"])
    with_serial = load_on_off_light_node()
    assert await ctrl._resolve_node_device_id(with_serial) == ctrl._node_device_id(with_serial)
    assert await ctrl._resolve_node_device_id(load_on_off_light_node({"0/40/15": ""})) is not None
    assert calls == []
    assert await ctrl._resolve_node_device_id(_dac_node()) == ctrl.device_uuid(hashlib.sha256(b"dac").digest())
    assert len(calls) == 1 and calls[0][2].certificateType == 1


async def test_the_same_attestation_certificate_gives_the_same_id(controller, monkeypatch):
    ctrl, _ = controller
    _serve_dac(monkeypatch, ctrl, [b"dac-a"])
    first = await ctrl._resolve_node_device_id(_dac_node())
    assert await ctrl._resolve_node_device_id(_dac_node()) == first
    _serve_dac(monkeypatch, ctrl, [b"dac-b"])
    other = _dac_node()
    other.node_data.node_id += 1
    assert await ctrl._resolve_node_device_id(other) != first


async def test_a_dac_only_node_on_the_fabric_is_offered_after_a_restart_and_paired_by_its_node_id(
    controller, monkeypatch
):
    ctrl, output = controller
    node = _dac_node()
    node.node_data.node_id = FAKE_NODE_ID + 1
    on_fabric = FakeMatterClient.get_nodes
    monkeypatch.setattr(FakeMatterClient, "get_nodes", lambda self: [*on_fabric(self), node])
    calls = _serve_dac(monkeypatch, ctrl, [b"dac"])
    ctrl.discoveries.clear()

    await ctrl._sync_with_server()  # what a controller restart runs

    offered = ctrl.discoveries[ctrl._fabric_discovery_id(node.node_id)]
    assert calls == []  # offering needs no certificate
    draft = await ctrl.pair_device(offered, draft_for(offered), None)
    assert draft.physical_id == ctrl.device_uuid(hashlib.sha256(b"dac").digest())
    assert draft.integration_data.node_id == node.node_id


async def test_a_first_attestation_read_failing_is_retried_once(controller, monkeypatch):
    ctrl, _ = controller
    calls = _serve_dac(monkeypatch, ctrl, [InvalidState("Channel is closed"), b"dac"])
    assert await ctrl._resolve_node_device_id(_dac_node()) is not None
    assert len(calls) == 2


async def test_a_node_with_no_identity_at_all_is_refused(controller, monkeypatch):
    ctrl, _ = controller
    calls = _serve_dac(monkeypatch, ctrl, [InvalidState("Channel is closed")])
    node = _dac_node()
    assert await ctrl._resolve_node_device_id(node) is None
    assert len(calls) == 2
    with pytest.raises(MatterUnexpectedError):
        await ctrl._fill_draft(None, None, node)  # type: ignore[arg-type]


async def test_a_discovery_and_its_device_tell_their_product(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    assert discovery.product == ProductIdentity(namespace="matter", vendor_id="65521", product_id="32768")

    device = await _pair(ctrl, discovery, ProvidedCredentials(type=CredentialsType.code, value="20202021"))

    assert device.product == ProductIdentity(
        namespace="matter", vendor_id="65521", product_id="32768", model="TEST_PRODUCT", manufacturer="TEST_VENDOR"
    )


# -------------------------------------------------------------------------
# Commissionable devices: one discovery each, offered while advertised and not yet paired
# -------------------------------------------------------------------------

COMMISSIONABLE = "0000fff6-0000-1000-8000-00805f9b34fb"
MANUAL_CODE = ProvidedCredentials(type=CredentialsType.code, value="3497-011-2332")


def _heard_over_ble(
    address: str, discriminator: int, vendor_id: int = 0xFFF1, product_id: int = 0x8000, name: str | None = None
) -> BLEDiscoveryInfo:
    payload = bytes(
        [0, *discriminator.to_bytes(2, "little"), *vendor_id.to_bytes(2, "little"), *product_id.to_bytes(2, "little")]
    )
    advertisement = AdvertisementData(name, {}, {COMMISSIONABLE: payload + b"\x00"}, [], None, -60, ())
    return BLEDiscoveryInfo(BLEDevice(address, name, None), advertisement)


def _listing(monkeypatch, nodes: list[CommissionableNodeData]) -> list[CommissionableNodeData]:
    """What matterjs-server lists as commissionable from now on."""

    async def listed(self: FakeMatterClient) -> list[CommissionableNodeData]:
        await self._answer()
        return list(nodes)

    monkeypatch.setattr(FakeMatterClient, "discover_commissionable_nodes", listed)
    return nodes


@pytest_asyncio.fixture
async def discovering(controller):
    """The controller, listing commissionable devices every 10 ms."""
    ctrl, output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    task = asyncio.create_task(ctrl._matter_discovery_loop(interval=0.01))
    yield ctrl, output
    task.cancel()


async def test_a_paired_discovery_is_reported_gone(controller):
    ctrl, output = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    await ctrl.pair_device(discovery, draft_for(discovery), MANUAL_CODE)
    assert output.lost_discoveries == [discovery.id]


async def test_an_unchanged_advertisement_is_reported_once(discovering):
    ctrl, output = discovering
    await asyncio.sleep(0.1)
    assert len(output.received_discoveries) == 1 and output.updated_discoveries == []


async def test_a_commissioned_device_matterjs_server_still_lists_is_not_offered_again(discovering, monkeypatch):
    ctrl, output = discovering
    (discovery,) = ctrl.discoveries.values()
    _listing(monkeypatch, await ctrl._require_matter_client().discover_commissionable_nodes())  # a record outliving it
    await _pair(ctrl, discovery, MANUAL_CODE)
    await asyncio.sleep(0.1)
    assert ctrl.discoveries == {}
    assert [d.id for d in output.received_discoveries] == [discovery.id]


async def test_a_listing_that_misses_a_device_now_and_then_keeps_its_discovery(discovering, monkeypatch):
    ctrl, output = discovering
    (discovery,) = ctrl.discoveries.values()
    _listing(monkeypatch, [])
    await asyncio.sleep(0.1)
    assert list(ctrl.discoveries) == [discovery.id] and output.lost_discoveries == []


async def test_a_device_no_longer_advertised_is_dropped(discovering, monkeypatch):
    ctrl, output = discovering
    monkeypatch.setattr(MatterController, "_ADVERTISEMENT_GONE_AFTER", 0.05)
    (discovery,) = ctrl.discoveries.values()
    _listing(monkeypatch, [])  # it left commissioning mode
    await _wait(lambda: not ctrl.discoveries)
    assert output.lost_discoveries == [discovery.id]


async def test_a_device_heard_over_bluetooth_and_the_network_is_one_discovery(discovering, monkeypatch):
    ctrl, output = discovering
    monkeypatch.setattr(MatterController, "_ADVERTISEMENT_GONE_AFTER", 0.05)
    await ctrl.ble_did_discover_device(cast(Any, None), _heard_over_ble("AA", 3840))
    (discovery,) = ctrl.discoveries.values()
    assert discovery.transport == "IP" and discovery.device_name == "TEST_PRODUCT"

    _listing(monkeypatch, [])  # off the network: still heard over Bluetooth, under the same id
    await _wait(lambda: ctrl.discoveries[discovery.id].transport == "BLE")
    assert ctrl.discoveries[discovery.id].device_name == "TEST_PRODUCT"

    await ctrl.ble_did_remove_device(cast(Any, None), _heard_over_ble("AA", 3840))
    await _wait(lambda: not ctrl.discoveries)
    assert output.lost_discoveries == [discovery.id]


async def test_a_device_heard_over_bluetooth_too_is_commissioned_over_either(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    await ctrl.ble_did_discover_device(cast(Any, None), _heard_over_ble("AA", 3840))
    (discovery,) = ctrl.discoveries.values()
    with_code, _ = _spy_commissioning(ctrl)
    await ctrl.pair_device(discovery, draft_for(discovery), MANUAL_CODE)
    assert with_code.call_args.kwargs["network_only"] is False


async def test_a_device_advertising_no_name_is_named_by_its_vendor_and_device_type(discovering, monkeypatch):
    ctrl, _ = discovering
    node = CommissionableNodeData(
        instance_name="5E1F",
        long_discriminator=5,
        vendor_id=0xFFF1,
        product_id=1,
        device_type=0x0101,
        addresses=["::5"],
    )
    _listing(monkeypatch, [node])
    await ctrl.ble_did_discover_device(cast(Any, None), _heard_over_ble("BB", 7, vendor_id=0x1234))
    await _wait(lambda: len(ctrl.discoveries) == 3)
    named = {d.device_name: d.device_manufacturer for d in ctrl.discoveries.values()}
    assert named == {"TEST_PRODUCT": "Test", "Test Dimmable Light": "Test", "Vendor 4660 Matter device": "Vendor 4660"}


async def test_twins_are_told_apart_by_their_discriminator(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    await ctrl.ble_did_discover_device(cast(Any, None), _heard_over_ble("AA", 5))
    await ctrl.ble_did_discover_device(cast(Any, None), _heard_over_ble("BB", 7))
    names = sorted(d.device_name for d in ctrl.discoveries.values() if d.transport == "BLE")
    assert names == ["Test Matter device (5)", "Test Matter device (7)"]


# -------------------------------------------------------------------------
# Transport: the network the node is on
# -------------------------------------------------------------------------


@pytest.mark.parametrize(("features", "transport"), [(1, "WIFI"), (2, "THREAD"), (4, "ETHERNET")])
def test_the_transport_is_the_network_interface_of_the_node(features: int, transport: str):
    assert MatterController._node_transport(load_on_off_light_node({"0/49/65532": features})) == transport


def test_without_network_commissioning_the_transport_is_the_network_diagnostics_one():
    data = load_on_off_light_node().node_data
    attributes = {path: value for path, value in data.attributes.items() if "/49/" not in path} | {"0/53/0": 15}
    assert MatterController._node_transport(MatterNode(replace(data, attributes=attributes))) == "THREAD"


async def test_a_paired_device_is_reached_over_the_network_of_its_node(controller):
    ctrl, _ = controller
    await _wait(lambda: bool(ctrl.discoveries))
    (discovery,) = ctrl.discoveries.values()
    cast(FakeMatterClient, ctrl._matter_client).fire_attribute_update("0/49/65532", 2)  # a Thread bulb
    draft = await ctrl.pair_device(discovery, draft_for(discovery), MANUAL_CODE)
    assert discovery.transport == "IP" and draft.transport == "THREAD"


async def test_a_fetch_corrects_the_transport_a_device_was_paired_with(controller):
    ctrl, _ = controller
    cast(FakeMatterClient, ctrl._matter_client).fire_attribute_update("0/49/65532", 2)
    device_id = await _commission(ctrl)
    async with ctrl.platform.device_repository(ctrl) as repo:
        device = await repo.get(physical_id=device_id, as_=MatterDevice)
        assert device is not None
        device.transport = "IP"  # paired by an older Matter
        await repo.save(device)

    await ctrl.fetch(device)  # the Hub keeps what it read, not the transport: Matter saves it

    async with ctrl.platform.device_repository(ctrl) as repo:
        stored = await repo.get(physical_id=device_id)
    assert stored is not None and stored.transport == "THREAD"
