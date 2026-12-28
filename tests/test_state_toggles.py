"""State attributes set through their cluster's commands (main-parameter toggles and controls), against the
in-process FakeMatterClient.

The canned on-off light's OnOff cluster is swapped for the cluster under test on the same
endpoint, so that cluster's main parameter wins. A tap is simulated the way the Hub does it:
`next_main_parameter_value(stored value, main_cycle)`, then `send_command` with that value.
"""

import asyncio
import json
from typing import Any

import pytest
from chip.clusters.ClusterObjects import ALL_CLUSTERS
from chip.clusters.Objects import (
    AudioOutput,
    ClosureControl,
    ColorControl,
    DoorLock,
    FanControl,
    LevelControl,
    MediaInput,
    MediaPlayback,
    MicrowaveOvenControl,
    MicrowaveOvenMode,
    ModeSelect,
    OnOff,
    OperationalState,
    PowerSource,
    RvcCleanMode,
    RvcOperationalState,
    RvcRunMode,
    TemperatureControl,
    ValveConfigurationAndControl,
    WindowCovering,
)
from chip.tlv import uint
from majordom_integration_sdk import Endpoint, InvalidCommandError, Peripherals
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import CredentialsType, ProvidedCredentials
from majordom_integration_sdk.schemas.parameter import (
    ParameterDataType,
    ParameterRole,
    ParameterVisibility,
    next_main_parameter_value,
)
from majordom_integration_sdk.testing import RecordingControllerOutput, build_test_platform
from matter_server.client.models.node import MatterNode
from matter_server.common.helpers.util import dataclass_from_dict
from matter_server.common.models import MatterNodeData

from majordom_matter import MatterController
from majordom_matter.matter_spec import MODE_CLUSTERS
from majordom_matter.model import MatterDevice, MatterDeviceState, MatterParameterTypeEnum
from majordom_matter.testing import _FIXTURE, FakeMatterClient, draft_for, load_on_off_light_node

ENDPOINT = 13

SERVER = Peripherals({"matter": Endpoint("matter", "matter-server", "ws://matter-server")})


def _node_with(
    cluster_id: int,
    attributes: dict[int, Any],
    accepted_commands: list[int],
    also: dict[int, tuple[dict[int, Any], list[int]]] | None = None,
) -> MatterNode:
    """The canned node with its OnOff cluster replaced by `cluster_id` carrying `attributes`, and the clusters in
    `also` (their attributes, accepted commands) beside it."""
    data = json.loads(_FIXTURE.read_text())
    paths = data["attributes"]
    for path in [p for p in paths if p.startswith(f"{ENDPOINT}/6/")]:
        del paths[path]
    clusters = {cluster_id: (attributes, accepted_commands), **(also or {})}
    for each_id, (each_attributes, each_accepted) in clusters.items():
        prefix = f"{ENDPOINT}/{each_id}"
        paths |= {f"{prefix}/{attribute_id}": value for attribute_id, value in each_attributes.items()}
        paths |= {
            f"{prefix}/65529": each_accepted,
            f"{prefix}/65531": [*each_attributes, 65529, 65531, 65532, 65533],
            f"{prefix}/65532": 0,
            f"{prefix}/65533": 1,
        }
    return MatterNode(dataclass_from_dict(MatterNodeData, data))


async def _pair(
    monkeypatch, node: MatterNode
) -> tuple[MatterController, FakeMatterClient, MatterDevice, MatterDeviceState]:
    fake = FakeMatterClient(node=node)
    monkeypatch.setattr("majordom_matter.controller.MatterClient", lambda url, session: fake)
    controller = MatterController(build_test_platform())
    controller.peripherals = SERVER
    controller.output = RecordingControllerOutput()
    await controller.start()
    async with asyncio.timeout(5):
        while not controller.discoveries:
            await asyncio.sleep(0.02)
    discovery = next(iter(controller.discoveries.values()))
    draft = await controller.pair_device(
        discovery, draft_for(discovery), ProvidedCredentials(type=CredentialsType.code, value="20202021")
    )
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(draft)
        device = await repo.get(physical_id=draft.physical_id, as_=MatterDevice)
    assert device is not None
    state = await controller.fetch(device)  # the Hub's last step: it reads the device and saves what it read
    assert state is not None
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(state)
    return controller, fake, device, state


def _main(state: MatterDeviceState):
    assert state.main_parameter is not None, "the device should have a main parameter"
    return state.parameters_dict[state.main_parameter]


