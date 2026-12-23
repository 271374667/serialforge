"""Public facade for declaration, discovery and serial command execution."""

from __future__ import annotations

# The public facade keeps lifecycle operations and their documented overloads.
# pylint: disable=too-many-lines
# Lifecycle and frame observation fields are explicitly declared together.
# pylint: disable=too-many-statements
# The facade composes private lifecycle components; explicit field overloads
# are the approved public API, and the retained script application is shared.
# pylint: disable=protected-access,too-many-instance-attributes,too-many-arguments,too-many-boolean-expressions,too-many-locals,global-statement
import math
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import Any, Literal, TypeVar, overload

from serialforge._compat import weak_callback
from serialforge.advanced import (
    ByteRequest,
    ClosePlan,
    CloseReport,
    CommandPriority,
    CommandTicket,
    FramingConfig,
    HandlerStats,
    RuntimeConfig,
)
from serialforge.connection.close_coordinator import CloseCoordinator
from serialforge.connection.command_call import CommandCall
from serialforge.connection.command_registry import CommandRegistry
from serialforge.connection.connect_call import ConnectCall
from serialforge.connection.device_model import DeviceModel
from serialforge.connection.handler_core import (
    HandlerCore,
    normalize_connect_target,
)
from serialforge.connection.scan_call import ScanCall
from serialforge.connection.spec_notifications import SpecNotifications
from serialforge.discovery import enumerate_ports
from serialforge.discovery.device_finder import DeviceFinder
from serialforge.enums import (
    ConnectionState,
    FramingMode,
    MessageCategory,
    ResponseMode,
    ScanMode,
    SendRoute,
    SpecRole,
)
from serialforge.errors import (
    CommandError,
    ConfigError,
    FramingError,
    SerialForgeError,
    _without_tracebacks,
)
from serialforge.message import Message
from serialforge.models import (
    CommandResult,
    CommandSpec,
    DeviceEvent,
    DeviceInfo,
    DeviceProfile,
    LogConfig,
    _freeze_context,
)
from serialforge.qt_core import (
    QCoreApplication,
    QObject,
    Qt,
    QThread,
    Signal,
    Slot,
)
from serialforge.settings import DISCONNECT_WAIT_S
from serialforge.spec import Spec
from serialforge.transport import FrameSplitter

T = TypeVar("T")
_ModelT = TypeVar("_ModelT", bound=DeviceModel)
_CORE_APPLICATION: QCoreApplication | None = None
_EMPTY: Mapping[str, object] = MappingProxyType({})


