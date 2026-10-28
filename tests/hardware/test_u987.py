"""Opt-in read-only SerialForge integration check for a U987 unit."""

from __future__ import annotations

import os
import time
from typing import Any

import pytest

from serialforge import (
    ConnectionState,
    DeviceInfo,
    DeviceProfile,
    Message,
    ResponseMode,
    SerialForge,
    Spec,
)
from serialforge.advanced import (
    CompletionReason,
    FramingConfig,
    MultiCompletion,
    SerialConfig,
)
from serialforge.enums import FramingMode
from serialforge.errors import CommandTimeoutError
from serialforge.qt_core import QCoreApplication, QThread


def _setting(name: str) -> str:
    """Read a required U987 hardware-test setting."""
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.skip(f"set {name} to run the U987 hardware check")
    return value


@pytest.mark.hardware
def test_u987_readonly_integration() -> None:
    """Scan and issue the U987's two read-only identification commands."""
    port = _setting("SERIALFORGE_HARDWARE_PORT")
    baudrate = int(_setting("SERIALFORGE_HARDWARE_BAUDRATE"))
    app = QCoreApplication.instance() or QCoreApplication([])
    system_info = Spec(
        ">SYS_INFO_GET=?", r">SYS_INFO_GET=MegaSig U987 Firmware.+"
    )
    serial_number = Spec(">SN_INFO_GET=?", r">SN_INFO_GET=.+")
    profile = DeviceProfile(
        baudrates=[baudrate],
        probe=system_info,
        serial=SerialConfig(dtr=False, rts=False),
        framing=FramingConfig(
            mode=FramingMode.LINE,
            terminator=b"\n",
        ),
    )
    forge = SerialForge()
    model = forge.add_device("hardware", profile=profile)
    model.add(system_info)
    model.add(serial_number)
    raw_received: list[Message[Any]] = []
    raw_sent: list[bytes] = []
    forge.received.connect(raw_received.append)
    forge.raw_sent.connect(raw_sent.append)
    try:
        found = forge.scan_sync(port=port)
        assert len(found) == 1 and found[0].port == port
        forge.connect_sync(
            DeviceInfo(port=port, baudrate=baudrate, model_name="hardware")
        )
        app.processEvents()
        raw_received.clear()
        raw_sent.clear()
        info = forge.send_sync(system_info)
        callbacks: list[Message[str]] = []
        threads: list[QThread] = []

        def on_sn(message: Message[str]) -> None:
            callbacks.append(message)
            threads.append(QThread.currentThread())

        call = forge.send_async(serial_number).add_done_callback(on_sn)
        deadline = time.monotonic() + 3
        while not callbacks and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        sn = call.result()
        assert info.ok and "U987" in info.data[0]
        assert "Firmware" in info.data[0]
        assert info.spec is system_info
        assert info.complete
        assert info.completion_reason is CompletionReason.RESPONSE
        assert info.raw_frames[0].endswith(b"\r")
        assert sn.ok and bool(sn.data)
        assert sn.spec is serial_number
        assert callbacks == [sn] and threads == [app.thread()]
        assert raw_sent == [b">SYS_INFO_GET=?\r\n", b">SN_INFO_GET=?\r\n"]
        assert len(raw_received) == 2
        assert all(
            message.raw_data.endswith(b"\r\n") for message in raw_received
        )
        # SYS is a one-line query. Deliberately ask for two frames to verify
        # the strict timeout path against a real port without changing device
        # state; this is not a claim about a native U987 multi-line command.
        strict_model = forge.add_device("strict", profile=profile)
        strict = strict_model.add(
            ">SYS_INFO_GET=?",
            system_info.pattern,
            mode=ResponseMode.MULTI,
            count=2,
            completion=MultiCompletion.STRICT,
            idle_timeout_s=0.1,
        )
        forge.connect_sync(
            DeviceInfo(port=port, baudrate=baudrate, model_name="strict")
        )
        with pytest.raises(CommandTimeoutError) as error:
            forge.send_sync(strict)
        partial = error.value.result
        assert (
            partial.data == info.data and partial.raw_frames == info.raw_frames
        )
        assert not partial.complete
        assert partial.completion_reason is CompletionReason.IDLE_TIMEOUT
        idle_model = forge.add_device("idle", profile=profile)
        idle = idle_model.add(
            ">SYS_INFO_GET=?",
            system_info.pattern,
            mode=ResponseMode.MULTI,
            completion=MultiCompletion.IDLE,
            idle_timeout_s=0.1,
        )
        forge.connect_sync(
            DeviceInfo(port=port, baudrate=baudrate, model_name="idle")
        )
        complete = forge.send_sync(idle)
        assert complete.data == info.data and complete.complete
        assert complete.completion_reason is CompletionReason.IDLE
    finally:
        forge.disconnect()
    assert forge.state is ConnectionState.DISCONNECTED
    # A second owner can immediately reopen the port after cleanup.
    second = SerialForge()
    second.add_device("hardware", profile=profile, commands=[system_info])
    try:
        second.connect_sync(
            DeviceInfo(port=port, baudrate=baudrate, model_name="hardware")
        )
        assert second.send_sync(system_info).complete
    finally:
        second.disconnect()