async def _tap(controller: MatterController, fake: FakeMatterClient, device: MatterDevice, parameter) -> Any:
    """Send what the Hub sends for a main-parameter tap; return the command that reached the device."""
    value = next_main_parameter_value(parameter.value, parameter.main_cycle)
    sent = fake.sent_commands
    before = len(sent)
    await controller.send_command(
        DeviceCommand(device_id=device.id, parameter_id=parameter.id, value=value), device, parameter
    )
    assert len(sent) == before + 1, "a tap should send exactly one command"
    return sent[-1][2]


TOGGLES = [
    # cluster, state attribute, accepted commands, cycle, current state, command the tap sends
    (DoorLock, DoorLock.Attributes.LockState, [0, 1], {1, 2}, 1, DoorLock.Commands.UnlockDoor()),
    (DoorLock, DoorLock.Attributes.LockState, [0, 1], {1, 2}, 2, DoorLock.Commands.LockDoor()),
    (DoorLock, DoorLock.Attributes.LockState, [0, 1], {1, 2}, 0, DoorLock.Commands.LockDoor()),
    (DoorLock, DoorLock.Attributes.LockState, [0, 1], {1, 2}, 3, DoorLock.Commands.LockDoor()),
    (
        ValveConfigurationAndControl,
        ValveConfigurationAndControl.Attributes.CurrentState,
        [0, 1],
        {0, 1},
        0,
        ValveConfigurationAndControl.Commands.Open(),
    ),
    (
        ValveConfigurationAndControl,
        ValveConfigurationAndControl.Attributes.CurrentState,
        [0, 1],
        {0, 1},
        1,
        ValveConfigurationAndControl.Commands.Close(),
    ),
    (
        ValveConfigurationAndControl,
        ValveConfigurationAndControl.Attributes.CurrentState,
        [0, 1],
        {0, 1},
        2,
        ValveConfigurationAndControl.Commands.Close(),
    ),
    (
        WindowCovering,
        WindowCovering.Attributes.CurrentPositionLiftPercentage,
        [0, 1, 2],
        {0, 100},
        0,
        WindowCovering.Commands.DownOrClose(),
    ),
    (
        WindowCovering,
        WindowCovering.Attributes.CurrentPositionLiftPercentage,
        [0, 1, 2],
        {0, 100},
        100,
        WindowCovering.Commands.UpOrOpen(),
    ),
    (
        WindowCovering,
        WindowCovering.Attributes.CurrentPositionLiftPercentage,
        [0, 1, 2],
        {0, 100},
        40,
        WindowCovering.Commands.UpOrOpen(),
    ),
    (MediaPlayback, MediaPlayback.Attributes.CurrentState, [0, 1, 2], {0, 1}, 0, MediaPlayback.Commands.Pause()),
    (MediaPlayback, MediaPlayback.Attributes.CurrentState, [0, 1, 2], {0, 1}, 1, MediaPlayback.Commands.Play()),
    (MediaPlayback, MediaPlayback.Attributes.CurrentState, [0, 1, 2], {0, 1}, 2, MediaPlayback.Commands.Play()),
    (
        OperationalState,
        OperationalState.Attributes.OperationalState,
        [0, 1, 2, 3],
        {1, 2},
        1,
        OperationalState.Commands.Pause(),
    ),
    (
        OperationalState,
        OperationalState.Attributes.OperationalState,
        [0, 1, 2, 3],
        {1, 2},
        2,
        OperationalState.Commands.Resume(),
    ),
]


@pytest.mark.parametrize(("cluster", "attribute", "accepted", "cycle", "current", "expected"), TOGGLES)
async def test_state_attribute_main_parameter_toggles_through_its_command(
    monkeypatch, cluster, attribute, accepted: list[int], cycle: set[int], current: int, expected
):
    controller, fake, device, state = await _pair(
        monkeypatch, _node_with(cluster.id, {attribute.attribute_id: current}, accepted)
    )
    try:
        main = _main(state)
        assert main.integration_data.type is MatterParameterTypeEnum.attribute
        assert (main.integration_data.cluster_id, main.integration_data.attribute_id) == (
            cluster.id,
            attribute.attribute_id,
        )
        # The Hub only forwards commands for control parameters.
        assert main.role is ParameterRole.control and main.visibility is ParameterVisibility.user
        assert main.default_value == cycle and state.can_set_main_parameter(main.id)

        assert await _tap(controller, fake, device, main) == expected
    finally:
        await controller.stop()


