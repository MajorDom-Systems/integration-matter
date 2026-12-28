"""Unit tests for the Matter controller.

Drive `MatterController` directly against a live python-matter-server and real MVD `chef`
virtual devices — no Hub. The MVD binaries are Linux x86-64, so this runs in the test
container (see docker/); on Apple Silicon via Rosetta. The Hub keeps the e2e and
real-hardware coverage.
"""

import asyncio
import contextlib
import os
import signal
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import ClientSession
from majordom_integration_sdk import Endpoint, Peripherals, Platform
from majordom_integration_sdk.repository import DeviceRepositoryMemory
from majordom_integration_sdk.testing import RecordingControllerOutput

from majordom_matter import MatterController
from majordom_matter.client import MatterClient

# The matter-server the tests run against.
matter_server_url = os.environ.get("MATTER_SERVER_URL", "ws://localhost:5580")  # the base URL: /ws, /ble

BIN_DIR = Path(__file__).parent / "mvd"


@pytest.fixture(autouse=True)
def no_picture_lookup(monkeypatch):
    """No test asks the real sites for pictures."""
    monkeypatch.setattr("majordom_matter.pictures.find_picture", AsyncMock(return_value=None))


_MVD_LIVENESS_CHECK_S = 0.3


async def _start_mvd(device_type: str = "on-off-light") -> subprocess.Popen:
    stderr_file = tempfile.TemporaryFile()  # noqa: SIM115 (handed to Popen; outlives this fn)
    proc = subprocess.Popen(
        [
            str(BIN_DIR / device_type),
            "--discriminator",
            "3840",
            "--passcode",
            "20202021",
            "--capabilities",
            "4",
            "--interface-id",
            "eth0",
            # chef's default /tmp/chip_kvs is shared by every MVD: a fabric one device keeps (a local-only
            # removal) would boot all later devices already commissioned, never advertised for discovery
            "--KVS",
            str(Path(tempfile.mkdtemp()) / "chip_kvs"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=stderr_file,
        preexec_fn=os.setsid,
    )
    await asyncio.sleep(_MVD_LIVENESS_CHECK_S)
    if proc.poll() is not None:
        stderr_file.seek(0)
        pytest.fail(
            f"MVD '{device_type}' exited immediately (code {proc.returncode}): "
            f"{stderr_file.read().decode(errors='replace')}"
        )
    return proc


def _kill_mvd(proc: subprocess.Popen):
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass


async def _stop_mvd(proc: subprocess.Popen):
    await asyncio.get_running_loop().run_in_executor(None, _kill_mvd, proc)


async def _unpair_all():
    """Remove every node from matter-server so each test starts from a clean fabric."""
    session = ClientSession()
    client = MatterClient(f"{matter_server_url}/ws", session)
    try:
        await client.connect()
        event = asyncio.Event()
        task = asyncio.create_task(client.start_listening(init_ready=event))
        await event.wait()
        for node in list(client.get_nodes()):
            with contextlib.suppress(Exception):
                await client.remove_node(node.node_id)
        task.cancel()
    finally:
        await client.disconnect()
        await session.close()


@pytest_asyncio.fixture
async def mvd(request):
    """A running virtual device on the Matter network.

    Defaults to on-off-light; indirectly parametrize (`@pytest.mark.parametrize("mvd", [...],
    indirect=True)`) to sweep other device types — see test_all_devices.py.
    """
    device_type = getattr(request, "param", "on-off-light")
    await _unpair_all()
    proc = await _start_mvd(device_type)
    yield proc
    await _unpair_all()
    await _stop_mvd(proc)


@pytest_asyncio.fixture
async def matter(mvd):
    """Started MatterController (connected to matter-server) + recording output + repository."""
    repository = DeviceRepositoryMemory(integration=MatterController.slug())
    platform = Platform(
        documents_root=Path(tempfile.mkdtemp()),
        make_device_repository=lambda key: repository.session(),
    )
    controller = MatterController(platform)
    output = controller.output = RecordingControllerOutput()
    controller.peripherals = Peripherals({"matter": Endpoint("matter", "matter-server", matter_server_url)})
    await controller.start()
    yield controller, output, repository, mvd
    await controller.stop()
