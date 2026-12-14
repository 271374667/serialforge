"""Opt-in U920A disconnect regression checks on a real Windows port."""

from __future__ import annotations

import os
import time
from typing import Any, Final

import pytest

from serialforge import ConnectionState, DeviceInfo, Message, SerialForge, Spec
from serialforge.advanced import FramingConfig, FramingMode
from serialforge.errors import CommandTimeoutError
from serialforge.qt_core import QCoreApplication

GET_CLK_PATTERN: Final[str] = r"CLK\s*=\s*.+\s*"
NO_REPLY = Spec(
    ">SERIALFORGE_NO_REPLY",
    r"^SERIALFORGE_NEVER_REPLIES$",
    timeout_s=0.2,
)


def _setting(name: str) -> str:
    """Read one required U920A hardware setting."""
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.skip(f"set {name} to run the U920A hardware check")
    return value


def _forge(baudrate: int) -> tuple[SerialForge, Spec[str]]:
    """Declare the U920A model and its GET_CLK command."""
    forge = SerialForge(application="core")
    get_clk = Spec(">GET_CLK", GET_CLK_PATTERN)
    model = forge.add_device(
        "U920A",
        baudrates=[baudrate],
        probe=get_clk,
        vid_pid=[(0x0403, 0x6001)],
        framing=FramingConfig(
            mode=FramingMode.SILENCE_GAP,
            silence_gap_s=0.2,
        ),
    )
    model.add(NO_REPLY)
    return forge, model.add(get_clk)


def _target(port: str, baudrate: int) -> DeviceInfo:
    """Address the U920A directly for repeated lifecycle checks."""
    return DeviceInfo(port=port, baudrate=baudrate, model_name="U920A")


@pytest.mark.hardware
def test_u920a_scan_connect_get_clk_disconnect() -> None:
    """Reproduce the reported scan/connect/send/disconnect sequence."""
    port = _setting("SERIALFORGE_U920A_PORT")
    baudrate = int(_setting("SERIALFORGE_U920A_BAUDRATE"))
    forge, get_clk = _forge(baudrate)
    found = forge.scan_sync(port=port)
    assert found and found[0].port == port
    try:
        forge.connect_sync(found)
        result = forge.send_sync(get_clk)
        assert result.ok
        assert result.spec is get_clk
    finally:
        forge.disconnect()
    assert forge.state is ConnectionState.DISCONNECTED


@pytest.mark.hardware
def test_u920a_three_connect_disconnect_cycles() -> None:
    """Reopen the same real handle after each disconnect."""
    port = _setting("SERIALFORGE_U920A_PORT")
    baudrate = int(_setting("SERIALFORGE_U920A_BAUDRATE"))
    forge, get_clk = _forge(baudrate)
    for _ in range(3):
        forge.connect_sync(_target(port, baudrate))
        assert forge.send_sync(get_clk).ok
        forge.disconnect()
        forge.disconnect()
        assert forge.state is ConnectionState.DISCONNECTED


@pytest.mark.hardware
def test_u920a_disconnect_after_command_timeout() -> None:
    """Leave the port usable when a command times out before disconnect."""
    port = _setting("SERIALFORGE_U920A_PORT")
    baudrate = int(_setting("SERIALFORGE_U920A_BAUDRATE"))
    forge, _ = _forge(baudrate)
    try:
        forge.connect_sync(_target(port, baudrate))
        with pytest.raises(CommandTimeoutError):
            forge.send_sync(NO_REPLY)
        forge.disconnect()
        assert forge.state is ConnectionState.DISCONNECTED
        forge.connect_sync(_target(port, baudrate))
    finally:
        forge.disconnect()


@pytest.mark.hardware
def test_u920a_async_send_then_disconnect() -> None:
    """Disconnect after a main-thread async callback on a real handle."""
    port = _setting("SERIALFORGE_U920A_PORT")
    baudrate = int(_setting("SERIALFORGE_U920A_BAUDRATE"))
    application = QCoreApplication.instance() or QCoreApplication([])
    forge, get_clk = _forge(baudrate)
    callbacks: list[Message[Any]] = []
    try:
        forge.connect_sync(_target(port, baudrate))
        call = forge.send_async(get_clk).add_done_callback(callbacks.append)
        deadline = time.monotonic() + 3
        while not call.done and time.monotonic() < deadline:
            application.processEvents()
            time.sleep(0.005)
        assert call.done
        assert call.result().ok
    finally:
        forge.disconnect()
    assert forge.state is ConnectionState.DISCONNECTED