async def test_door_lock_toggle_uses_timed_invoke(monkeypatch):
    node = _node_with(DoorLock.id, {DoorLock.Attributes.LockState.attribute_id: 1}, [0, 1])
    controller, fake, device, state = await _pair(monkeypatch, node)
    timeouts: list[int | None] = []

    async def send_device_command(node_id, endpoint_id, command, timed_request_timeout_ms=None, **kwargs):
        timeouts.append(timed_request_timeout_ms)

    monkeypatch.setattr(controller._matter_client, "send_device_command", send_device_command)
    try:
        main = _main(state)
        await controller.send_command(DeviceCommand(device_id=device.id, parameter_id=main.id, value=2), device, main)
        assert timeouts == [1000]
    finally:
        await controller.stop()


async def test_fan_mode_main_parameter_toggles_off_and_on(monkeypatch):
    node = _node_with(FanControl.id, {FanControl.Attributes.FanMode.attribute_id: 0}, [])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        main = _main(state)
        assert main.integration_data.attribute_id == FanControl.Attributes.FanMode.attribute_id
        assert main.default_value == {0, 4}
        value = next_main_parameter_value(main.value, main.main_cycle)
        await controller.send_command(
            DeviceCommand(device_id=device.id, parameter_id=main.id, value=value), device, main
        )
        assert fake.written_attributes[-1][1:] == (f"{ENDPOINT}/{FanControl.id}/0", 4)
    finally:
        await controller.stop()


async def test_idle_operational_state_is_never_started(monkeypatch):
    node = _node_with(OperationalState.id, {OperationalState.Attributes.OperationalState.attribute_id: 0}, [0, 1, 2, 3])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        main = _main(state)
        assert main.integration_data.type is MatterParameterTypeEnum.attribute
        with pytest.raises(InvalidCommandError, match="never starts"):
            await _tap(controller, fake, device, main)
        assert fake.sent_commands == []
    finally:
        await controller.stop()


async def test_a_state_the_toggle_cannot_set_is_rejected(monkeypatch):
    node = _node_with(DoorLock.id, {DoorLock.Attributes.LockState.attribute_id: 1}, [0, 1])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        main = _main(state)
        with pytest.raises(InvalidCommandError, match="cannot be set"):
            await controller.send_command(
                DeviceCommand(device_id=device.id, parameter_id=main.id, value=3), device, main
            )
        assert fake.sent_commands == []
    finally:
        await controller.stop()


@pytest.mark.parametrize(
    ("cluster", "attributes", "accepted", "expected_command_id"),
    [
        # A cover without position awareness keeps the one-way UpOrOpen.
        (WindowCovering, {0: 0}, [0, 1, 2], WindowCovering.Commands.UpOrOpen.command_id),
        # A player without Pause, a vacuum without Pause keep their one-way command.
        (MediaPlayback, {0: 0}, [0, 2], MediaPlayback.Commands.Play.command_id),
        (RvcOperationalState, {4: 1}, [3], RvcOperationalState.Commands.Resume.command_id),
        # An appliance that can't pause gets no main parameter: Start is never a one-tap.
        (OperationalState, {4: 0}, [1, 2], None),
    ],
)
async def test_unsupported_toggle_falls_back(
    monkeypatch, cluster, attributes: dict[int, Any], accepted: list[int], expected_command_id: int | None
):
    controller, _fake, _device, state = await _pair(monkeypatch, _node_with(cluster.id, attributes, accepted))
    try:
        if expected_command_id is None:
            assert state.main_parameter is None
            return
        main = _main(state)
        assert main.integration_data.type is MatterParameterTypeEnum.command
        assert (main.integration_data.cluster_id, main.integration_data.command_id) == (
            cluster.id,
            expected_command_id,
        )
    finally:
        await controller.stop()


CLOSURE_POSITION = ClosureControl.Enums.TargetPositionEnum


