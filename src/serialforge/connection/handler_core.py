"""One-device QtCore facade for serial connection and command lifecycle."""

from __future__ import annotations

import threading
import warnings
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

# pylint: enable=no-name-in-module
from serialforge._compat import weak_callback
from serialforge.advanced import CommandPriority, CommandTicket, HandlerStats
from serialforge.connection.command_registry import CommandRegistry
from serialforge.connection.connection_worker import ConnectionWorker
from serialforge.diagnostics import TrafficLogger
from serialforge.enums import CommandStatus, ConnectionState, SendRoute
from serialforge.errors import (
    CommandError,
    ConfigError,
    FramingError,
    SerialForgeError,
)
from serialforge.models import (
    CommandResult,
    CommandSpec,
    DeviceInfo,
    DeviceProfile,
    EventSpec,
    LogConfig,
)

# PySide6 exposes these C++ types through generated bindings, which pylint
# cannot resolve even though ty and Python imports can.
# pylint: disable=no-name-in-module
from serialforge.qt_core import QCoreApplication, QObject, Qt, QThread, Signal

# The facade owns the complete lifecycle state for one serial connection.
# pylint: disable=too-many-instance-attributes

if TYPE_CHECKING:
    from serialforge.connection.command_dispatcher import CommandDispatcher


def normalize_connect_target(
    target: DeviceInfo | list[DeviceInfo] | None,
) -> DeviceInfo | None:
    """Normalize a connect target to one DeviceInfo or None.

    Args:
        target: A DeviceInfo is kept; an empty list means automatic
            discovery (None); a non-empty list keeps its first entry.

    Returns:
        The resolved DeviceInfo, or None for automatic discovery.

    Raises:
        ConfigError: The target is neither DeviceInfo, list[DeviceInfo]
            nor None. Port name strings are rejected because port names
            change between sessions; pass a DeviceInfo obtained from
            SerialForge.list_devices or a scan instead.
    """
    if target is None:
        return None
    if isinstance(target, DeviceInfo):
        return target
    if isinstance(target, list):
        if not all(isinstance(item, DeviceInfo) for item in target):
            raise ConfigError(
                "connect target list accepts DeviceInfo entries only"
            )
        return target[0] if target else None
    raise ConfigError(
        "connect target must be DeviceInfo or list[DeviceInfo], "
        f"not {type(target).__name__}; port name strings are not "
        "accepted, use list_devices() to obtain a DeviceInfo"
    )


