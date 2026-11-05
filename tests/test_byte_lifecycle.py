"""Fault-inject bounded cleanup, recovery policies and late resource release."""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest

from serialforge import ConnectionState, DeviceInfo, SerialForge
from serialforge.advanced import (
    ByteRequest,
    ClosePlan,
    RecoveryPolicy,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.errors import CommandError, CommandExecutionError
from serialforge.qt_core import QCoreApplication
from serialforge.transport import PortRegistry
from tests.support import SimulatedDevice, use_fake_backend
from tests.support.fault_backend import FaultBackend
from tests.test_command_dispatcher import VERSION


def wait_for(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    end = time.monotonic() + timeout
    while not predicate() and time.monotonic() < end:
        time.sleep(0.002)
    assert predicate()


def force_loss(forge: SerialForge) -> None:
    """Signal an I/O failure only after the session has a live worker."""
    core = forge._core
    assert core is not None
    worker = core._worker
    assert worker is not None
    worker._io_failed.set()


def forge_for(policy: RecoveryPolicy | None = None) -> SerialForge:
    forge = SerialForge(application="core")
    forge.add_device(
        "synthetic",
        baudrates=[115200],
        probe=VERSION,
        commands=[VERSION],
        serial=SerialConfig(settle_time_s=0),
        runtime=RuntimeConfig(
            recovery=policy, reconnect_initial_s=0.01, reconnect_max_s=0.02
        ),
    )
    return forge


TARGET = DeviceInfo(port="SYNTH", model_name="synthetic", baudrate=115200)


def test_cancel_business_before_cleanup_with_lost_read_cancel_and_reopen() -> (
    None
):
    backend = FaultBackend(
        SimulatedDevice(1, 2, port="SYNTH", responses={b"cleanup": b"OK\r\n"})
    )
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        transport = backend.handles[-1]
        transport.min_read_cancels = 2
        transport.block_reads = True
        wait_for(transport.read_entered.is_set)
        pending = forge.send_async(ByteRequest(b"business", lambda frame: True))
        queued = forge.send_async(b"queued")
        close = forge.close_async(
            ClosePlan(
                (
                    ByteRequest(
                        b"cleanup", lambda frame: frame == b"OK", count=1
                    ),
                ),
                timeout_s=1,
            )
        )
        assert forge.close_async() is close
        with pytest.raises(CommandError, match="closing"):
            forge.send_async(b"new")
        assert close._done_event.wait(1)
        report = close.result().data[0]
        assert pending.done and queued.done
        assert (
            not pending.terminal_result().ok and not queued.terminal_result().ok
        )
        assert report.released and report.cleanup_results[0].ok
        assert transport.cancel_read_count >= 2
        assert transport.writes[-1] == b"cleanup"
        assert b"queued" not in transport.writes
        assert not PortRegistry.is_owned("SYNTH")
        assert forge.close_async() is close
        forge.connect_sync(TARGET)
        assert forge.send_sync(b"normal").ok
        forge.disconnect()


def test_blocked_normal_write_is_interrupted_before_cleanup() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        transport = backend.handles[-1]
        transport.block_payload = b"business"
        business = forge.send_async(b"business")
        wait_for(transport.write_entered.is_set)
        result = forge.close_sync(ClosePlan((b"cleanup",), timeout_s=0.5))
        assert result.data[0].released
        assert business.done and not business.terminal_result().ok
        assert transport.writes == [b"business", b"cleanup"]


def test_cleanup_uses_one_shared_budget_and_reports_unstarted_steps() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        started = time.monotonic()
        with pytest.raises(CommandExecutionError) as caught:
            forge.close_sync(
                ClosePlan(
                    (ByteRequest(b"no-reply", lambda frame: True), b"never"),
                    timeout_s=0.4,
                    cleanup_timeout_s=0.08,
                )
            )
        assert time.monotonic() - started < 0.4
        report = caught.value.result.data[0]
        assert report.released
        assert len(report.cleanup_results) == 2
        assert all(not item.ok for item in report.cleanup_results)
        assert backend.handles[-1].writes == [b"no-reply"]


def test_blocked_cleanup_write_is_cancelled_at_shared_budget() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        backend.handles[-1].block_payload = b"cleanup"
        started = time.monotonic()
        with pytest.raises(CommandExecutionError) as caught:
            forge.close_sync(
                ClosePlan((b"cleanup",), timeout_s=0.4, cleanup_timeout_s=0.08)
            )
        assert time.monotonic() - started < 0.4
        assert caught.value.result.data[0].released
        assert not caught.value.result.data[0].cleanup_results[0].ok


def test_close_timeout_retains_live_reader_and_lease_until_actual_exit() -> (
    None
):
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        transport = backend.handles[-1]
        transport.block_reads = True
        transport.ignore_cancel = True
        wait_for(transport.read_entered.is_set)
        try:
            with pytest.raises(CommandExecutionError) as caught:
                forge.close_sync(ClosePlan(timeout_s=0.08))
            assert not caught.value.result.data[0].released
            assert PortRegistry.is_owned("SYNTH")
        finally:
            transport.ignore_cancel = False
            transport.read_release.set()
        wait_for(lambda: not PortRegistry.is_owned("SYNTH"))
        forge.disconnect()


def test_disabled_recovery_does_not_open_again() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(RecoveryPolicy(enabled=False))
        forge.connect_sync(TARGET)
        backend.handles[-1].inject(b"x")
        force_loss(forge)
        wait_for(lambda: forge.state is ConnectionState.FAILED)
        assert len(backend.attempts) == 1
        forge.disconnect()


def test_original_port_recovery_revalidates_identity_and_skips_init() -> None:
    backend = FaultBackend(
        SimulatedDevice(
            1,
            2,
            port="SYNTH",
            responses={b"Version\r\n": b"Software version 1.02\r\n"},
        )
    )
    with use_fake_backend(backend):
        forge = forge_for(
            RecoveryPolicy(
                mode="original_port", total_timeout_s=0.5, run_init=False
            )
        )
        forge.connect_sync(TARGET)
        force_loss(forge)
        wait_for(
            lambda: (
                len(backend.handles) == 2
                and forge.state is ConnectionState.CONNECTED
            )
        )
        assert backend.attempts == ["SYNTH", "SYNTH"]
        assert backend.handles[-1].writes == [b"Version\r\n"]
        forge.disconnect()


def test_wrong_identity_exhausts_total_window_then_closes() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(
            RecoveryPolicy(mode="original_port", total_timeout_s=0.08)
        )
        forge.connect_sync(TARGET)
        force_loss(forge)
        wait_for(lambda: forge.state is ConnectionState.FAILED)
        assert len(backend.attempts) == 2
        forge.disconnect()


def test_close_during_late_recovery_open_never_activates_late_handle() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(
            RecoveryPolicy(mode="original_port", total_timeout_s=0.5)
        )
        forge.connect_sync(TARGET)
        backend.block_open_from = 2
        force_loss(forge)
        wait_for(backend.open_entered.is_set)
        try:
            with pytest.raises(CommandExecutionError) as caught:
                forge.close_sync(ClosePlan(timeout_s=0.08))
            assert not caught.value.result.data[0].released
            assert PortRegistry.is_owned("SYNTH")
        finally:
            backend.open_release.set()
        wait_for(
            lambda: len(backend.handles) == 2 and backend.handles[-1].closed
        )
        assert backend.handles[-1].writes == []
        assert not PortRegistry.is_owned("SYNTH")
        forge.disconnect()


def test_attempt_limit_bounds_recovery_without_replaying_unsafe_bytes() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(
            RecoveryPolicy(
                mode="original_port", max_attempts=2, verify_identity=False
            )
        )
        forge.connect_sync(TARGET)
        backend.reject_open_from = 2
        call = forge.send_async(ByteRequest(b"unsafe", lambda frame: True))
        wait_for(lambda: backend.handles[-1].writes == [b"unsafe"])
        force_loss(forge)
        wait_for(lambda: forge.state is ConnectionState.FAILED)
        assert len(backend.attempts) == 3
        assert call.done and not call.terminal_result().ok
        assert backend.handles[0].writes == [b"unsafe"]
        forge.disconnect()


def test_close_cancels_recovery_backoff_without_a_late_reopen() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(
            RecoveryPolicy(mode="original_port", verify_identity=False)
        )
        forge.connect_sync(TARGET)
        backend.reject_open_from = 2
        force_loss(forge)
        wait_for(lambda: len(backend.attempts) >= 2)
        assert forge.close_sync(ClosePlan(timeout_s=0.3)).data[0].released
        count = len(backend.attempts)
        time.sleep(0.05)
        assert len(backend.attempts) == count


def test_close_tracks_late_probe_open_and_cancels_discovery() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    backend.block_open_from = 1
    with use_fake_backend(backend):
        forge = forge_for()
        scan = forge.scan_async()
        wait_for(backend.open_entered.is_set)
        try:
            with pytest.raises(CommandExecutionError) as caught:
                forge.close_sync(ClosePlan(timeout_s=0.08))
            assert not caught.value.result.data[0].released
            assert PortRegistry.is_owned("SYNTH")
        finally:
            backend.open_release.set()
        wait_for(lambda: bool(backend.handles) and backend.handles[-1].closed)
        wait_for(lambda: scan.done)
        assert not PortRegistry.is_owned("SYNTH")


def test_expired_gui_close_callback_still_has_a_terminal_result() -> None:
    forge = SerialForge(application="core")
    callbacks: list[object] = []
    call = forge.close_async(ClosePlan(timeout_s=0.05)).add_done_callback(
        callbacks.append
    )
    assert call._done_event.wait(0.2)
    time.sleep(0.06)
    QCoreApplication.processEvents()
    assert callbacks == []
    assert call.result().data[0].released


def test_disconnected_cleanup_is_reported_as_unavailable() -> None:
    forge = SerialForge(application="core")
    with pytest.raises(CommandExecutionError) as caught:
        forge.close_sync(ClosePlan((b"cleanup",)))
    report = caught.value.result.data[0]
    assert report.released
    assert "cleanup unavailable" in report.error_message


def test_cancel_close_aborts_cleanup_but_still_reclaims_resources() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for()
        forge.connect_sync(TARGET)
        transport = backend.handles[-1]
        transport.block_payload = b"cleanup"
        call = forge.close_async(ClosePlan((b"cleanup",), timeout_s=0.5))
        wait_for(transport.write_entered.is_set)
        call.cancel()
        assert call._done_event.wait(0.5)
        with pytest.raises(CommandExecutionError):
            call.result()
        assert call.terminal_result().data[0].released
        assert not PortRegistry.is_owned("SYNTH")


def test_call_cancellation_interrupts_an_already_submitted_write() -> None:
    backend = FaultBackend(SimulatedDevice(1, 2, port="SYNTH"))
    with use_fake_backend(backend):
        forge = forge_for(RecoveryPolicy(enabled=False))
        forge.connect_sync(TARGET)
        transport = backend.handles[-1]
        transport.block_payload = b"business"
        call = forge.send_async(b"business")
        wait_for(transport.write_entered.is_set)
        call.cancel()
        assert call.done
        wait_for(transport.write_release.is_set)
        assert not call.terminal_result().ok
        forge.disconnect()


def test_fatal_plugin_error_fails_call_and_disabled_session() -> None:
    from serialforge.advanced import FramingConfig
    from tests.support.mixed_framer import MixedFramer

    class Broken(MixedFramer):
        # ty: ignore[missing-override-decorator] -- Python 3.10 runtime.
        def feed(self, data: bytes) -> list[bytes]:
            raise ValueError("fatal plugin")

    forge = SerialForge(application="core")
    forge.add_device(
        "broken",
        baudrates=[115200],
        probe=VERSION,
        framing=FramingConfig(factory=Broken),
        serial=SerialConfig(settle_time_s=0),
        runtime=RuntimeConfig(recovery=RecoveryPolicy(enabled=False)),
    )
    backend = FaultBackend(
        SimulatedDevice(1, 2, port="SYNTH", responses={b"query": b"invalid"})
    )
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo(port="SYNTH", model_name="broken"))
        call = forge.send_async(ByteRequest(b"query", lambda frame: True))
        wait_for(lambda: call.done)
        assert "fatal plugin" in call.terminal_result().error_message
        wait_for(lambda: forge.state is ConnectionState.FAILED)
        assert forge.stats().framing_errors == 1
        forge.disconnect()