@pytest.mark.parametrize(
    ("main_state", "overall", "expected"),
    [
        (
            0,
            {"0": 0, "1": False},
            ClosureControl.Commands.MoveTo(position=CLOSURE_POSITION(CLOSURE_POSITION.kMoveToFullyOpen)),
        ),
        (
            0,
            {"0": 1, "1": False},
            ClosureControl.Commands.MoveTo(position=CLOSURE_POSITION(CLOSURE_POSITION.kMoveToFullyClosed)),
        ),
        (
            0,
            {"0": 2, "1": False},
            ClosureControl.Commands.MoveTo(position=CLOSURE_POSITION(CLOSURE_POSITION.kMoveToFullyClosed)),
        ),
        (0, None, ClosureControl.Commands.MoveTo(position=CLOSURE_POSITION(CLOSURE_POSITION.kMoveToFullyClosed))),
        (1, {"0": 2, "1": False}, ClosureControl.Commands.Stop()),
        (2, {"0": 0, "1": False}, ClosureControl.Commands.Stop()),
    ],
)
async def test_closure_main_parameter_toggles_by_current_state(
    monkeypatch, main_state: int, overall: dict | None, expected
):
    attributes = {
        ClosureControl.Attributes.MainState.attribute_id: main_state,
        ClosureControl.Attributes.OverallCurrentState.attribute_id: overall,
    }
    controller, fake, device, state = await _pair(monkeypatch, _node_with(ClosureControl.id, attributes, [0, 1]))
    try:
        main = _main(state)
        assert main.integration_data.attribute_id == ClosureControl.Attributes.MainState.attribute_id
        assert main.role is ParameterRole.control and main.visibility is ParameterVisibility.user
        # Structs can't cycle: a one-value button, and the controller picks the command by state.
        assert main.main_cycle == [ClosureControl.Enums.MainStateEnum.kMoving]
        assert await _tap(controller, fake, device, main) == expected
    finally:
        await controller.stop()


def _attribute(state: MatterDeviceState, cluster_id: int, attribute_id: int):
    return next(
        p
        for p in state.parameters
        if p.integration_data.type is MatterParameterTypeEnum.attribute
        and (p.integration_data.cluster_id, p.integration_data.attribute_id) == (cluster_id, attribute_id)
    )


def _commands(state: MatterDeviceState, cluster_id: int, *command_ids: int):
    return [
        p
        for p in state.parameters
        if p.integration_data.type is MatterParameterTypeEnum.command
        and p.integration_data.cluster_id == cluster_id
        and p.integration_data.command_id in command_ids
    ]


async def _write(controller: MatterController, device: MatterDevice, parameter, value: Any):
    await controller.send_command(
        DeviceCommand(device_id=device.id, parameter_id=parameter.id, value=value), device, parameter
    )


async def test_on_off_is_the_main_parameter_and_switches_through_on_and_off(monkeypatch):
    controller, fake, device, state = await _pair(monkeypatch, load_on_off_light_node())
    try:
        main = _main(state)
        assert main.id == _attribute(state, OnOff.id, OnOff.Attributes.OnOff.attribute_id).id
        assert (main.data_type, main.role, main.visibility) == (
            ParameterDataType.bool,
            ParameterRole.control,
            ParameterVisibility.user,
        )
        assert main.value is False and state.can_set_main_parameter(main.id)
        assert await _tap(controller, fake, device, main) == OnOff.Commands.On()
        main.value = True
        assert await _tap(controller, fake, device, main) == OnOff.Commands.Off()
        # The control replaces the cluster's commands on the user surface; automations can still send them.
        commands = _commands(state, OnOff.id, 0x00, 0x01, 0x02)
        assert len(commands) == 3 and {p.visibility for p in commands} == {ParameterVisibility.system}
    finally:
        await controller.stop()


async def test_an_off_only_device_can_be_switched_off_but_has_no_tap(monkeypatch):
    controller, fake, device, state = await _pair(monkeypatch, load_on_off_light_node({"13/6/65529": [0]}))
    try:
        on_off = _attribute(state, OnOff.id, OnOff.Attributes.OnOff.attribute_id)
        assert (on_off.role, on_off.visibility) == (ParameterRole.control, ParameterVisibility.user)
        assert state.main_parameter != on_off.id
        await _write(controller, device, on_off, False)
        assert fake.sent_commands[-1][2] == OnOff.Commands.Off()
    finally:
        await controller.stop()


async def _refetch_with_main(controller: MatterController, device: MatterDevice, main_parameter) -> MatterDevice:
    """What the repository holds after a fetch of a device paired with `main_parameter` as its main one."""
    device.main_parameter = main_parameter.id
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(device)
    await controller.fetch(device)
    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get(physical_id=device.physical_id, as_=MatterDevice)
    assert stored is not None
    return stored


async def test_a_fetch_replaces_a_main_parameter_that_got_hidden(monkeypatch):
    controller, _fake, device, state = await _pair(monkeypatch, load_on_off_light_node())
    try:
        [toggle] = _commands(state, OnOff.id, 0x02)  # the main parameter of lamps paired before OnOff became it
        assert (await _refetch_with_main(controller, device, toggle)).main_parameter == _main(state).id
    finally:
        await controller.stop()


async def test_a_fetch_keeps_a_main_parameter_that_still_works(monkeypatch):
    controller, _fake, device, state = await _pair(monkeypatch, _node_with(WindowCovering.id, {0x8: 0}, [0, 1, 2]))
    try:
        [stop] = _commands(state, WindowCovering.id, 0x02)
        assert stop.id != _main(state).id
        assert (await _refetch_with_main(controller, device, stop)).main_parameter == stop.id
    finally:
        await controller.stop()