class SerialForge(QObject):
    """Own one device and expose blocking and asynchronous command APIs.

    Create on the Qt application's main thread. application="core" creates a
    retained QCoreApplication for scripts; callers still own its event loop.
    Register DeviceModel objects, assemble their declarations, then connect.
    scan_sync/connect_sync/send_sync block their caller and may run
    in an application worker; scan_async/connect_async return call handles
    with main-thread callbacks. received/raw_sent and done callbacks are
    queued on the main thread. Only QtCore is imported.

    Attributes:
        received: Message with nonempty raw_data, using complete LINE reads.
        raw_sent: Exact bytes accepted by the serial backend, including probes.
        connection_state_changed: New ConnectionState on the main thread.
    """

    received = Signal(object)
    raw_sent = Signal(bytes)
    frames_received = Signal(object)
    connection_state_changed = Signal(object)
    _dispatch_requested = Signal(object)

    def __init__(
        self,
        *,
        runtime: RuntimeConfig | None = None,
        log: LogConfig | None = None,
        allow_raw_text: bool = True,
        application: Literal["existing", "core"] = "existing",
    ) -> None:
        """Create a disconnected facade without opening serial resources."""
        global _CORE_APPLICATION
        if application not in ("existing", "core"):
            raise ConfigError("application must be existing or core")
        app = QCoreApplication.instance()
        if app is None and application == "core":
            if threading.current_thread() is not threading.main_thread():
                raise ConfigError(
                    "create QCoreApplication on the Python main thread"
                )
            _CORE_APPLICATION = QCoreApplication([])
            app = _CORE_APPLICATION
        if app is None:
            raise ConfigError(
                "create QApplication or QCoreApplication before SerialForge"
            )
        if QThread.currentThread() != app.thread():
            raise ConfigError(
                "create SerialForge on the Qt application main thread"
            )
        super().__init__()
        self._core: HandlerCore | None = None
        self._registry: CommandRegistry = CommandRegistry()
        self._profile: DeviceProfile | None = None
        self._log: LogConfig = log or LogConfig()
        self._allow_raw_text: bool = allow_raw_text
        self._lock: threading.RLock = threading.RLock()
        self._spec_notifications: SpecNotifications = SpecNotifications(
            self._dispatch
        )
        self._receive_framing: FramingConfig = FramingConfig()
        self._probe_framings: dict[int, FramingConfig] = {}
        self._receive_splitters: dict[int, FrameSplitter] = {}
        self._calls: dict[str, CommandCall[Any]] = {}
        self._finder: DeviceFinder | None = None
        self._scanning: bool = False
        self._connecting: bool = False
        self._connect_owner: threading.Thread | None = None
        self._connect_cancel: threading.Event = threading.Event()
        self._submitting: int = 0
        self._scan_done: threading.Event = threading.Event()
        self._scan_done.set()
        self._async_scan: ScanCall | None = None
        self._async_scan_active: bool = False
        self._async_thread: threading.Thread | None = None
        self._async_connect: ConnectCall | None = None
        self._async_connect_active: bool = False
        self._async_connect_thread: threading.Thread | None = None
        self._callback_calls: weakref.WeakSet[CommandCall[Any]] = (
            weakref.WeakSet()
        )
        self._errors: deque[Exception] = deque()
        self._dropped_errors: int = 0
        self._frames: deque[bytes] = deque()
        self._frames_pending: bool = False
        self._frame_generation: int = 0
        self._dropped_frames: int = 0
        self._pending_received: deque[Message[Any]] = deque()
        self._received_pending: bool = False
        self._pending_events: deque[Message[Any]] = deque()
        self._events_pending: bool = False
        self._message_generation: int = 0
        self._dropped_received: int = 0
        self._dropped_spec_events: int = 0
        self._closing: bool = False
        self._close_coordinator: CloseCoordinator | None = None
        self._probe_resources: list[threading.Event] = []
        self._dispatch_requested.connect(
            self._run_dispatch, Qt.ConnectionType.QueuedConnection
        )
        app.aboutToQuit.connect(weak_callback(self.disconnect))
        self._models: dict[str, DeviceModel] = {}
        self._model_name: str | None = None
        if runtime is not None and not isinstance(runtime, RuntimeConfig):
            raise ConfigError("runtime must be RuntimeConfig")
        self._runtime: RuntimeConfig = runtime or RuntimeConfig()

    @Slot(object)
    def _run_dispatch(self, action: Callable[[], None]) -> None:
        """Invoke queued work using QObject affinity rather than closure
        affinity.
        """
        action()

    def _dispatch(self, action: Callable[[], None]) -> None:
        """Always queue public delivery, including main-thread submissions."""
        self._dispatch_requested.emit(action)

    def _publish(self, message: Message[Any]) -> None:
        """Publish only messages carrying nonempty original receive bytes."""
        if not message.raw_data:
            return
        with self._lock:
            runtime = (
                self._profile.runtime
                if self._profile is not None
                else self._runtime
            )
            assert isinstance(runtime, RuntimeConfig)
            if len(self._pending_received) >= runtime.event_queue_high_water:
                self._pending_received.popleft()
                self._dropped_received += 1
            self._pending_received.append(message)
            if self._received_pending:
                return
            self._received_pending = True
            generation = self._message_generation
        self._dispatch(lambda: self._deliver_received(generation))

    def _deliver_received(self, generation: int) -> None:
        """Emit one bounded batch of raw receive messages on the main thread."""
        with self._lock:
            if generation != self._message_generation:
                return
            messages = tuple(self._pending_received)
            self._pending_received.clear()
            self._received_pending = False
        for message in messages:
            self.received.emit(message)

    def _queue_spec_message(self, message: Message[Any]) -> None:
        """Retain declaration notifications in a bounded delivery batch."""
        with self._lock:
            runtime = (
                self._profile.runtime
                if self._profile is not None
                else self._runtime
            )
            assert isinstance(runtime, RuntimeConfig)
            if len(self._pending_events) >= runtime.event_queue_high_water:
                self._pending_events.popleft()
                self._dropped_spec_events += 1
            self._pending_events.append(message)
            if self._events_pending:
                return
            self._events_pending = True
            generation = self._message_generation
        self._dispatch(lambda: self._deliver_spec_events(generation))

    def _deliver_spec_events(self, generation: int) -> None:
        """Deliver queued declaration notifications on the main thread."""
        with self._lock:
            if generation != self._message_generation:
                return
            messages = tuple(self._pending_events)
            self._pending_events.clear()
            self._events_pending = False
        for message in messages:
            notification = self._spec_notifications.prepare(message)
            if notification is not None:
                notification()

    def _on_result(self, result: CommandResult) -> None:
        """Release completed calls and apply the common receive filter."""
        with self._lock:
            call = self._calls.pop(result.request_id or "", None)
        if call is not None:
            message = call._result
            assert message is not None
        else:
            message = Message(
                MessageCategory.COMMAND_RESULT,
                time.monotonic(),
                data=result.data,
                spec=result.spec,
                request_id=result.request_id or "",
                context=result.context,
                status=result.status,
                route=result.route,
                params=result.params,
                sent=result.sent,
                raw_frames=tuple(
                    frame if isinstance(frame, bytes) else frame.encode()
                    for frame in result.raw_frames
                ),
                elapsed_s=result.elapsed_s,
                error_message=result.error_message or "",
                completion_reason=result.completion_reason,
                complete=result.complete,
            )
        if call is None:
            self._queue_spec_message(message)
        self._publish(message)

    def _on_event(self, event: DeviceEvent) -> None:
        """Normalize push, stream and unknown frames into one message model."""
        category = (
            MessageCategory.STREAM_FRAME
            if event.request_id
            else MessageCategory.DEVICE_EVENT
            if event.spec is not None
            else MessageCategory.UNKNOWN_FRAME
        )
        message = Message(
            category,
            event.timestamp,
            data=event.data,
            spec=event.spec,
            request_id=event.request_id or "",
            raw_frames=(
                event.raw_frame
                if isinstance(event.raw_frame, bytes)
                else event.raw_frame.encode(),
            ),
            context=event.context,
        )
        self._queue_spec_message(message)
        self._publish(message)

    def _on_response(
        self,
        observation: tuple[
            CommandTicket, bytes, Any, float, Mapping[str, object]
        ],
    ) -> None:
        """Apply the common receive filter to matched response observations."""
        ticket, frame, data, timestamp, params = observation
        assert ticket.spec is None or isinstance(ticket.spec, CommandSpec)
        self._publish(
            Message(
                MessageCategory.RESPONSE_FRAME,
                timestamp,
                data=data,
                spec=ticket.spec,
                request_id=ticket.request_id,
                raw_frames=(frame,),
                params=params,
                context=ticket.context
                if isinstance(ticket, CommandCall)
                else {},
                route=ticket.route,
            )
        )

    def _on_probe_profile(self, profile: DeviceProfile) -> None:
        """Isolate framing and fragments by probe worker and attempted model."""
        with self._lock:
            source = threading.get_ident()
            self._receive_splitters.pop(source, None)
            self._probe_framings[source] = profile.framing or FramingConfig(
                terminator=profile.terminator.encode(profile.encoding)
            )

    def _track_probe_resource(self, released: threading.Event) -> None:
        """Keep late probe leases visible to bounded close orchestration."""
        with self._lock:
            self._probe_resources = [
                event for event in self._probe_resources if not event.is_set()
            ]
            self._probe_resources.append(released)

    def _on_raw_receive(self, data: bytes) -> None:
        """Join LINE reads before delivery, retaining the receive terminator.

        Other framing modes keep nonempty read chunks. Separate splitters
        prevent parallel probe threads from mixing their partial lines.
        """
        if not data:
            return
        with self._lock:
            framing = self._probe_framings.get(
                threading.get_ident(), self._receive_framing
            )
            if framing.mode is FramingMode.LINE and framing.factory is None:
                source = threading.get_ident()
                splitter = self._receive_splitters.get(source)
                if splitter is None:
                    splitter = FrameSplitter(framing)
                    self._receive_splitters[source] = splitter
                try:
                    frames = splitter.feed(data)
                except FramingError as error:
                    self._receive_splitters.pop(source, None)
                    self._on_error(error)
                    return
                chunks = [
                    frame + framing.terminator for frame in frames if frame
                ]
            else:
                chunks = [data]
            for chunk in chunks:
                self._publish(
                    Message(
                        MessageCategory.RAW_RECEIVE,
                        time.monotonic(),
                        raw_data=chunk,
                    )
                )

    def _on_connection_state_changed(self, state: ConnectionState) -> None:
        """Clear partial lines when changing serial sessions and queue state."""
        self._spec_notifications.connection_changed(state)
        with self._lock:
            if state is not ConnectionState.CONNECTED:
                self._receive_splitters.clear()
                self._frames.clear()
                self._frame_generation += 1
                self._frames_pending = False
                self._pending_received.clear()
                self._received_pending = False
                self._pending_events.clear()
                self._events_pending = False
                self._message_generation += 1
        self._dispatch(lambda: self.connection_state_changed.emit(state))

    def _on_frame(self, frame: bytes) -> None:
        """Queue bounded complete-frame observation independently of routing."""
        with self._lock:
            if self._closing:
                return
            runtime = (
                self._profile.runtime
                if self._profile is not None
                else self._runtime
            )
            assert isinstance(runtime, RuntimeConfig)
            limit = runtime.event_queue_high_water
            if len(self._frames) >= limit:
                self._frames.popleft()
                self._dropped_frames += 1
            self._frames.append(frame)
            if self._frames_pending:
                return
            self._frames_pending = True
            generation = self._frame_generation
        self._dispatch(lambda: self._deliver_frames(generation))

    def _deliver_frames(self, generation: int) -> None:
        """Deliver each retained bytes frame once on the Qt main thread."""
        with self._lock:
            if generation != self._frame_generation:
                return
            frames = tuple(self._frames)
            self._frames.clear()
            self._frames_pending = False
        if frames:
            self.frames_received.emit(frames)

    def _on_raw_sent(self, data: bytes) -> None:
        """Queue bytes actually accepted by the backend."""
        with self._lock:
            if self._scanning or self.state is ConnectionState.PROBING:
                # One probe thread may try multiple ports or baudrates.
                self._receive_splitters.pop(threading.get_ident(), None)
        self._dispatch(lambda: self.raw_sent.emit(data))

    def _on_error(self, error: Exception) -> None:
        """Retain unowned background errors for explicit caller-side raising."""
        with self._lock:
            if self._connecting:
                return  # connect raises its own startup failure.
            if len(self._errors) == 128:
                self._errors.popleft()
                self._dropped_errors += 1
            self._errors.append(_without_tracebacks(error))

    @property
    def state(self) -> ConnectionState:
        """Return current connection state without processing Qt events."""
        return self._core.state if self._core else ConnectionState.DISCONNECTED

    def _require_idle(self) -> None:
        """Guard model edits against in-flight lifecycle and command work."""
        if QThread.currentThread() != self.thread():
            raise ConfigError("modify devices on the Qt main thread")
        with self._lock:
            if (
                self._scanning
                or self._connecting
                or self._async_scan_active
                or self._async_connect_active
                or any(not call.done for call in self._calls.values())
                or self._submitting
                or self.state
                in (ConnectionState.CONNECTING, ConnectionState.RECONNECTING)
            ):
                raise ConfigError("device changes require an idle facade")

    @overload
    def add_device(self, model: _ModelT, /) -> _ModelT: ...

    @overload
    def add_device(self, name: str, /, **fields: Any) -> DeviceModel: ...

    @overload
    def add_device(self, /, *, name: str, **fields: Any) -> DeviceModel: ...

    def add_device(
        self,
        model: DeviceModel | str | None = None,
        /,
        *,
        name: str | None = None,
        **fields: Any,
    ) -> DeviceModel:
        """Register a model, or construct it once from name and fields.

        A registered model is returned as the same object, so a DeviceModel
        subclass keeps its concrete type without a caller-side cast.
        """
        self._require_idle()
        if name is not None:
            if model is not None:
                raise ConfigError("provide a model or name, not both")
            model = name
        if isinstance(model, str):
            model = DeviceModel(model, **fields)
        elif not isinstance(model, DeviceModel) or fields:
            raise ConfigError(
                "add_device accepts a model or a name with fields"
            )
        with self._lock:
            if model.name in self._models:
                raise ConfigError(f"duplicate device model: {model.name!r}")
            self._models[model.name] = model
            model._guards.append(self._require_idle)
        return model

    def remove_device(self, name: str) -> None:
        """Unregister an idle, inactive model without unsealing the object."""
        self._require_idle()
        with self._lock:
            model = self._models.get(name)
            if model is None:
                raise ConfigError(f"unknown device model: {name!r}")
            if self._model_name == name:
                raise ConfigError("cannot remove the active device model")
            del self._models[name]
            model._guards.remove(self._require_idle)

    def devices(self) -> tuple[DeviceModel, ...]:
        """Return registered models in registration order."""
        with self._lock:
            return tuple(self._models.values())

    @property
    def model_name(self) -> str | None:
        """Return the last activated model, including after disconnect."""
        return self._model_name

    def _select_models(self, name: str | None) -> tuple[DeviceModel, ...]:
        """Resolve a scan selection before performing any serial I/O."""
        if not self._models:
            raise ConfigError("add_device before scan/connect")
        if name is None:
            return tuple(self._models.values())
        if not isinstance(name, str) or name not in self._models:
            raise ConfigError(f"unknown device model: {name!r}")
        return (self._models[name],)

    def _activate_model(self, model: DeviceModel) -> None:
        """Install this model's registry, profile and initialization."""
        previous = self._core
        if previous is not None:
            previous.disconnect()
        with self._lock:
            model._seal()
            profile = model.profile
            candidate = CommandRegistry(profile.terminator)
            candidate.register(*model.commands, *model.events)
            receive_framing = profile.framing or FramingConfig(
                terminator=profile.terminator.encode(profile.encoding)
            )
            core = HandlerCore(
                profile, log=self._log, allow_raw_text=self._allow_raw_text
            )
            core._startup_cancel = self._connect_cancel
            core._registry = candidate
            core._dispatcher._registry = candidate
            for obj in (core._dispatcher, core._traffic, core):
                obj.moveToThread(self.thread())
            direct = Qt.ConnectionType.DirectConnection
            core.command_finished.connect(self._on_result, direct)
            core.event_received.connect(self._on_event, direct)
            core.raw_received.connect(self._on_raw_receive, direct)
            core.raw_sent.connect(self._on_raw_sent, direct)
            core.frame_received.connect(self._on_frame, direct)
            core.error_occurred.connect(self._on_error, direct)
            core._dispatcher.response_frame.connect(self._on_response, direct)
            core.connection_state_changed.connect(
                self._on_connection_state_changed,
                direct,
            )
            if self._core is not None:
                for signal, receiver in (
                    (self._core.command_finished, self._on_result),
                    (self._core.event_received, self._on_event),
                    (self._core.raw_received, self._on_raw_receive),
                    (self._core.raw_sent, self._on_raw_sent),
                    (self._core.frame_received, self._on_frame),
                    (self._core.error_occurred, self._on_error),
                    (
                        self._core._dispatcher.response_frame,
                        self._on_response,
                    ),
                    (
                        self._core.connection_state_changed,
                        self._on_connection_state_changed,
                    ),
                ):
                    try:
                        signal.disconnect(receiver)
                    except (RuntimeError, TypeError):
                        pass
                self._core.release()
                self._core.deleteLater()
            core.set_init_sequence(list(model.init_sequence))
            self._model_name = model.name
            self._profile = profile
            self._registry = candidate
            self._core = core
            self._receive_framing = receive_framing
            self._receive_splitters.clear()

    def scan_async(
        self,
        *,
        mode: ScanMode = ScanMode.ALL,
        port: str = "",
        model: str | None = None,
    ) -> ScanCall:
        """Start a scan in a worker thread and return its call handle.

        The worker first disconnects the current session, exactly like
        scan_sync, so a connected facade can be rescanned directly.
        add_done_callback closures receive the discovered list[DeviceInfo] on
        the Qt main thread, so the caller never blocks. Failures never run a
        success closure and are raised by result(). There is no extra delivery
        deadline; the scan's own probe budget bounds it. cancel() requests
        cancellation and suppresses callbacks; result() then returns the
        matches completed so far.
        """
        with self._lock:
            if (
                self._scanning
                or self._connecting
                or self._async_scan_active
                or self._async_connect_active
            ):
                raise ConfigError("scan or connection is already active")
            self._select_models(model)
            call = ScanCall(dispatch=self._dispatch, cancel=self.cancel_scan)
            self._async_scan = call
            self._async_scan_active = True

            def run_scan() -> None:
                error: Exception | None = None
                devices: list[DeviceInfo] = []
                try:
                    devices = self._scan_request(
                        mode,
                        port,
                        model,
                        cancel_event=call._cancel_event,
                    )
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    error = (
                        exc
                        if isinstance(exc, Exception)
                        else RuntimeError(str(exc))
                    )
                # Release the facade before callbacks are queued so a closure
                # may start the next operation (connect/scan) directly.
                with self._lock:
                    self._async_scan_active = False
                try:
                    if error is not None:
                        call._fail(error)
                    else:
                        call._complete(devices)
                finally:
                    with self._lock:
                        if self._async_scan is call:
                            self._async_scan = None
                            self._async_thread = None

            thread = threading.Thread(
                target=run_scan,
                name="serialforge-scan",
                daemon=False,
            )
            self._async_thread = thread
        try:
            thread.start()
        except BaseException:
            with self._lock:
                self._async_scan = None
                self._async_scan_active = False
                self._async_thread = None
            raise
        return call

    def scan_sync(
        self,
        *,
        mode: ScanMode = ScanMode.ALL,
        port: str = "",
        model: str | None = None,
    ) -> list[DeviceInfo]:
        """Disconnect, seal selected models, then scan for devices.

        Returns discovered devices and never connects them automatically.
        Ports and rates that cannot be opened, written or responded are
        skipped, so no match returns an empty list instead of raising; only
        invalid configuration or concurrent misuse raises. Use scan_async
        for a main-thread callback instead of blocking. Raw probe traffic
        uses the same two observation signals; TX bytes do not identify
        concurrent ports.
        """
        return self._scan_request(mode, port, model)

    def _scan_request(
        self,
        mode: ScanMode,
        port: str,
        model: str | None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[DeviceInfo]:
        """Run one blocking scan after reserving the facade lifecycle."""
        async_worker = threading.current_thread() is self._async_thread
        with self._lock:
            self._prepare_reopen()
            if (
                self._scanning
                or self._connecting
                or (self._async_scan_active and not async_worker)
                or self._async_connect_active
            ):
                raise ConfigError("scan or connection is already active")
            # Reserve lifecycle changes while stopping outside the facade lock.
            self._connecting = True
        if cancel_event is not None and cancel_event.is_set():
            with self._lock:
                self._connecting = False
            return []
        try:
            self.disconnect()
        except BaseException:
            with self._lock:
                self._connecting = False
            raise
        with self._lock:
            self._connecting = False
            models = self._select_models(model)
            for candidate_model in models:
                candidate_model._seal()
            if (
                self._scanning
                or self._connecting
                or (self._async_scan_active and not async_worker)
                or self._async_connect_active
                or self.state
                not in (ConnectionState.DISCONNECTED, ConnectionState.FAILED)
            ):
                raise ConfigError("scan requires a disconnected idle facade")
            self._scanning = True
            self._scan_done.clear()
        try:
            return self._discover_models(models, mode, port, cancel_event)
        finally:
            with self._lock:
                self._scanning = False

    def _discover_models(
        self,
        models: tuple[DeviceModel, ...],
        mode: ScanMode,
        port: str,
        cancel_event: threading.Event | None,
    ) -> list[DeviceInfo]:
        """Share bounded discovery between explicit scans and connections."""
        finder: DeviceFinder | None = None
        try:
            with self._lock:
                finder = DeviceFinder(
                    models={item.name: item.profile for item in models},
                    runtime=self._runtime,
                )
                finder._preserve_cancel = True
                finder._raw_received = self._on_raw_receive
                finder._profile_started = self._on_probe_profile
                finder._raw_sent = self._on_raw_sent
                finder._resource_started = self._track_probe_resource
                self._finder = finder
                self._receive_splitters.clear()
                self._scan_done.clear()
            if cancel_event is not None and cancel_event.is_set():
                finder.cancel()
            return finder.find(mode, port=port or None)
        finally:
            with self._lock:
                self._receive_splitters.clear()
                self._probe_framings.clear()
                self._finder = None
                self._scan_done.set()

    def cancel_scan(self) -> None:
        """Request cancellation from any thread; scan joins before returning."""
        with self._lock:
            if self._finder is not None:
                self._finder.cancel()

    def list_devices(self) -> list[DeviceInfo]:
        """Return every available serial port as an unprobed DeviceInfo.

        Enumeration reads backend descriptors without opening ports,
        probing baudrates or applying the configured VID/PID filter, so
        it works before add_device and never conflicts with an active
        scan or connection. Port names change between sessions and
        replugs; never hard-code them. Pick a DeviceInfo from this list
        (or from scan_sync/scan_async, which also probes baudrates) and
        pass it to connect_sync/connect_async.

        Returns:
            One DeviceInfo per available port, excluding ports owned by
            an active connection. DeviceInfo from this list carries no
            baudrate or model; connecting first probes that port to identify
            a registered model and its working baudrate.
        """
        return enumerate_ports()

    def connect_sync(
        self,
        target: DeviceInfo | list[DeviceInfo] | None = None,
        *,
        model: str | None = None,
    ) -> None:
        """Close the previous session, then block until the target is ready.

        Even the same target starts a fresh connection and initialization.
        Pending calls and callbacks are cancelled before opening the target.
        Use connect_async for a main-thread callback instead of blocking.

        Args:
            target: A tagged DeviceInfo opens using its model and baudrate;
                untagged devices are probed first. A nonempty list keeps its
                first entry; None or an empty list discovers automatically.
            model: Restrict automatic discovery to one registered model;
                cannot be combined with an explicit target.
        """
        if target is not None and model is not None:
            raise ConfigError("model and target are mutually exclusive")
        self._connect_request(normalize_connect_target(target), model=model)

    def connect_async(
        self,
        target: DeviceInfo | list[DeviceInfo] | None = None,
        *,
        model: str | None = None,
    ) -> ConnectCall:
        """Start a connection in a worker thread and return its call handle.

        The worker first disconnects the current session, exactly like
        connect_sync. add_done_callback closures receive the connected
        DeviceInfo on the Qt main thread, so the caller never blocks. Failures
        never run a success closure and are raised by result(). cancel()
        stops a pending attempt and suppresses callbacks.

        Args:
            target: Same semantics as connect_sync: DeviceInfo opens
                directly, a non-empty list keeps its first entry, and
                None or an empty list discovers automatically.
        """
        resolved = normalize_connect_target(target)
        if target is not None and model is not None:
            raise ConfigError("model and target are mutually exclusive")
        with self._lock:
            self._select_models(model)
            if (
                self._scanning
                or self._connecting
                or self._async_scan_active
                or self._async_connect_active
            ):
                raise ConfigError("scan or connection is already active")
            call = ConnectCall(
                dispatch=self._dispatch,
                cancel=self._cancel_pending_connect,
            )
            self._async_connect = call
            self._async_connect_active = True

            def run_connect() -> None:
                error: Exception | None = None
                device: DeviceInfo | None = None
                try:
                    device = self._connect_request(
                        resolved,
                        model=model,
                        cancel_event=call._cancel_event,
                    )
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    error = (
                        exc
                        if isinstance(exc, Exception)
                        else RuntimeError(str(exc))
                    )
                # Release the facade before callbacks are queued so a closure
                # may start the next operation directly.
                with self._lock:
                    self._async_connect_active = False
                try:
                    if error is not None:
                        call._fail(error)
                    elif device is not None:
                        call._complete(device)
                finally:
                    with self._lock:
                        if self._async_connect is call:
                            self._async_connect = None
                            self._async_connect_thread = None

            thread = threading.Thread(
                target=run_connect,
                name="serialforge-connect",
                daemon=False,
            )
            self._async_connect_thread = thread
        try:
            thread.start()
        except BaseException:
            with self._lock:
                self._async_connect = None
                self._async_connect_active = False
                self._async_connect_thread = None
            raise
        return call

    def _connect_request(
        self,
        target: DeviceInfo | None,
        *,
        model: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DeviceInfo:
        """Run one blocking connection after reserving the facade lifecycle."""
        # Direct, discovered and cancelled targets share this lifecycle guard.
        # pylint: disable=too-many-branches
        async_worker = threading.current_thread() is self._async_connect_thread
        with self._lock:
            self._prepare_reopen()
            models = self._select_models(model)
            if target is not None and model is not None:
                raise ConfigError("model and target are mutually exclusive")
            if (
                self._scanning
                or self._connecting
                or self._async_scan_active
                or (self._async_connect_active and not async_worker)
            ):
                raise ConfigError("scan or connection is already active")
            if (
                target is not None
                and target.model_name is not None
                and target.model_name not in self._models
            ):
                raise ConfigError("target model is not registered")
            self._connecting = True
            self._connect_owner = threading.current_thread()
            self._connect_cancel = (
                cancel_event if cancel_event is not None else threading.Event()
            )
        try:
            self.disconnect()
            if self._connect_cancel.is_set():
                raise SerialForgeError("connection attempt was cancelled")
            with self._lock:
                if target is not None and target.model_name is not None:
                    selected = self._models[target.model_name]
                    selected._seal()
                else:
                    for candidate in models:
                        candidate._seal()
                    selected = None
            if selected is None:
                found = self._discover_models(
                    models,
                    ScanMode.FIRST_MATCH,
                    target.port if target is not None else "",
                    self._connect_cancel,
                )
                if not found:
                    raise SerialForgeError("no matching device found")
                target = found[0]
                assert target.model_name is not None
                selected = self._models[target.model_name]
            if self._connect_cancel.is_set():
                raise SerialForgeError("connection attempt was cancelled")
            self._activate_model(selected)
            core = self._require_core()
            core.connect(target)
        finally:
            with self._lock:
                self._connecting = False
                self._connect_owner = None
        device = getattr(core._worker, "_device", None)
        if isinstance(device, DeviceInfo):
            return device
        if isinstance(target, DeviceInfo):
            return target
        raise SerialForgeError("connection completed without a device")

    def _cancel_pending_connect(self) -> None:
        """Stop a pending connection attempt from another thread."""
        self._spec_notifications.invalidate()
        self._connect_cancel.set()
        self.cancel_scan()
        core = self._core
        if core is not None:
            core.disconnect()

        # ty: ignore[invalid-method-override, missing-override-decorator]

    def disconnect(self) -> None:
        """Cancel scans and commands and join serial workers; safely
        repeatable.
        """
        self._spec_notifications.invalidate()
        current = threading.current_thread()
        with self._lock:
            if (
                self._connecting
                and self._connect_owner is not None
                and current is not self._connect_owner
            ):
                self._connect_cancel.set()
            scan_call = self._async_scan
            connect_call = self._async_connect
        self.cancel_scan()
        if not self._scan_done.wait(DISCONNECT_WAIT_S):
            raise SerialForgeError("device scan did not stop")
        if current is not self._async_thread and scan_call is not None:
            scan_call.cancel()
            if not scan_call._done_event.wait(DISCONNECT_WAIT_S):
                raise SerialForgeError("asynchronous scan did not stop")
        if (
            connect_call is not None
            and current is not self._async_connect_thread
        ):
            connect_call.cancel()
        with self._lock:
            calls = tuple(self._callback_calls)
        for call in calls:
            call.cancel()
        core = self._core
        if core is not None:
            core.disconnect()
        if (
            connect_call is not None
            and current is not self._async_connect_thread
        ):
            if not connect_call._done_event.wait(DISCONNECT_WAIT_S):
                raise SerialForgeError("asynchronous connect did not stop")
        with self._lock:
            self._receive_splitters.clear()

    def _require_core(self) -> HandlerCore:
        """Reject operations that require an unset profile."""
        if self._core is None:
            raise ConfigError("connect a device model before this operation")
        return self._core

    def _prepare_reopen(self) -> None:
        """Permit explicit new sessions only after verified resource release."""
        coordinator = self._close_coordinator
        if coordinator is not None:
            if (
                not coordinator.call.done
                or not coordinator.call.terminal_result().data[0].released
            ):
                raise ConfigError("close has not confirmed resource release")
            self._close_coordinator = None
            self._closing = False

    def close_async(
        self, plan: ClosePlan | None = None
    ) -> CommandCall[CloseReport]:
        """Refuse new work immediately and close in the background.

        Cleanup runs on the existing I/O worker after cancelling business.
        Repeated calls share a pending/successfully released close. Poll done
        and result/terminal_result for failures and expired success callbacks.
        """
        plan = plan or ClosePlan()
        if not isinstance(plan, ClosePlan):
            raise ConfigError("plan must be ClosePlan")
        with self._lock:
            previous = self._close_coordinator
            if previous is not None and (
                not previous.call.done
                or previous.call.terminal_result().data[0].released
            ):
                return previous.call
            self._closing = True
            self._connect_cancel.set()
            self._frames.clear()
            self._frame_generation += 1
            self._frames_pending = False
            self._pending_received.clear()
            self._received_pending = False
            self._pending_events.clear()
            self._events_pending = False
            self._message_generation += 1
            self._spec_notifications.invalidate()
            calls = tuple(self._callback_calls)
            core = self._core
            coordinator = CloseCoordinator(self, plan)
            self._close_coordinator = coordinator
        if core is not None:
            core._dispatcher.begin_close()
        for call in calls:
            call.cancel()
        scan_call = self._async_scan
        if scan_call is not None:
            scan_call.cancel()
        self.cancel_scan()
        coordinator.start()
        return coordinator.call

    def close_sync(self, plan: ClosePlan | None = None) -> Message[CloseReport]:
        """Wait for bounded shutdown; GUI code should use close_async."""
        call = self.close_async(plan)
        remaining = max(0.0, call.deadline - time.monotonic())
        call._done_event.wait(remaining + 1.0)
        return call.result()

    @overload
    def send_async(
        self,
        target: ByteRequest[T],
        /,
        *,
        timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> CommandCall[T]: ...

    @overload
    def send_async(
        self,
        target: Spec[T],
        /,
        *,
        timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> CommandCall[T]: ...

    @overload
    def send_async(
        self,
        target: CommandSpec | str | bytes | ByteRequest[Any],
        /,
        *,
        timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> CommandCall[Any]: ...

    def send_async(
        self,
        target: CommandSpec | str | bytes | ByteRequest[Any],
        /,
        *,
        timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> CommandCall[Any]:
        """Submit without waiting; the deadline includes queue and UI delivery.

        Pass wire placeholders in params and application metadata in context.
        The returned handle accepts add_done_callback(callback) closures taking
        one Message. Failures are retained and raised by handle.result().
        """
        if (
            type(timeout_s) not in (int, float)
            or not math.isfinite(timeout_s)
            or timeout_s <= 0
        ):
            raise CommandError("timeout_s must be finite positive seconds")
        if not isinstance(priority, CommandPriority):
            raise CommandError("priority must be CommandPriority")
        if isinstance(target, Spec) and target.role is SpecRole.EVENT:
            raise CommandError("cannot send an event declaration")
        if not isinstance(params, Mapping) or not isinstance(context, Mapping):
            raise CommandError("params and context must be mappings")
        deadline = time.monotonic() + timeout_s
        snapshot = _freeze_context(context)
        with self._lock:
            if self._closing:
                raise CommandError(
                    "serial session is closing; connect again before sending"
                )
            core = self._require_core()
            self._submitting += 1

        def factory(
            request_id: str, spec: CommandSpec | None, route: SendRoute
        ) -> CommandCall[Any]:
            call = CommandCall(
                request_id,
                spec,
                route,
                context=snapshot,
                timeout_s=timeout_s,
                deadline=deadline,
                dispatch=self._dispatch,
                cancel=core._dispatcher.cancel_ticket,
                _prepare_notification=self._spec_notifications.prepare,
            )
            with self._lock:
                self._calls[request_id] = call
                self._callback_calls.add(call)
            return call

        try:
            ticket = core._dispatcher.submit(
                target,
                priority=priority,
                allow_raw_text=self._allow_raw_text,
                _params=dict(params),
                _context=snapshot,
                _ticket_factory=factory,
            )
        finally:
            with self._lock:
                self._submitting -= 1
        assert isinstance(ticket, CommandCall)
        ticket._start_timer()
        return ticket

    @overload
    def send_sync(
        self,
        target: ByteRequest[T],
        /,
        *,
        wait_timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> Message[T]: ...

    @overload
    def send_sync(
        self,
        target: Spec[T],
        /,
        *,
        wait_timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> Message[T]: ...

    @overload
    def send_sync(
        self,
        target: CommandSpec | str | bytes | ByteRequest[Any],
        /,
        *,
        wait_timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> Message[Any]: ...

    def send_sync(
        self,
        target: CommandSpec | str | bytes | ByteRequest[Any],
        /,
        *,
        wait_timeout_s: float = 3.0,
        priority: CommandPriority = CommandPriority.NORMAL,
        params: Mapping[str, object] = _EMPTY,
        context: Mapping[str, object] = _EMPTY,
    ) -> Message[Any]:
        """Block for the shared result; execution failures raise typed errors.

        STREAM is rejected before submission. Calling in the main thread blocks
        the UI; use an application worker when a GUI must remain responsive.
        """
        core = self._require_core()
        if core._worker is not None and (
            QThread.currentThread() == core._worker
            or QThread.currentThread() == core._worker._reader
        ):
            raise CommandError(
                "send_sync cannot run on a private serial I/O thread"
            )
        resolved = (
            target
            if isinstance(target, CommandSpec)
            else self._registry.resolve_text(target, core._profile.terminator)
            if isinstance(target, str)
            else None
        )
        spec = resolved[0] if isinstance(resolved, tuple) else resolved
        if spec is not None and spec.mode is ResponseMode.STREAM:
            raise CommandError("send_sync does not support STREAM")
        call = self.send_async(
            target,
            timeout_s=wait_timeout_s,
            priority=priority,
            params=params,
            context=context,
        )
        if not call._done_event.wait(wait_timeout_s):
            call._expire()
        return call.result()

    def set_log_config(self, config: LogConfig) -> None:
        """Change private logging policy without adding public log signals."""
        self._log = config
        if self._core is not None:
            self._core.set_log_config(config)

    def stats(self) -> HandlerStats:
        """Return immutable transport and dropped-background-error counters."""
        stats = self._core.stats() if self._core else HandlerStats()
        return replace(
            stats,
            dropped_background_errors=self._dropped_errors,
            dropped_frames=self._dropped_frames,
            dropped_events=stats.dropped_events + self._dropped_spec_events,
            dropped_received=self._dropped_received,
        )

    def check_errors(self) -> None:
        """Pop and raise the oldest unowned background error, if any."""
        with self._lock:
            if self._errors:
                raise self._errors.popleft()


__all__ = ["SerialForge"]
