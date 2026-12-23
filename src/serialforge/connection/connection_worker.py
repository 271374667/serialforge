"""QtCore connection worker for command pumping and automatic recovery."""

from __future__ import annotations

import random
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from loguru import logger

from serialforge.advanced import (
    ClosePlan,
    FramingConfig,
    ProbeSpec,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.connection.command_call import CommandCall
from serialforge.connection.read_thread import ReadThread
from serialforge.discovery import DeviceFinder
from serialforge.discovery.port_scanner import PortScanner
from serialforge.enums import (
    CommandPriority,
    CommandStatus,
    ConnectionState,
    FramingMode,
    ScanMode,
    SendRoute,
)
from serialforge.errors import PortNotFoundError, SerialForgeError
from serialforge.message import Message
from serialforge.models import (
    CommandResult,
    CommandSpec,
    DeviceInfo,
    _cached_pattern,
)
from serialforge.protocols import TransportProtocol

# pylint: disable=no-name-in-module
from serialforge.qt_core import Qt, QThread
from serialforge.settings import (
    CLOSE_IO_RETRY_INTERVAL_S,
    CLOSE_IO_RETRY_LIMIT_S,
    LOG_ENABLED,
    WORKER_IDLE_POLL_S,
)
from serialforge.transport import BackendSwitch, PortOptions, PortRegistry

# The worker coordinates the facade's private state across Qt threads.
# pylint: disable=protected-access,too-many-instance-attributes
# One existing worker owns opening, recovery and cleanup; state must remain
# shared. Driver/plugin exceptions at thread boundaries are always reported.
# pylint: disable=too-many-public-methods,too-many-branches
# pylint: disable=too-many-statements,broad-exception-caught

if TYPE_CHECKING:
    from serialforge.connection.handler_core import HandlerCore


class ConnectionWorker(QThread):
    """Own connection attempts, command pumping, and automatic recovery."""

    def __init__(self, handler: HandlerCore, target: DeviceInfo | None) -> None:
        """Create a stopped worker for one explicit connection session."""
        super().__init__()
        self._handler: HandlerCore = handler
        runtime = handler._profile.runtime
        assert isinstance(runtime, RuntimeConfig)
        self._runtime: RuntimeConfig = runtime
        self._target: DeviceInfo | None = target
        self._stop: threading.Event = threading.Event()
        self._wake: threading.Event = threading.Event()
        self._io_failed: threading.Event = threading.Event()
        self._transport: TransportProtocol | None = None
        self._reader: ReadThread | None = None
        self._device: DeviceInfo | None = None
        self._port: str | None = None
        self._reconnects: int = 0
        self._session_started: bool = False
        self._finder: DeviceFinder | None = None
        self._connection_completed: threading.Event = threading.Event()
        self._connection_error: SerialForgeError | None = None
        self._close_requested: threading.Event = threading.Event()
        self._cleanup_started: threading.Event = threading.Event()
        self._close_plan: ClosePlan | None = None
        self._close_deadline: float = float("inf")
        self._cleanup_deadline: float = float("inf")
        self._io_lock: threading.RLock = threading.RLock()
        self.cleanup_results: list[Message[object]] = []
        self.cleanup_error: str = ""
        self._recovery_deadline: float | None = None
        self._recovering: bool = False
        self._opening_done: threading.Event = threading.Event()
        self._opening_done.set()
        self._open_resources: list[threading.Event] = []
        self._lease: object | None = None
        self._probe_resources: list[threading.Event] = []
        handler._dispatcher.set_wakeup(self._wake.set)

    @property
    def resources_released(self) -> bool:
        """Report real reclamation, including abandoned late-open helpers."""
        return (
            self._opening_done.is_set()
            and all(event.is_set() for event in self._open_resources)
            and all(event.is_set() for event in self._probe_resources)
            and self._port is None
            and self._transport is None
            and self._reader is None
        )

    def request_close(self, plan: ClosePlan, deadline: float) -> None:
        """Cancel business before allowing the worker to run bounded cleanup."""
        with self._io_lock:
            if self._close_plan is None:
                self._close_plan = plan
                self._close_deadline = deadline
                self._close_requested.set()
                self._handler._dispatcher.begin_close()
        finder = self._finder
        if finder is not None:
            finder.cancel()
        self._wake.set()
        self.cancel_close_io()

    def wake(self) -> None:
        """Wake an idle pump loop after external input or failure."""
        self._wake.set()

    def cancel_close_io(self) -> None:
        """Repeat normal-I/O cancellation without poisoning cleanup writes."""
        with self._io_lock:
            if (
                self._cleanup_started.is_set()
                and time.monotonic() < self._cleanup_deadline
            ):
                return
            if not self._cleanup_started.is_set():
                self._stop_reader()
            self._cancel_transport_io(read=True, write=True)

    def recovery_expired(self) -> bool:
        """Test the total recovery deadline independently of retry counts."""
        return (
            self._recovery_deadline is not None
            and time.monotonic() >= self._recovery_deadline
        )

    @property
    def port(self) -> str | None:
        """Return the port currently held by this worker."""
        return self._port

    def request_stop(self) -> None:
        """Stop reads, writes, retries, and future command pumping."""
        self._stop.set()
        self._close_requested.set()
        self._wake.set()
        finder = self._finder
        if finder is not None:
            try:
                finder.cancel()
            except (OSError, RuntimeError, TypeError) as exc:
                self._record_cancel_error("discovery cancellation", exc)
        self._stop_reader()
        self._cancel_transport_io(read=True, write=True)

    def _record_cancel_error(self, action: str, error: BaseException) -> None:
        """Retain one shutdown failure without aborting the close sequence."""
        if not self.cleanup_error:
            self.cleanup_error = f"{action}: {error}"
        if LOG_ENABLED:
            logger.debug("{} failed during shutdown: {}", action, error)

    def _stop_reader(self) -> None:
        """Request read-loop exit, tolerating a driver cancellation failure."""
        reader = self._reader
        if reader is None:
            return
        try:
            reader.request_stop()
        except (OSError, RuntimeError, TypeError) as exc:
            self._record_cancel_error("read cancellation", exc)

    def _cancel_transport_io(self, *, read: bool, write: bool) -> None:
        """Cancel only requested directions and keep a failure from aborting."""
        transport = self._transport
        if transport is None:
            return
        if read:
            try:
                transport.cancel_read()
            except (OSError, RuntimeError, TypeError) as exc:
                self._record_cancel_error("read cancellation", exc)
        if write:
            try:
                transport.cancel_write()
            except (OSError, RuntimeError, TypeError) as exc:
                self._record_cancel_error("write cancellation", exc)

    def wait_for_connection(self) -> None:
        """Wait without Qt events until ready or startup cleanup finishes."""
        self._connection_completed.wait()
        if self._connection_error is not None:
            self.wait(5000)
            raise self._connection_error

    def finish_startup(self) -> None:
        """Release the startup waiter once, carrying readiness or an error."""
        if self._connection_completed.is_set():
            return
        if (
            self._handler.state is not ConnectionState.CONNECTED
            and self._connection_error is None
        ):
            self._connection_error = SerialForgeError(
                "connection attempt was cancelled"
                if self._stop.is_set()
                else "connection attempt ended before ready"
            )
        self._connection_completed.set()

    def report_failure(self, error: Exception) -> bool:
        """Publish a worker error and identify whether startup failed."""
        initial = not self._connection_completed.is_set()
        payload = (
            error
            if isinstance(error, SerialForgeError)
            else SerialForgeError(str(error))
        )
        if initial:
            self._connection_error = payload
        self._handler._report_error(payload)
        if initial:
            self._handler._transition(ConnectionState.FAILED)
        else:
            self._mark_reconnecting()
        return initial

    def _mark_reconnecting(self) -> None:
        """先切调度器为重连排队模式，再对外发布重连状态。"""
        self._handler._dispatcher.set_connected(False, reconnecting=True)
        self._handler._transition(ConnectionState.RECONNECTING)

    def finish_connection(self) -> None:
        """Close the session and unblock startup even if cleanup fails."""
        try:
            self.close_transport()
            self._handler._traffic.end_connection()
            if (
                self._stop.is_set() or self._close_requested.is_set()
            ) and self.resources_released:
                self._handler._transition(ConnectionState.DISCONNECTED)
        finally:
            self.finish_startup()

    def write(self, data: bytes) -> int:
        """Write through the current transport and report a broken handle."""
        transport = self._transport
        if transport is None or self._stop.is_set():
            raise RuntimeError("serial transport is not connected")
        try:
            written = transport.write(data)
            if written > 0:
                self._handler.raw_sent.emit(data[:written])
            return written
        except (OSError, RuntimeError):
            self._io_failed.set()
            raise

    def clear_input(self) -> None:
        """Discard stale bytes after an exclusive timeout."""
        transport = self._transport
        if transport is not None:
            transport.reset_input_buffer()

    def interrupt_write(self) -> None:
        """Cancel an in-progress call write without stopping the reader."""
        with self._io_lock:
            transport = self._transport
            if transport is not None:
                try:
                    transport.cancel_write()
                except (OSError, RuntimeError, TypeError) as exc:
                    self._handler._report_error(exc)

    # ty: ignore[missing-override-decorator] -- Python 3.11 has no typing.override;
    # do not require a development-only backport to run the installed library.
    def run(self) -> None:
        """Open once, recover unexpected loss, and close every handle."""
        runtime = self._handler._profile.runtime
        assert isinstance(runtime, RuntimeConfig)
        attempts = 0
        first = True
        try:
            while (
                not self._stop.is_set() and not self._close_requested.is_set()
            ):
                if self.recovery_expired():
                    self._handler._transition(ConnectionState.FAILED)
                    break
                try:
                    device = self.resolve_target(reconnect=not first)
                    if (
                        self._stop.is_set()
                        or self._close_requested.is_set()
                        or self.recovery_expired()
                    ):
                        break
                    self.open_device(device)
                    if (
                        self._stop.is_set()
                        or self._close_requested.is_set()
                        or self.recovery_expired()
                    ):
                        break
                    self.run_connected()
                    first = False
                    if self._stop.is_set() or self._close_requested.is_set():
                        break
                    self._mark_reconnecting()
                # A worker failure must reach the blocked caller as an error,
                # including exceptions raised by application probe predicates.
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    if (
                        not self._stop.is_set()
                        and not self._close_requested.is_set()
                    ):
                        if self.report_failure(exc):
                            return
                        first = False
                finally:
                    if (
                        not first
                        and not self._recovering
                        and not self._stop.is_set()
                        and not self._close_requested.is_set()
                    ):
                        attempts = 0
                        self._recovering = True
                        policy = runtime.recovery
                        if (
                            policy is not None
                            and policy.total_timeout_s is not None
                        ):
                            self._recovery_deadline = (
                                time.monotonic() + policy.total_timeout_s
                            )
                    self.close_transport()
                if self._stop.is_set() or self._close_requested.is_set():
                    break
                policy = runtime.recovery
                if policy is not None and not policy.enabled:
                    self._handler._transition(ConnectionState.FAILED)
                    break
                attempts += 1
                limit = (
                    policy.max_attempts
                    if policy is not None and policy.max_attempts is not None
                    else runtime.reconnect_max_attempts
                )
                if limit is not None and attempts > limit:
                    self._handler._transition(ConnectionState.FAILED)
                    return
                delay = min(
                    runtime.reconnect_initial_s * 2 ** min(attempts - 1, 30),
                    runtime.reconnect_max_s,
                )
                if self._recovery_deadline is not None:
                    delay = min(
                        delay,
                        max(0.0, self._recovery_deadline - time.monotonic()),
                    )
                self._close_requested.wait(delay * random.uniform(0.9, 1.0))
        finally:
            if (
                self.recovery_expired()
                and not self._stop.is_set()
                and not self._close_requested.is_set()
            ):
                self._handler._transition(ConnectionState.FAILED)
            self.finish_connection()

    def resolve_target(self, *, reconnect: bool) -> DeviceInfo:
        """Resolve an explicit target or ask discovery for a matching device."""
        if reconnect and self._device is not None:
            previous = self._device
            policy = self._runtime.recovery
            if policy is not None and policy.mode == "original_port":
                return previous
            candidates = PortScanner(
                self._handler._profile, BackendSwitch.current()
            ).scan()
            for candidate in candidates:
                same_serial = bool(previous.serial_number) and (
                    previous.serial_number == candidate.serial_number
                )
                same_location = bool(previous.location) and (
                    previous.location == candidate.location
                )
                if same_serial or same_location:
                    return replace(candidate, baudrate=previous.baudrate)
                if (
                    not previous.serial_number
                    and not previous.location
                    and candidate.port == previous.port
                ):
                    return replace(candidate, baudrate=previous.baudrate)
            runtime = self._handler._profile.runtime
            assert isinstance(runtime, RuntimeConfig)
            if not runtime.reprobe_on_reconnect:
                return previous
        target = None if reconnect else self._target
        if isinstance(target, DeviceInfo):
            return target
        self._handler._transition(ConnectionState.PROBING)
        profile = self._handler._profile
        if self._recovery_deadline is not None:
            remaining = self._recovery_deadline - time.monotonic()
            if remaining <= 0:
                raise SerialForgeError("recovery window exhausted")
            profile = replace(
                profile,
                runtime=replace(
                    self._runtime,
                    probe_total_timeout_s=min(
                        self._runtime.probe_total_timeout_s, remaining
                    ),
                ),
            )
        finder = DeviceFinder(profile)
        finder._preserve_cancel = True
        finder._raw_received = self._handler.raw_received.emit
        finder._raw_sent = self._handler.raw_sent.emit
        finder._resource_started = self._probe_resources.append
        self._finder = finder
        try:
            if self._stop.is_set() or self._close_requested.is_set():
                raise PortNotFoundError("device discovery was cancelled")
            results = finder.find(ScanMode.FIRST_MATCH)
        finally:
            self._finder = None
        if not results:
            raise PortNotFoundError(
                "no matching serial device found on available ports"
            )
        return results[0]

    def open_device(self, device: DeviceInfo) -> None:
        """Claim and open a port, then start its independent read thread."""
        profile = self._handler._profile
        serial_config = profile.serial
        assert isinstance(serial_config, SerialConfig)
        baudrate = device.baudrate or profile.baudrates[0]
        self._handler._transition(ConnectionState.CONNECTING)
        lease = object()
        PortRegistry.acquire(device.port, lease)
        self._lease = lease
        self._port = device.port
        transport = self.open_handle(device, serial_config, baudrate, lease)
        self._transport = transport
        transport.set_control_lines(
            dtr=serial_config.dtr, rts=serial_config.rts
        )
        if serial_config.rx_buffer_size is not None:
            transport.set_buffer_size(serial_config.rx_buffer_size)
        settle = serial_config.settle_time_s
        if self._recovery_deadline is not None:
            settle = min(
                settle, max(0.0, self._recovery_deadline - time.monotonic())
            )
        if (
            self._close_requested.wait(settle)
            or self._stop.is_set()
            or self.recovery_expired()
        ):
            return
        framing = profile.framing or FramingConfig(
            mode=FramingMode.LINE,
            terminator=profile.terminator.encode(profile.encoding),
        )
        self._device = device
        self._io_failed.clear()
        self._handler._dispatcher.set_clear_input(self.clear_input)
        self._handler._dispatcher.set_interrupt_write(self.interrupt_write)
        self._handler._dispatcher.set_connected(True)
        self._handler._dispatcher.set_ready(False)
        reader = ReadThread(self._handler, transport, framing)
        self._reader = reader
        reader.start()

    def open_handle(
        self,
        device: DeviceInfo,
        config: SerialConfig,
        baudrate: int,
        lease: object,
    ) -> TransportProtocol:
        """Bound driver open and reclaim a late handle without activating it."""
        backend = BackendSwitch.current()
        opened: list[TransportProtocol] = []
        errors: list[Exception] = []
        ready = threading.Event()
        lock = threading.Lock()
        abandoned = False
        finished = threading.Event()
        self._opening_done = finished
        self._open_resources = [
            event for event in self._open_resources if not event.is_set()
        ]
        self._open_resources.append(finished)

        def open_port() -> None:
            try:
                opened.append(
                    backend.open(
                        device.port, PortOptions.build(config, baudrate)
                    )
                )
            except Exception as exc:
                errors.append(exc)
            with lock:
                discard = abandoned
                ready.set()
            if discard:
                if opened:
                    deadline = time.monotonic() + CLOSE_IO_RETRY_LIMIT_S
                    while True:
                        try:
                            opened[0].close()
                            break
                        except (OSError, RuntimeError) as exc:
                            self.cleanup_error = f"late open reclamation: {exc}"
                            if time.monotonic() >= deadline:
                                self._record_cancel_error(
                                    "late open reclamation",
                                    TimeoutError("close retry limit reached"),
                                )
                                return
                            time.sleep(CLOSE_IO_RETRY_INTERVAL_S)
                PortRegistry.release(device.port, lease)
            finished.set()

        threading.Thread(
            target=open_port,
            name=f"serialforge-connect-open-{device.port}",
            daemon=True,
        ).start()
        end = time.monotonic() + self._runtime.probe_open_timeout_s
        if self._recovery_deadline is not None:
            end = min(end, self._recovery_deadline)
        while (
            not ready.is_set()
            and not self._stop.is_set()
            and not self._close_requested.is_set()
            and time.monotonic() < end
        ):
            ready.wait(0.005)
        with lock:
            abandoned = not ready.is_set()
        if abandoned:
            self._port = None
            self._lease = None
            raise SerialForgeError(
                "serial open cancelled/timed out; late handle remains owned"
            )
        if errors:
            raise errors[0]
        return opened[0]

    def run_connected(self) -> None:
        """Run initialization, publish state, and pump until loss or stop."""
        profile = self._handler._profile
        policy = self._runtime.recovery
        if (
            self._recovering
            and policy is not None
            and policy.verify_identity
            and not self.check_heartbeat()
        ):
            raise SerialForgeError(
                "recovered device failed identity verification"
            )
        sequence = (
            self._handler._init_sequence
            if not self._recovering or policy is None or policy.run_init
            else ()
        )
        for item in sequence:
            try:
                result = self._run_command(item)
            except SerialForgeError as exc:
                self._handler._report_error(exc)
                continue
            if result is None or result.status is not CommandStatus.OK:
                self._handler._report_error(
                    SerialForgeError(f"initialization command failed: {item!r}")
                )
            if (
                self._stop.is_set()
                or self._close_requested.is_set()
                or self.recovery_expired()
                or self._reader_failed()
            ):
                break
        if (
            self._stop.is_set()
            or self._close_requested.is_set()
            or self.recovery_expired()
        ):
            return
        if self._reader_failed():
            raise SerialForgeError(
                "serial connection was lost during initialization"
            )
        port = self._port
        assert port is not None
        if not self._session_started:
            self._handler._traffic.begin_connection(port)
            self._session_started = True
        else:
            self._reconnects += 1
            self._handler._traffic.record_event(
                port, f"RECONNECTED attempt={self._reconnects}"
            )
        self._handler._transition(ConnectionState.CONNECTED)
        self._handler._dispatcher.set_ready(True)
        self._recovering = False
        self._recovery_deadline = None
        self.finish_startup()
        last_heartbeat = time.monotonic()
        while (
            not self._stop.is_set()
            and not self._close_requested.is_set()
            and not self._reader_failed()
        ):
            self._wake.clear()
            self._handler._dispatcher.pump()
            self._handler._traffic.flush_stream_traffic()
            now = time.monotonic()
            if (
                profile.heartbeat_s is not None
                and now - last_heartbeat >= profile.heartbeat_s
            ):
                if not self.check_heartbeat():
                    self._io_failed.set()
                    break
                last_heartbeat = time.monotonic()
            if self._reader_failed():
                break
            timeout = self.wait_timeout_s(
                time.monotonic(),
                heartbeat_s=profile.heartbeat_s,
                last_heartbeat=last_heartbeat,
            )
            self._wake.wait(timeout)
        if (
            not self._stop.is_set()
            and not self._close_requested.is_set()
            and self._reader is not None
        ):
            failure = self._reader.failure
            self._handler._report_error(
                failure or SerialForgeError("serial connection was lost")
            )

    def _reader_failed(self) -> bool:
        """Return whether either I/O direction can no longer be used."""
        reader = self._reader
        return self._io_failed.is_set() or (
            reader is not None and reader.failure is not None
        )

    def wait_timeout_s(
        self,
        now: float,
        *,
        heartbeat_s: float | None,
        last_heartbeat: float,
    ) -> float:
        """Bound idle waiting by dispatcher deadlines, heartbeat and a cap."""
        delay = self._handler._dispatcher.next_wait_s(now)
        timeout = (
            WORKER_IDLE_POLL_S
            if delay is None
            else min(max(0.0, delay), WORKER_IDLE_POLL_S)
        )
        if heartbeat_s is not None:
            timeout = min(timeout, max(0.0, last_heartbeat + heartbeat_s - now))
        return timeout

    def _run_command(self, item: CommandSpec | str) -> CommandResult | None:
        """Wait for one internal command while reads continue independently."""
        received: list[CommandResult] = []

        def on_finished(result: CommandResult) -> None:
            received.append(result)
            self._wake.set()

        dispatcher = self._handler._dispatcher
        dispatcher.command_finished.connect(
            on_finished, Qt.ConnectionType.DirectConnection
        )
        try:
            ticket = dispatcher.submit(
                item,
                priority=CommandPriority.HIGH,
                allow_raw_text=False,
                _internal=True,
            )
            while (
                not self._stop.is_set()
                and not self._close_requested.is_set()
                and not self.recovery_expired()
            ):
                for result in tuple(received):
                    if result.request_id == ticket.request_id:
                        return result
                if self._reader_failed():
                    break
                self._wake.clear()
                dispatcher.pump()
                delay = dispatcher.next_wait_s(time.monotonic())
                timeout = (
                    WORKER_IDLE_POLL_S
                    if delay is None
                    else min(max(0.0, delay), WORKER_IDLE_POLL_S)
                )
                self._wake.wait(timeout)
            return None
        finally:
            dispatcher.command_finished.disconnect(on_finished)

    def check_heartbeat(self) -> bool:
        """Verify liveness using the configured probe declaration."""
        probe = self._handler._profile.probe
        if isinstance(probe, CommandSpec):
            if not self._handler._registry.contains(probe):
                self._handler._registry.register(probe)
            result = self._run_command(probe)
            return result is not None and result.status is CommandStatus.OK
        assert isinstance(probe, ProbeSpec)
        existing = self._handler._registry.resolve_text(
            probe.request, self._handler._profile.terminator
        )
        temporary = existing is None
        spec = (
            CommandSpec(
                probe.request,
                r"(?s)(?P<response>.*)",
                timeout_s=probe.timeout_s,
            )
            if temporary
            else existing[0]
        )
        if temporary:
            self._handler._registry.register(spec)
        try:
            result = self._run_command(spec)
        finally:
            if temporary:
                self._handler._registry.unregister(spec)
        if result is None or result.status is not CommandStatus.OK:
            return False
        frame = result.raw_frames[-1]
        response = (
            frame.decode(self._handler._profile.encoding, errors="replace")
            if isinstance(frame, bytes)
            else frame
        )
        if response == probe.request.strip():
            return False
        if isinstance(probe.expect, str):
            return _cached_pattern(probe.expect).fullmatch(response) is not None
        return bool(probe.expect(response))

    def close_transport(self) -> None:
        """Stop the reader, close the handle, and release ownership."""
        if self._close_plan is not None and not self._cleanup_started.is_set():
            self.run_cleanup()
        dispatcher = self._handler._dispatcher
        dispatcher.set_connected(
            False,
            user_initiated=self._stop.is_set()
            or self._close_requested.is_set(),
            reconnecting=(
                not self._stop.is_set()
                and not self._close_requested.is_set()
                and self._handler.state is ConnectionState.RECONNECTING
            ),
        )
        reader = self._reader
        if reader is not None:
            self._stop_reader()
            # A public close may time out, but the worker retains the live
            # reader and lease until the driver actually releases its I/O.
            deadline = time.monotonic() + CLOSE_IO_RETRY_LIMIT_S
            while not reader.wait(20):
                self._stop_reader()
                if time.monotonic() >= deadline:
                    self._record_cancel_error(
                        "reader join",
                        TimeoutError("reader did not stop within retry limit"),
                    )
                    return
            self._reader = None
        transport = self._transport
        if transport is not None:
            deadline = time.monotonic() + CLOSE_IO_RETRY_LIMIT_S
            while True:
                try:
                    transport.close()
                    break
                except (OSError, RuntimeError) as exc:
                    if not self.cleanup_error:
                        self.cleanup_error = str(exc)
                        self._handler._report_error(exc)
                    if time.monotonic() >= deadline:
                        self._record_cancel_error(
                            "transport close",
                            TimeoutError("close retry limit reached"),
                        )
                        return
                    time.sleep(CLOSE_IO_RETRY_INTERVAL_S)
            self._transport = None
        port = self._port
        self._port = None
        if port is not None:
            lease = self._lease
            self._lease = None
            if lease is not None:
                PortRegistry.release(port, lease)

    def run_cleanup(self) -> None:
        """Run one cleanup budget on the existing dispatcher."""
        plan = self._close_plan
        assert plan is not None
        reader = self._reader
        if reader is not None:
            self._stop_reader()
            while not reader.wait(10):
                self._stop_reader()
                if time.monotonic() >= self._close_deadline:
                    self.cleanup_error = (
                        "normal read did not stop before close deadline"
                    )
                    # Resource reclamation continues after the public result.
                    return
            self._reader = None
        with self._io_lock:
            self._cleanup_started.set()
            self._cleanup_deadline = min(
                self._close_deadline, time.monotonic() + plan.cleanup_timeout_s
            )
        transport = self._transport
        if (
            not plan.cleanup
            or transport is None
            or self._stop.is_set()
            or time.monotonic() >= self._cleanup_deadline
        ):
            if plan.cleanup:
                self.cleanup_error = (
                    "cleanup could not start within budget on this transport"
                )
            return
        dispatcher = self._handler._dispatcher
        calls: list[CommandCall[object]] = []
        try:
            transport.reset_output_buffer()
            transport.reset_input_buffer()
            self._io_failed.clear()
            framing = self._handler._profile.framing or FramingConfig(
                terminator=self._handler._profile.terminator.encode(
                    self._handler._profile.encoding
                )
            )
            self._reader = ReadThread(self._handler, transport, framing)
            dispatcher.begin_cleanup()
            self._reader.start()

            def factory(
                request_id: str, spec: CommandSpec | None, route: SendRoute
            ) -> CommandCall[object]:
                call: CommandCall[object] = CommandCall(
                    request_id,
                    spec,
                    route,
                    context={},
                    timeout_s=plan.cleanup_timeout_s,
                    deadline=self._cleanup_deadline,
                    dispatch=lambda action: None,
                    cancel=dispatcher.cancel_ticket,
                )
                calls.append(call)
                return call

            for item in plan.cleanup:
                dispatcher.submit(item, _cleanup=True, _ticket_factory=factory)
            while (
                not self._stop.is_set()
                and time.monotonic() < self._cleanup_deadline
                and not all(call.done for call in calls)
            ):
                if self._reader_failed():
                    break
                self._wake.clear()
                dispatcher.pump()
                now = time.monotonic()
                remaining = self._cleanup_deadline - now
                if remaining <= 0:
                    break
                delay = dispatcher.next_wait_s(now)
                timeout = remaining if delay is None else min(remaining, delay)
                self._wake.wait(min(max(0.0, timeout), WORKER_IDLE_POLL_S))
        except Exception as exc:
            self.cleanup_error = f"cleanup failed: {exc}"
            self._handler._report_error(exc)
        finally:
            for call in calls:
                if not call.done:
                    dispatcher.cancel_ticket(
                        call,
                        CommandStatus.CANCELLED
                        if self._stop.is_set()
                        else CommandStatus.TIMEOUT,
                    )
                self.cleanup_results.append(call.terminal_result())
            if any(not result.ok for result in self.cleanup_results):
                self.cleanup_error = (
                    self.cleanup_error
                    or "cleanup batch failed or exceeded its shared budget"
                )
            dispatcher.set_connected(False, user_initiated=True)


__all__ = ["ConnectionWorker"]