async def test_level_is_a_control_written_through_move_to_level_with_on_off(monkeypatch):
    controller, fake, device, state = await _pair(monkeypatch, load_on_off_light_node())
    try:
        level = _attribute(state, LevelControl.id, LevelControl.Attributes.CurrentLevel.attribute_id)
        assert (level.role, level.visibility, level.min_value, level.max_value) == (
            ParameterRole.control,
            ParameterVisibility.user,
            1,
            254,
        )
        await _write(controller, device, level, 128)
        # WithOnOff: setting the brightness of a lamp that is off turns it on (MoveToLevel is ignored while off).
        assert fake.sent_commands[-1][2] == LevelControl.Commands.MoveToLevelWithOnOff(
            level=uint(128), transitionTime=uint(0), optionsMask=uint(0), optionsOverride=uint(0)
        )
        assert fake.written_attributes == []
        commands = _commands(state, LevelControl.id, 0x00, 0x04)
        assert len(commands) == 2 and {p.visibility for p in commands} == {ParameterVisibility.system}
    finally:
        await controller.stop()


async def test_a_control_the_device_has_no_command_for_stays_a_reading(monkeypatch):
    controller, _fake, _device, state = await _pair(monkeypatch, load_on_off_light_node({"13/8/65529": [0, 1, 2, 3]}))
    try:
        level = _attribute(state, LevelControl.id, LevelControl.Attributes.CurrentLevel.attribute_id)
        assert (level.role, level.visibility) == (ParameterRole.sensor, ParameterVisibility.user)
    finally:
        await controller.stop()


_INSTANT = {"transitionTime": uint(0), "optionsMask": uint(0), "optionsOverride": uint(0)}
_DIRECTION = ColorControl.Enums.DirectionEnum
_COLOR = {0x00: 10, 0x01: 20, 0x07: 250}  # CurrentHue, CurrentSaturation, ColorTemperatureMireds


@pytest.mark.parametrize(
    ("attribute", "value", "expected"),
    [
        (
            ColorControl.Attributes.CurrentHue,
            127,
            ColorControl.Commands.MoveToHue(hue=uint(127), direction=_DIRECTION(_DIRECTION.kShortest), **_INSTANT),
        ),
        (
            ColorControl.Attributes.CurrentSaturation,
            200,
            ColorControl.Commands.MoveToSaturation(saturation=uint(200), **_INSTANT),
        ),
        (
            ColorControl.Attributes.ColorTemperatureMireds,
            370,
            ColorControl.Commands.MoveToColorTemperature(colorTemperatureMireds=uint(370), **_INSTANT),
        ),
    ],
)
async def test_color_controls_write_through_their_move_command(monkeypatch, attribute, value: int, expected):
    controller, fake, device, state = await _pair(monkeypatch, _node_with(ColorControl.id, _COLOR, [0x00, 0x03, 0x0A]))
    try:
        parameter = _attribute(state, ColorControl.id, attribute.attribute_id)
        assert (parameter.role, parameter.visibility) == (ParameterRole.control, ParameterVisibility.user)
        await _write(controller, device, parameter, value)
        assert fake.sent_commands[-1][2] == expected
    finally:
        await controller.stop()


async def test_color_controls_follow_the_commands_the_device_accepts(monkeypatch):
    controller, _fake, _device, state = await _pair(monkeypatch, _node_with(ColorControl.id, _COLOR, [0x0A]))
    try:
        roles = {attribute_id: _attribute(state, ColorControl.id, attribute_id).role for attribute_id in _COLOR}
        assert roles == {0x00: ParameterRole.sensor, 0x01: ParameterRole.sensor, 0x07: ParameterRole.control}
    finally:
        await controller.stop()


async def test_cover_lift_goes_to_any_percentage_and_keeps_its_commands(monkeypatch):
    node = _node_with(
        WindowCovering.id, {WindowCovering.Attributes.CurrentPositionLiftPercentage.attribute_id: 0}, [0, 1, 2, 5]
    )
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        lift = _main(state)
        await _write(controller, device, lift, 40)
        assert fake.sent_commands[-1][2] == WindowCovering.Commands.GoToLiftPercentage(
            liftPercent100thsValue=uint(4000)
        )
        await _write(controller, device, lift, 100)
        assert fake.sent_commands[-1][2] == WindowCovering.Commands.DownOrClose()
        commands = _commands(state, WindowCovering.id, 0, 1, 2)
        assert len(commands) == 3 and {p.visibility for p in commands} == {ParameterVisibility.user}
        [go_to_lift] = _commands(state, WindowCovering.id, 5)
        assert go_to_lift.visibility is ParameterVisibility.system
    finally:
        await controller.stop()