class HandlerCore(QObject):
    """Coordinate one device connection, commands and QtCore signals.

    Create and retain the handler in the application's Qt thread. Use QObject
    slots in that thread for queued delivery; keep its event loop running.
    ``send`` accepts calls from any thread. ``connect`` blocks its caller while
    worker threads discover, open and initialize the device; applications may
    call it in their own worker thread. Declarations and results retain the
    original spec identity.

    Attributes:
        connection_state_changed: Emit the new ConnectionState.
        command_finished: Emit one CommandResult per accepted ticket.
        event_received: Emit a DeviceEvent for push, stream or unknown frames.
        traffic_logged: Emit a TrafficRecord when logging is enabled.
        error_occurred: Emit a SerialForgeError for asynchronous failures.

    Example:
        With a QCoreApplication and application-owned declarations already
        created, register before sending: ``handler.register(spec)``;
        ``handler.connect()``; then ``handler.send(spec)``.
        In the completion slot, check ``result.spec is spec`` and ``result.ok``.
        See ``examples/advanced/quick_start.py`` for an executable
        no-hardware application.
    """

    connection_state_changed = Signal(ConnectionState)
    command_finished = Signal(object)
    event_received = Signal(object)
    traffic_logged = Signal(object)
    raw_received = Signal(bytes)
    raw_sent = Signal(bytes)
    frame_received = Signal(bytes)
    error_occurred = Signal(object)

    def __init__(
        self,
        profile: DeviceProfile,
        *,
        log: LogConfig | None = None,
        allow_raw_text: bool = True,
    ) -> None:
        """Create a disconnected handler with no open serial resources.

        Args:
            profile: Device filtering, probing, framing and connection policy.
            log: Optional logging policy; omitted means silent logging.
            allow_raw_text: Allow unmatched text sends when True (default).

        Raises:
            SerialForgeError: No QCoreApplication has been created.
        """
        application = QCoreApplication.instance()
        if application is None:
            raise SerialForgeError("SerialHandler requires a QCoreApplication")
        super().__init__()
        self._profile: DeviceProfile = profile
        self._log: LogConfig = log or LogConfig()
        self._allow_raw_text: bool = allow_raw_text
        self._state: ConnectionState = ConnectionState.DISCONNECTED
        self._state_lock: threading.RLock = threading.RLock()
        self._worker: ConnectionWorker | None = None
        self._startup_cancel: threading.Event | None = None
        self._framing_errors: int = 0
        self._traffic: TrafficLogger = TrafficLogger(
            self._log, profile.runtime, encoding=profile.encoding
        )
        self._forward_traffic_logged: Callable[[Any], None] = (
            self.traffic_logged.emit
        )
        self._forward_traffic_error: Callable[[Any], None] = self._report_error
        self._traffic.traffic_logged.connect(
            self._forward_traffic_logged,
            Qt.ConnectionType.DirectConnection,
        )
        self._traffic.error_occurred.connect(
            self._forward_traffic_error,
            Qt.ConnectionType.DirectConnection,
        )
        self._registry: CommandRegistry = CommandRegistry(profile.terminator)
        # Keep the top-level package import free of advanced implementation.
        # pylint: disable=import-outside-toplevel
        from serialforge.connection.command_dispatcher import CommandDispatcher

        self._dispatcher: CommandDispatcher = CommandDispatcher(
            profile, self._registry, self._write
        )
        self._forward_command_finished: Callable[[Any], None] = (
            self.command_finished.emit
        )
        self._forward_event_received: Callable[[Any], None] = (
            self.event_received.emit
        )
        self._forward_error_occurred: Callable[[Any], None] = (
            self.error_occurred.emit
        )
        self._forward_tx_written: Callable[
            [bytes, SendRoute, CommandSpec | None], None
        ] = self._record_tx
        self._dispatcher.command_finished.connect(
            self._forward_command_finished,
            Qt.ConnectionType.DirectConnection,
        )
        self._dispatcher.event_received.connect(
            self._forward_event_received,
            Qt.ConnectionType.DirectConnection,
        )
        self._dispatcher.error_occurred.connect(
            self._forward_error_occurred,
            Qt.ConnectionType.DirectConnection,
        )
        self._dispatcher.tx_written.connect(
            self._forward_tx_written, Qt.ConnectionType.DirectConnection
        )
        self._init_sequence: tuple[CommandSpec | str, ...] = ()
        self._application: QCoreApplication | None = application
        self._quit_callback: Callable[[], None] | None = weak_callback(
            self.disconnect
        )
        self._released: bool = False
        application.aboutToQuit.connect(self._quit_callback)

    def _write(self, data: bytes) -> int:
        """Send bytes through the active connection worker."""
        worker = self._worker
        if worker is None:
            raise RuntimeError("serial transport is not connected")
        return worker.write(data)

    @property
    def state(self) -> ConnectionState:
        """Return the current connection state."""
        with self._state_lock:
            return self._state

    # ty: ignore[invalid-method-override, missing-override-decorator] --
    # QObject has an unrelated C++ signal-connect overload with the same name.
    def connect(
        self, target: DeviceInfo | list[DeviceInfo] | None = None
    ) -> None:
        """Wait for discovery, opening and initialization to complete.

        Args:
            target: None (or an empty list) discovers devices, filtering
                only when the profile supplies VID/PID. DeviceInfo opens
                directly, using its baudrate or the profile's first rate;
                a non-empty list keeps its first entry. Work runs in
                background threads; returning successfully means the
                connection is ready to send.

        Note:
            Waiting uses thread synchronization and needs no Qt event pumping.
            Call from an application worker thread to keep a UI responsive.

        Raises:
            ConfigError: The target is a port name string or another
                unsupported type; use DeviceInfo from list_devices().
            SerialForgeError: A connection is active, opening fails,
                discovery finds no device, or another thread cancels
                this attempt.
        """
        resolved = normalize_connect_target(target)
        with self._state_lock:
            if self._state not in {
                ConnectionState.DISCONNECTED,
                ConnectionState.FAILED,
            }:
                raise SerialForgeError(
                    f"cannot connect while {self._state.value}"
                )
            worker = self._worker
            if (
                self._startup_cancel is not None
                and self._startup_cancel.is_set()
            ):
                raise SerialForgeError("connection attempt was cancelled")
            if worker is not None and (
                worker.isRunning() or not worker.resources_released
            ):
                raise SerialForgeError(
                    "previous connection worker is still running"
                )
            worker = ConnectionWorker(self, resolved)
            self._worker = worker
            self._transition(
                ConnectionState.CONNECTING
                if isinstance(resolved, DeviceInfo)
                else ConnectionState.PROBING
            )
            worker.start()
            if (
                self._startup_cancel is not None
                and self._startup_cancel.is_set()
            ):
                worker.request_stop()
        worker.wait_for_connection()

    # ty: ignore[invalid-method-override, missing-override-decorator] --
    # This public facade method intentionally shadows QObject.disconnect().
    def disconnect(self) -> None:
        """Stop and join I/O threads; repeated calls have no additional effect.

        Pending commands complete as CANCELLED. Explicit disconnection ends
        the log session and stops automatic reconnect attempts.

        Raises:
            SerialForgeError: The worker cannot stop within five seconds.
        """
        if self._startup_cancel is not None:
            self._startup_cancel.set()
        worker = self._worker
        if worker is not None:
            worker.request_stop()
            for _ in range(50):
                if worker.wait(100) and worker.resources_released:
                    break
                worker.request_stop()
                if not worker.isRunning():
                    threading.Event().wait(0.1)
            else:
                raise SerialForgeError("connection worker did not stop")
            self._worker = None
        self._dispatcher.set_connected(False, user_initiated=True)
        self._traffic.end_connection()
        self._transition(ConnectionState.DISCONNECTED)

    def release(self) -> None:
        """Detach shutdown hooks and close logging resources after disconnect.

        The handler is not reusable after release; the facade calls this when
        replacing a model session and drops the old handler afterwards.
        """
        if self._released:
            return
        self._released = True
        application = self._application
        callback = self._quit_callback
        self._application = None
        self._quit_callback = None
        if application is not None and callback is not None:
            app = QCoreApplication.instance()
            if app is application:
                try:
                    application.aboutToQuit.disconnect(callback)
                except (RuntimeError, TypeError):
                    pass
        with warnings.catch_warnings():
            # PySide warns when a release runs after a connection is gone.
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                self._traffic.traffic_logged.disconnect(
                    self._forward_traffic_logged
                )
                self._traffic.error_occurred.disconnect(
                    self._forward_traffic_error
                )
            except (RuntimeError, TypeError):
                pass
            for signal, receiver in (
                (
                    self._dispatcher.command_finished,
                    self._forward_command_finished,
                ),
                (
                    self._dispatcher.event_received,
                    self._forward_event_received,
                ),
                (
                    self._dispatcher.error_occurred,
                    self._forward_error_occurred,
                ),
                (self._dispatcher.tx_written, self._forward_tx_written),
            ):
                try:
                    signal.disconnect(receiver)
                except (RuntimeError, TypeError):
                    pass
        self._dispatcher.release()
        self._traffic.close()

    def _transition(self, state: ConnectionState) -> None:
        """Publish a state change from either connection thread."""
        with self._state_lock:
            if self._state is state:
                return
            self._state = state
        self.connection_state_changed.emit(state)

    def _report_error(self, error: Exception) -> None:
        """Normalize I/O failures to the public exception hierarchy."""
        payload = (
            error
            if isinstance(error, SerialForgeError)
            else SerialForgeError(str(error))
        )
        self.error_occurred.emit(payload)

    def wake_worker(self) -> None:
        """Wake the connection worker after receiver failure or activity."""
        worker = self._worker
        if worker is not None:
            worker.wake()

    def _receive_frame(self, frame: bytes) -> None:
        """Record and dispatch one completed receive frame."""
        worker = self._worker
        port = worker.port if worker is not None else None
        self._traffic.record_rx(port or "-", frame)
        self.frame_received.emit(frame)
        self._dispatcher.receive_frame(frame)

    def _framing_failed(self, error: FramingError) -> None:
        """Expose parser failures without silently killing the receive loop."""
        self._framing_errors += 1
        self._dispatcher.fail_byte_frames(error)
        self._report_error(error)

    def _record_tx(
        self, data: bytes, route: SendRoute, spec: CommandSpec | None
    ) -> None:
        """Record a successful command write with its original spec."""
        worker = self._worker
        port = worker.port if worker is not None else None
        self._traffic.record_tx(port or "-", data, route, spec)

    def register(self, *specs: CommandSpec | EventSpec) -> None:
        """Register original declarations before sends and event matching.

        Args:
            specs: Frozen CommandSpec or EventSpec objects retained by identity.

        Raises:
            CommandError: Normalized requests or event patterns conflict.
        """
        self._registry.register(*specs)

    def unregister(self, spec: CommandSpec | EventSpec) -> None:
        """Remove a declaration from future sends and event matches.

        Args:
            spec: The exact registered object; existing invocations retain it.
        """
        self._registry.unregister(spec)

    def set_init_sequence(self, items: list[CommandSpec | str]) -> None:
        """Set the ordered commands run before CONNECTED and after reconnect.

        Args:
            items: Registered specs without placeholders or registered command
                text with parameters already rendered. An empty list clears it.

        Raises:
            CommandError: A step is unregistered or requires missing parameters.
        """
        for item in items:
            if isinstance(item, CommandSpec):
                if not self._registry.contains(item):
                    raise CommandError(
                        f"init command {item.name!r} is not registered"
                    )
                if item.placeholders:
                    raise CommandError(
                        "init command with placeholders requires text"
                    )
            elif isinstance(item, str):
                if (
                    self._registry.resolve_text(item, self._profile.terminator)
                    is None
                ):
                    raise CommandError(
                        f"init command text is not registered: {item!r}"
                    )
            else:
                raise CommandError("init sequence accepts CommandSpec or str")
        self._init_sequence = tuple(items)

    def send(
        self,
        target: CommandSpec | str,
        /,
        *,
        priority: CommandPriority | None = None,
        **params: object,
    ) -> CommandTicket:
        """Queue a registered command or safe raw text without blocking.

        Args:
            target: Registered spec or text matched against the registry.
            priority: Optional queue priority; None uses NORMAL.
            **params: Values for named request placeholders; text accepts none.

        Returns:
            A ticket carrying request_id, original spec and routing information.
            Completion arrives on command_finished, including DISCONNECTED or
            BUSY when a send cannot be accepted for transmission.

        Raises:
            CommandError: Spec is unregistered, parameters contain control
                characters, or unmatched text is disabled.
        """
        if priority is None:
            priority = CommandPriority.NORMAL
        return self._dispatcher.submit(
            target,
            priority=priority,
            allow_raw_text=self._allow_raw_text,
            _params=params,
        )

    def send_and_wait(
        self, target: CommandSpec | str, /, *, timeout: float, **params: object
    ) -> CommandResult:
        """Wait in a script thread that has no running Qt event loop.

        Args:
            target: Registered spec or text with the same semantics as send.
            timeout: Maximum wait in seconds; must be positive.
            **params: Named request values accepted by send.

        Returns:
            The terminal CommandResult, including TIMEOUT if the wait expires.

        Raises:
            CommandError: Called in a running Qt event loop or send is invalid.
        """
        try:
            in_loop = QThread.currentThread().loopLevel() > 0
        except AttributeError:
            in_loop = False
        if in_loop:
            raise CommandError("send_and_wait cannot run in a Qt event loop")
        if timeout <= 0:
            raise CommandError("timeout must be positive")
        received: list[CommandResult] = []
        done = threading.Event()
        request_id: str | None = None

        def on_finished(result: CommandResult) -> None:
            received.append(result)
            if result.request_id == request_id:
                done.set()

        self.command_finished.connect(
            on_finished, Qt.ConnectionType.DirectConnection
        )
        try:
            # ty: ignore[invalid-argument-type] -- send validates variadic parameters.
            ticket = self.send(target, **params)
            request_id = ticket.request_id
            if not any(
                result.request_id == ticket.request_id for result in received
            ):
                done.wait(timeout)
            for result in received:
                if result.request_id == ticket.request_id:
                    return result
            self._dispatcher.cancel_ticket(ticket, CommandStatus.TIMEOUT)
            for result in received:
                if result.request_id == ticket.request_id:
                    return result
            raise CommandError("command timeout could not be resolved")
        finally:
            self.command_finished.disconnect(on_finished)

    def set_log_config(self, config: LogConfig) -> None:
        """Apply logging switches during the connection's current session.

        Args:
            config: New logging policy. Disabling output does not add a sink.
        """
        self._log = config
        self._traffic.set_log_config(config)

    def stats(self) -> HandlerStats:
        """Return an immutable snapshot of latency and drop counters.

        Returns:
            HandlerStats; unobserved latency estimates remain None.
        """
        return replace(
            self._dispatcher.stats(),
            dropped_traffic_lines=self._traffic.dropped_traffic_lines,
            framing_errors=self._framing_errors,
        )