async def test_color_commands_the_controls_replace_are_hidden(monkeypatch):
    accepted = [0x00, 0x03, 0x06, 0x07, 0x0A]
    controller, _fake, _device, state = await _pair(monkeypatch, _node_with(ColorControl.id, _COLOR, accepted))
    try:
        commands = _commands(state, ColorControl.id, *accepted)
        assert len(commands) == 5 and {p.visibility for p in commands} == {ParameterVisibility.system}
    finally:
        await controller.stop()


@pytest.mark.parametrize(
    ("attribute", "maximum"),
    [
        (ColorControl.Attributes.CurrentHue, 254),
        (ColorControl.Attributes.CurrentSaturation, 254),
        (WindowCovering.Attributes.CurrentPositionLiftPercentage, 100),
        (WindowCovering.Attributes.CurrentPositionTiltPercentage, 100),
        (FanControl.Attributes.PercentSetting, 100),
        (FanControl.Attributes.PercentCurrent, 100),
    ],
)
async def test_ranges_end_at_the_spec_limit_rather_than_the_wire_type(monkeypatch, attribute, maximum: int):
    node = _node_with(attribute.cluster_id, {attribute.attribute_id: 10}, [])
    controller, _fake, _device, state = await _pair(monkeypatch, node)
    try:
        parameter = _attribute(state, attribute.cluster_id, attribute.attribute_id)
        assert (parameter.min_value, parameter.max_value) == (0, maximum)
    finally:
        await controller.stop()


def _mode(label: str, mode: int, *tags: int) -> dict[str, Any]:
    """A ModeOptionStruct as matterjs-server sends it: keyed by field id."""
    return {"0": label, "1": mode, "2": [{"1": tag} for tag in tags]}


_IDLE, _CLEANING, _MAPPING = 0x4000, 0x4001, 0x4002
_RUN_MODES = [_mode("Mapping", 0, _MAPPING), _mode("Idle", 1, _IDLE), _mode("Cleaning", 2, _CLEANING)]
_RUN_MODE = RvcRunMode.Attributes.CurrentMode.attribute_id
_SUPPORTED = RvcRunMode.Attributes.SupportedModes.attribute_id
_PAUSE_RESUME = ({RvcOperationalState.Attributes.OperationalState.attribute_id: 66}, [0x00, 0x03, 0x80])


async def test_vacuum_run_mode_is_the_main_parameter_and_starts_a_clean_from_idle(monkeypatch):
    node = _node_with(
        RvcRunMode.id, {_SUPPORTED: _RUN_MODES, _RUN_MODE: 1}, [0x00], also={RvcOperationalState.id: _PAUSE_RESUME}
    )
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        main = _main(state)
        assert main.id == _attribute(state, RvcRunMode.id, _RUN_MODE).id
        assert (main.data_type, main.role, main.visibility) == (
            ParameterDataType.enum,
            ParameterRole.control,
            ParameterVisibility.user,
        )
        assert main.valid_values == {0: "Mapping", 1: "Idle", 2: "Cleaning"}
        # Idle↔Cleaning, the first mode tagged with each: from idle (docked) a tap starts a clean, and stops it
        assert main.default_value == {1, 2} and state.can_set_main_parameter(main.id)
        assert await _tap(controller, fake, device, main) == RvcRunMode.Commands.ChangeToMode(newMode=uint(2))
        main.value = 2
        assert await _tap(controller, fake, device, main) == RvcRunMode.Commands.ChangeToMode(newMode=uint(1))
        await _write(controller, device, main, 0)
        assert fake.sent_commands[-1][2] == RvcRunMode.Commands.ChangeToMode(newMode=uint(0))
        [change_to_mode] = _commands(state, RvcRunMode.id, 0x00)
        assert change_to_mode.visibility is ParameterVisibility.system  # set through CurrentMode
        [go_home] = _commands(state, RvcOperationalState.id, 0x80)
        assert go_home.visibility is ParameterVisibility.user
    finally:
        await controller.stop()


async def test_vacuum_without_tagged_run_modes_resumes(monkeypatch):
    modes = [_mode("Idle", 0), _mode("Cleaning", 1)]  # untagged: which one cleans is unknown
    node = _node_with(
        RvcRunMode.id, {_SUPPORTED: modes, _RUN_MODE: 0}, [0x00], also={RvcOperationalState.id: _PAUSE_RESUME}
    )
    controller, _fake, _device, state = await _pair(monkeypatch, node)
    try:
        main = _main(state)
        assert main.id == _commands(state, RvcOperationalState.id, 0x03)[0].id
        assert _attribute(state, RvcRunMode.id, _RUN_MODE).valid_values == {0: "Idle", 1: "Cleaning"}
    finally:
        await controller.stop()


async def test_a_vacuums_inner_state_is_not_on_its_screen(monkeypatch):
    battery = ({0x0C: 200, 0x0E: 0}, [])
    node = _node_with(
        RvcRunMode.id,
        {_SUPPORTED: _RUN_MODES, _RUN_MODE: 1},
        [0x00],
        also={RvcOperationalState.id: _PAUSE_RESUME, PowerSource.id: battery},
    )
    controller, _fake, _device, state = await _pair(monkeypatch, node)
    try:
        operational_state = _attribute(state, RvcOperationalState.id, 0x04)
        assert (operational_state.role, operational_state.visibility) == (
            ParameterRole.sensor,
            ParameterVisibility.setting,
        )
        level = _attribute(state, PowerSource.id, 0x0C)  # sent in half percent
        assert (level.name, level.value, level.min_value, level.max_value) == ("BatteryLevel", 100, 0, 100)
        assert _attribute(state, PowerSource.id, 0x0E).visibility is ParameterVisibility.setting
        assert _attribute(state, RvcRunMode.id, _RUN_MODE).name == "RunMode"
    finally:
        await controller.stop()


async def test_vacuum_clean_mode_is_a_control_with_the_devices_modes(monkeypatch):
    clean_modes = [_mode("Vacuum", 3, 0x4001), _mode("Mop", 7, 0x4002), _mode("Deep", 9, 0x4000, 0x0007)]
    attributes = {RvcCleanMode.Attributes.SupportedModes.attribute_id: clean_modes, 0x01: 3}
    controller, fake, device, state = await _pair(monkeypatch, _node_with(RvcCleanMode.id, attributes, [0x00]))
    try:
        clean_mode = _attribute(state, RvcCleanMode.id, RvcCleanMode.Attributes.CurrentMode.attribute_id)
        assert (clean_mode.data_type, clean_mode.role, clean_mode.visibility, clean_mode.valid_values) == (
            ParameterDataType.enum,
            ParameterRole.control,
            ParameterVisibility.user,
            {3: "Vacuum", 7: "Mop", 9: "Deep"},
        )
        await _write(controller, device, clean_mode, 7)
        assert fake.sent_commands[-1][2] == RvcCleanMode.Commands.ChangeToMode(newMode=uint(7))
    finally:
        await controller.stop()


_LABELS = {1: "Normal", 4: "Quick"}
_MODES = [_mode("Normal", 1), _mode("Quick", 4)]


@pytest.mark.parametrize(
    ("cluster", "options", "attributes", "valid_values", "value", "expected"),
    [
        *(
            (
                cluster := ALL_CLUSTERS[cluster_id],
                (0x0, _MODES),
                {0x1: 1},
                _LABELS,
                4,
                cluster.Commands.ChangeToMode(uint(4)),
            )
            for cluster_id in MODE_CLUSTERS
        ),
        (ModeSelect, (0x2, _MODES), {0x3: 1}, _LABELS, 4, ModeSelect.Commands.ChangeToMode(newMode=uint(4))),
        (
            TemperatureControl,
            (0x5, ["Cold", "Warm"]),
            {0x4: 0},
            {0: "Cold", 1: "Warm"},
            1,
            TemperatureControl.Commands.SetTemperature(targetTemperatureLevel=uint(1)),
        ),
        (
            MediaInput,
            (0x0, [{"0": 2, "1": 4, "2": "HDMI 1", "3": ""}, {"0": 5, "1": 4, "2": "HDMI 2", "3": ""}]),
            {0x1: 2},
            {2: "HDMI 1", 5: "HDMI 2"},
            5,
            MediaInput.Commands.SelectInput(index=uint(5)),
        ),
        (
            AudioOutput,
            (0x0, [{"0": 1, "1": 0, "2": "TV"}, {"0": 3, "1": 1, "2": "Soundbar"}]),
            {0x1: 1},
            {1: "TV", 3: "Soundbar"},
            3,
            AudioOutput.Commands.SelectOutput(index=uint(3)),
        ),
    ],
)
async def test_a_choice_is_a_control_with_the_devices_options(
    monkeypatch, cluster, options, attributes, valid_values, value, expected
):
    node = _node_with(cluster.id, {options[0]: options[1], **attributes}, [0x00])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        choice = _attribute(state, cluster.id, next(iter(attributes)))
        assert (choice.data_type, choice.role, choice.visibility, choice.valid_values) == (
            ParameterDataType.enum,
            ParameterRole.control,
            ParameterVisibility.user,
            valid_values,
        )
        await _write(controller, device, choice, value)
        assert fake.sent_commands[-1][2] == expected
        [command] = _commands(state, cluster.id, 0x00)
        assert command.visibility is ParameterVisibility.system
    finally:
        await controller.stop()


async def test_mode_select_tap_goes_to_the_next_mode(monkeypatch):
    node = _node_with(ModeSelect.id, {0x2: _MODES, 0x3: 1}, [0x00])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        assert await _tap(controller, fake, device, _main(state)) == ModeSelect.Commands.ChangeToMode(newMode=uint(4))
    finally:
        await controller.stop()


async def test_temperature_setpoint_is_written_through_set_temperature(monkeypatch):
    node = _node_with(TemperatureControl.id, {0x0: 400, 0x1: 100, 0x2: 800, 0x3: 50}, [0x00])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        setpoint = _attribute(state, TemperatureControl.id, 0x0)
        assert setpoint.value == 4 and setpoint.role is ParameterRole.control
        await _write(controller, device, setpoint, 5.5)
        assert fake.sent_commands[-1][2] == TemperatureControl.Commands.SetTemperature(targetTemperature=550)
        assert fake.written_attributes == []
        assert state.main_parameter != setpoint.id
    finally:
        await controller.stop()


async def test_microwave_settings_keep_each_other(monkeypatch):
    # SetCookingParameters resets every field it doesn't carry
    set_parameters = MicrowaveOvenControl.Commands.SetCookingParameters
    mode = {MicrowaveOvenMode.id: ({0x0: _MODES, 0x1: 4}, [])}
    by_power = _node_with(MicrowaveOvenControl.id, {0x0: 60, 0x1: 1800, 0x2: 80, 0x3: 20, 0x4: 90, 0x5: 5}, [0], mode)
    controller, fake, device, state = await _pair(monkeypatch, by_power)
    try:
        cook_time, power = (_attribute(state, MicrowaveOvenControl.id, attribute_id) for attribute_id in (0x0, 0x2))
        assert (cook_time.min_value, cook_time.max_value) == (1, 1800)
        assert (power.min_value, power.max_value, power.min_step) == (20, 90, 5)
        await _write(controller, device, cook_time, 90)
        assert fake.sent_commands[-1][2] == set_parameters(cookMode=uint(4), cookTime=uint(90), powerSetting=uint(80))
        await _write(controller, device, power, 50)
        assert fake.sent_commands[-1][2] == set_parameters(cookMode=uint(4), cookTime=uint(60), powerSetting=uint(50))
    finally:
        await controller.stop()

    by_watts = _node_with(MicrowaveOvenControl.id, {0x0: 60, 0x1: 1800, 0x6: [300, 800], 0x7: 1}, [0], mode)
    controller, fake, device, state = await _pair(monkeypatch, by_watts)
    try:
        watts = _attribute(state, MicrowaveOvenControl.id, 0x7)
        assert watts.valid_values == {0: "300", 1: "800"}
        await _write(controller, device, watts, 0)
        assert fake.sent_commands[-1][2] == set_parameters(
            cookMode=uint(4), cookTime=uint(60), wattSettingIndex=uint(0)
        )
    finally:
        await controller.stop()


async def test_cover_tilt_goes_to_any_percentage(monkeypatch):
    node = _node_with(WindowCovering.id, {0x9: 0}, [0, 1, 2, 8])
    controller, fake, device, state = await _pair(monkeypatch, node)
    try:
        await _write(controller, device, _attribute(state, WindowCovering.id, 0x9), 40)
        assert fake.sent_commands[-1][2] == WindowCovering.Commands.GoToTiltPercentage(
            tiltPercent100thsValue=uint(4000)
        )
    finally:
        await controller.stop()


async def test_a_read_only_attribute_without_a_command_is_a_reading(monkeypatch):
    node = _node_with(WindowCovering.id, {WindowCovering.Attributes.OperationalStatus.attribute_id: 0}, [0, 1, 2])
    controller, _fake, _device, state = await _pair(monkeypatch, node)
    try:
        assert _attribute(state, WindowCovering.id, 0xA).role is ParameterRole.sensor
    finally:
        await controller.stop()
