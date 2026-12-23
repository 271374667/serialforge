"""Queue serial commands and associate complete frames with invocations."""

from __future__ import annotations

# Completion is a private ticket hook; public delivery is queued by the facade.
# pylint: disable=protected-access
# Keep the existing single scheduler; queue state and response rules are
# intentionally co-located so cancellation and I/O cannot diverge.
# pylint: disable=too-many-lines,too-many-statements,too-many-return-statements
# pylint: disable=too-many-public-methods
import math
import threading
import time
import uuid
from bisect import insort
from collections import deque
from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

from serialforge.advanced import CommandTicket, HandlerStats, RuntimeConfig
from serialforge.byte_request import ByteRequest
from serialforge.connection.command_registry import CommandRegistry
from serialforge.connection.pending_command import PendingCommand
from serialforge.connection.response_parser import ResponseParser
from serialforge.enums import (
    CommandPriority,
    CommandStatus,
    CompletionReason,
    Correlation,
    MultiCompletion,
    ResponseMode,
    SendRoute,
    TimeoutPolicy,
)
from serialforge.errors import (
    CommandError,
    FramingError,
    RecoverableFramingError,
    _without_tracebacks,
)
from serialforge.models import (
    CommandResult,
    CommandSpec,
    DeviceEvent,
    DeviceProfile,
    _cached_pattern,
    _freeze_context,
)

# pylint: disable=no-name-in-module
from serialforge.qt_core import QObject, Signal
from serialforge.transport import LatencyTracker


# One dispatcher owns the synchronized queue, in-flight state, and deadlines.
# pylint: disable=too-many-instance-attributes,too-many-boolean-expressions
def unavailable_write(data: bytes) -> int:
    """Reject a late write after the dispatcher was released."""
    del data
    raise RuntimeError("serial transport is not connected")


class CommandDispatcher(QObject):
    """Run the M4 command state machine on a transport owner's thread.

    ``submit`` only enqueues and may be called from any thread. The owner calls
    ``pump`` and ``receive_frame`` serially after opening a transport. The
    owner is responsible for byte framing and for continuing to pump timeouts.
    """

    command_finished = Signal(object)
    event_received = Signal(object)
    error_occurred = Signal(object)
    tx_written = Signal(bytes, object, object)
    response_frame = Signal(object)

    def __init__(
        self,
        profile: DeviceProfile,
        registry: CommandRegistry,
        write: Callable[[bytes], int],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind a profile, registry, and single transport write function."""
        super().__init__()
        self._profile: DeviceProfile = profile
        self._registry: CommandRegistry = registry
        self._write: Callable[[bytes], int] = write
        self._clock: Callable[[], float] = clock
        runtime = profile.runtime
        assert isinstance(runtime, RuntimeConfig)
        self._runtime: RuntimeConfig = runtime
        self._queue: list[PendingCommand] = []
        self._inflight: list[PendingCommand] = []
        self._streams: list[PendingCommand] = []
        self._writing_pending: PendingCommand | None = None
        self._sequence: int = 0
        self._connected: bool = False
        self._reconnecting: bool = False
        self._retry_after_reconnect: list[
            tuple[
                CommandSpec,
                Mapping[str, object],
                CommandPriority,
                Mapping[str, object],
            ]
        ] = []
        self._last_write_at: float | None = None
        self._drain_until: float = 0.0
        self._clear_input: Callable[[], None] | None = None
        self._interrupt_write: Callable[[], None] | None = None
        self._latency: LatencyTracker = LatencyTracker()
        self._auto_rto: float = 1.0
        self._events: deque[DeviceEvent] = deque()
        self._last_event_emit_at: float = clock()
        self._dropped_events: int = 0
        self._rejected_commands: int = 0
        self._closing: bool = False
        self._cleanup_mode: bool = False
        self._ready: bool = True
        self._wakeup: Callable[[], None] | None = None
        # A lock keeps the snapshot and queue coherent across caller threads.
        self._lock: threading.RLock = threading.RLock()

    def set_wakeup(self, wake: Callable[[], None] | None) -> None:
        """Register the worker wake callback used for event-driven pumping."""
        self._wakeup = wake

    def release(self) -> None:
        """Break handler/worker references when a handler is discarded."""
        with self._lock:
            self._wakeup = None
            self._clear_input = None
            self._interrupt_write = None
            self._write = unavailable_write

    def _signal_wake(self) -> None:
        """Wake the worker after queue or completion state changed."""
        wake = self._wakeup
        if wake is not None:
            wake()

    def begin_close(self) -> None:
        """Reject business and finish every accepted normal invocation."""
        with self._lock:
            self._closing = True
            self.set_connected(False, user_initiated=True)
        self._signal_wake()

    def begin_cleanup(self) -> None:
        """Permit only the owner's bounded cleanup batch on the same queue."""
        with self._lock:
            self._cleanup_mode = True
            self._connected = True
            self._drain_until = 0
            self._ready = True
        self._signal_wake()

    def set_ready(self, ready: bool) -> None:
        """Reserve the queue for initialization until identity is verified."""
        with self._lock:
            self._ready = ready
        self._signal_wake()

    def set_connected(
        self,
        connected: bool,
        *,
        user_initiated: bool = False,
        reconnecting: bool = False,
    ) -> None:
        """Mark transport availability and finish outstanding work on loss."""
        with self._lock:
            self._connected = connected
            self._reconnecting = reconnecting and not connected
            if not connected:
                # Buffered push/stream frames belong to the ending transport.
                # Clear them under the receive lock before any new session.
                self._events.clear()
                status = (
                    CommandStatus.CANCELLED
                    if user_initiated
                    else CommandStatus.DISCONNECTED
                )
                active = self._queue + self._inflight + self._streams
                if self._writing_pending is not None:
                    active.append(self._writing_pending)
                for pending in tuple(active):
                    if reconnecting:
                        self._remember_retry(pending)
                    self._finish(pending, status)
                if not reconnecting:
                    self._retry_after_reconnect.clear()
                self._drain_until = 0.0
                self._latency.reset()
                self._auto_rto = 1.0
            elif self._retry_after_reconnect:
                retry = tuple(self._retry_after_reconnect)
                self._retry_after_reconnect.clear()
                for spec, params, priority, context in retry:
                    if self._registry.contains(spec):
                        # Placeholder values are intentionally opaque objects;
                        # ``submit`` validates their string rendering.
                        self.submit(
                            spec,
                            priority=priority,
                            _params=params,
                            _context=context,
                        )
        self._signal_wake()

    def set_clear_input(self, clear_input: Callable[[], None]) -> None:
        """Provide the transport's input-buffer drain action."""
        self._clear_input = clear_input

    def set_interrupt_write(self, interrupt: Callable[[], None]) -> None:
        """Provide cancellation of an already submitted driver write."""
        self._interrupt_write = interrupt

    def cancel_ticket(
        self,
        ticket: CommandTicket,
        status: CommandStatus = CommandStatus.CANCELLED,
    ) -> None:
        """Finish one accepted ticket immediately and at most once."""
        interrupt: Callable[[], None] | None = None
        with self._lock:
            active = self._queue + self._inflight + self._streams
            if self._writing_pending is not None:
                active.append(self._writing_pending)
            for pending in active:
                if pending.ticket is ticket:
                    if self._writing_pending is pending:
                        interrupt = self._interrupt_write
                    if (
                        status is CommandStatus.TIMEOUT
                        and pending.started_at is not None
                    ):
                        self.timeout(
                            pending, self._clock(), CompletionReason.DEADLINE
                        )
                    else:
                        self._finish(
                            pending,
                            status,
                            reason=CompletionReason.DEADLINE
                            if status is CommandStatus.TIMEOUT
                            else CompletionReason.NONE,
                        )
                    break
        if interrupt is not None:
            interrupt()
        self._signal_wake()

    # Validation must distinguish spec, matched text, and raw text paths.
    # pylint: disable=too-many-branches
    def submit(
        self,
        target: CommandSpec | str | bytes | ByteRequest[Any],
        *,
        priority: CommandPriority = CommandPriority.NORMAL,
        allow_raw_text: bool = True,
        _ticket_factory: Callable[
            [str, CommandSpec | None, SendRoute], CommandTicket
        ]
        | None = None,
        _params: Mapping[str, object] | None = None,
        _context: Mapping[str, object] = MappingProxyType({}),
        _cleanup: bool = False,
        _internal: bool = False,
        **params: object,
    ) -> CommandTicket:
        """Validate and enqueue a command without performing an I/O write.

        Raises:
            CommandError: If the declaration, text, or parameters are invalid.
        """
        if _params is not None:
            params = dict(_params)
        spec: CommandSpec | None
        route: SendRoute
        actual_params: Mapping[str, object]
        if isinstance(target, CommandSpec):
            if not self._registry.contains(target):
                raise CommandError(
                    f"命令 {target.name!r} 尚未注册，请先调用 handler.register"
                )
            spec = target
            route = SendRoute.SPEC
            actual_params = params
            sent = self.render_request(spec, params)
        elif isinstance(target, (bytes, ByteRequest)):
            if params:
                raise CommandError("bytes cannot receive text params")
            spec = None
            route = SendRoute.RAW
            actual_params = {}
            sent = target.request if isinstance(target, ByteRequest) else target
        elif isinstance(target, str):
            if params:
                raise CommandError("text command cannot also receive params")
            match = self._registry.resolve_text(
                target, self._profile.terminator
            )
            if match is None:
                if not allow_raw_text:
                    raise CommandError(f"unregistered command text: {target!r}")
                spec = None
                route = SendRoute.RAW
                actual_params = {}
                sent = self.render_raw(target)
            else:
                spec, actual_params = match
                route = SendRoute.MATCHED
                sent = self.render_request(spec, actual_params)
        else:
            raise CommandError("send target must be CommandSpec or str")
        if not isinstance(priority, CommandPriority):
            raise CommandError("priority must be CommandPriority")
        now = self._clock()
        ticket = (_ticket_factory or CommandTicket)(
            uuid.uuid4().hex, spec, route
        )
        ticket.context = _freeze_context(_context)
        with self._lock:
            self._sequence += 1
            pending = PendingCommand(
                ticket=ticket,
                spec=spec,
                route=route,
                params=actual_params,
                sent=sent,
                priority=priority,
                sequence=self._sequence,
                queued_at=now,
                byte_request=target
                if isinstance(target, ByteRequest)
                else None,
                internal=_internal,
            )
            if self._closing and not (_cleanup and self._cleanup_mode):
                self._finish(pending, CommandStatus.CANCELLED)
            elif not self._connected and not (
                self._reconnecting and self._runtime.queue_while_reconnecting
            ):
                self._finish(pending, CommandStatus.DISCONNECTED)
            elif self._streams and (
                isinstance(target, ByteRequest)
                or (
                    spec is not None
                    and spec.mode is not ResponseMode.NO_REPLY
                    and spec.correlation is Correlation.EXCLUSIVE
                )
            ):
                self._finish(pending, CommandStatus.BUSY)
            elif len(self._queue) >= self._runtime.queue_limit:
                self._finish(pending, CommandStatus.BUSY)
            else:
                insort(
                    self._queue,
                    pending,
                    key=lambda item: (-item.priority, item.sequence),
                )
        self._signal_wake()
        return ticket

    def render_request(
        self, spec: CommandSpec, params: Mapping[str, object]
    ) -> bytes:
        """Render exactly one safe line from a registered declaration."""
        expected = set(spec.placeholders)
        if set(params) != expected:
            raise CommandError(
                f"request params must be {sorted(expected)}, "
                f"got {sorted(params)}"
            )
        values: dict[str, str] = {}
        for name, value in params.items():
            rendered = str(value)
            CommandRegistry.validate_text(rendered)
            values[name] = rendered
        request = CommandRegistry.normalise(
            spec.request.format_map(values), self._profile.terminator
        )
        CommandRegistry.validate_text(request)
        try:
            return (request + self._profile.terminator).encode(
                self._profile.encoding
            )
        except UnicodeError as exc:
            raise CommandError(
                f"request cannot be encoded as {self._profile.encoding}: {exc}"
            ) from exc

    def render_raw(self, text: str) -> bytes:
        """Retain the caller's text while adding exactly one terminator."""
        request = text.rstrip()
        terminator = self._profile.terminator
        if request.endswith(terminator):
            request = request[: -len(terminator)]
        CommandRegistry.validate_text(request.strip())
        try:
            return (request + terminator).encode(self._profile.encoding)
        except UnicodeError as exc:
            raise CommandError(
                f"command cannot be encoded as {self._profile.encoding}: {exc}"
            ) from exc

    # Queue scheduling and three independent timeout kinds share one clock tick.
    # pylint: disable=too-many-branches
    def pump(self) -> None:
        """Advance timeouts, cancellation, throttled events, and writes."""
        while True:
            with self._lock:
                if self._writing_pending is not None:
                    return
                now = self._clock()
                for pending in tuple(
                    self._queue + self._inflight + self._streams
                ):
                    self._check_pending_expiry(pending, now)
                if self._drain_until and now >= self._drain_until:
                    self._drain_until = 0.0
                    if self._clear_input is not None:
                        self._clear_input()
                interval = self._runtime.stream_emit_interval_ms / 1000
                if now - self._last_event_emit_at >= interval:
                    self.flush_events()
                if not self._connected or not self._queue:
                    return
                if now < self._drain_until:
                    return
                if (
                    self._last_write_at is not None
                    and now - self._last_write_at
                    < self._runtime.min_command_interval_s
                ):
                    return
                pending = next(
                    (
                        item
                        for item in self._queue
                        if self._ready or item.internal
                    ),
                    None,
                )
                if pending is None:
                    return
                spec = pending.spec
                needs_reply = pending.byte_request is not None or (
                    spec is not None and spec.mode is not ResponseMode.NO_REPLY
                )
                if self._inflight and (
                    any(
                        item.byte_request is not None
                        or (
                            item.spec is not None
                            and item.spec.correlation is Correlation.EXCLUSIVE
                        )
                        for item in self._inflight
                    )
                    or (
                        needs_reply
                        and (
                            pending.byte_request is not None
                            or (
                                spec is not None
                                and spec.correlation is Correlation.EXCLUSIVE
                            )
                        )
                    )
                    or pending.route is SendRoute.RAW
                ):
                    return
                self._queue.remove(pending)
                self._writing_pending = pending
            try:
                self.start(pending, now)
            finally:
                with self._lock:
                    self._writing_pending = None
            if (
                needs_reply
                and (
                    pending.byte_request is not None
                    or (
                        spec is not None
                        and spec.correlation is Correlation.EXCLUSIVE
                    )
                )
                and not pending.finished
            ):
                return

    def _check_pending_expiry(
        self, pending: PendingCommand, now: float
    ) -> None:
        """Apply ordered limits under the dispatch lock.

        Explicit MULTI policies use this before matching too: the receive
        thread may beat the polling thread after a response limit expired.
        LEGACY retains its polling-based completion behavior.
        """
        if pending.finished:
            return
        if now >= pending.ticket.deadline:
            self.timeout(pending, now, CompletionReason.DEADLINE)
            return
        if pending.ticket.cancelled:
            self._finish(pending, CommandStatus.CANCELLED)
            return
        request = pending.byte_request
        if request is not None:
            if pending.started_at is None:
                if (
                    request.queue_timeout_s is not None
                    and now - pending.queued_at >= request.queue_timeout_s
                ):
                    self.timeout(pending, now, CompletionReason.QUEUE_TIMEOUT)
                return
            if pending.protocol_started_at is None:
                return
            if now - pending.protocol_started_at >= request.response_timeout_s:
                self.timeout(pending, now, CompletionReason.TOTAL_TIMEOUT)
            elif (
                request.silence_s is not None
                and pending.last_frame_at is not None
                and now - pending.last_frame_at >= request.silence_s
            ):
                if request.count is not None or request.until is not None:
                    self.timeout(pending, now, CompletionReason.IDLE_TIMEOUT)
                else:
                    self._finish(
                        pending, CommandStatus.OK, reason=CompletionReason.IDLE
                    )
            return
        if pending.started_at is None or pending.spec is None:
            return
        spec = pending.spec
        elapsed = now - pending.started_at
        if (
            spec.total_timeout_s is not None
            and 0 < spec.total_timeout_s <= elapsed
        ):
            self.timeout(pending, now, CompletionReason.TOTAL_TIMEOUT)
        elif (
            pending.first_frame_at is None
            and elapsed >= pending.timeout_s
            and spec.mode is not ResponseMode.STREAM
        ):
            self.timeout(pending, now, CompletionReason.FIRST_TIMEOUT)
        elif (
            spec.mode is ResponseMode.MULTI
            and pending.last_frame_at is not None
            and now - pending.last_frame_at >= spec.idle_timeout_s
        ):
            if spec.completion is MultiCompletion.STRICT:
                self.timeout(pending, now, CompletionReason.IDLE_TIMEOUT)
            else:
                self._finish(
                    pending, CommandStatus.OK, reason=CompletionReason.IDLE
                )

    # Route in strict order: in-flight, stream, event, raw multi, unknown.
    # pylint: disable=too-many-branches,too-many-statements,too-many-return-statements
    def receive_frame(self, frame: bytes) -> None:
        """Associate a complete frame and wake any waiting worker."""
        try:
            self.process_frame(frame)
        finally:
            self._signal_wake()

    def process_frame(self, frame: bytes) -> None:
        """Associate a complete frame with an invocation or device event."""
        with self._lock:
            if not self._connected:
                return
            now = self._clock()
            for pending in tuple(self._inflight):
                if pending.byte_request is not None or (
                    pending.spec is not None
                    and pending.spec.completion is not MultiCompletion.LEGACY
                ):
                    self._check_pending_expiry(pending, now)
            if now < self._drain_until:
                return
            for pending in tuple(self._inflight):
                if pending.byte_request is not None and self.receive_bytes(
                    pending, frame, now
                ):
                    return
            text = frame.decode(self._profile.encoding, errors="replace")
            if self._profile.echo and any(
                frame
                == item.sent.removesuffix(
                    self._profile.terminator.encode(self._profile.encoding)
                )
                for item in self._inflight + self._streams
            ):
                return
            for pending in tuple(self._inflight):
                spec = pending.spec
                if pending.byte_request is not None:
                    continue
                assert spec is not None
                if bool(spec.error_pattern) and _cached_pattern(
                    spec.error_pattern
                ).fullmatch(text):
                    pending.raw_frames.append(frame)
                    self._finish(
                        pending, CommandStatus.DEVICE_ERROR, error_message=text
                    )
                    return
                if spec.mode is ResponseMode.MULTI and bool(spec.until):
                    if _cached_pattern(spec.until).fullmatch(text):
                        pending.raw_frames.append(frame)
                        self._finish(
                            pending,
                            CommandStatus.OK,
                            reason=CompletionReason.UNTIL,
                        )
                        return
                if spec.pattern is None:
                    continue
                matched, data = self.parse_command(
                    spec, frame, pending, text=text
                )
                if pending.finished:
                    return
                if not matched:
                    continue
                pending.raw_frames.append(frame)
                pending.last_frame_at = now
                if pending.first_frame_at is None:
                    pending.first_frame_at = now
                pending.values.append(data)
                self.response_frame.emit(
                    (pending.ticket, frame, data, now, pending.params)
                )
                if spec.mode is ResponseMode.SINGLE or (
                    spec.mode is ResponseMode.MULTI
                    and spec.count is not None
                    and 0 < spec.count <= len(pending.values)
                ):
                    self._finish(
                        pending,
                        CommandStatus.OK,
                        reason=CompletionReason.RESPONSE
                        if spec.mode is ResponseMode.SINGLE
                        else CompletionReason.COUNT,
                    )
                return
            for pending in tuple(self._streams):
                spec = pending.spec
                assert spec is not None
                if spec.pattern is None:
                    continue
                if bool(spec.error_pattern) and _cached_pattern(
                    spec.error_pattern
                ).fullmatch(text):
                    pending.raw_frames.append(frame)
                    self._finish(
                        pending, CommandStatus.DEVICE_ERROR, error_message=text
                    )
                    return
                matched, data = self.parse_command(
                    spec, frame, pending, text=text
                )
                if pending.finished:
                    return
                if matched:
                    pending.raw_frames.append(frame)
                    pending.last_frame_at = now
                    self.enqueue_event(
                        DeviceEvent(
                            spec=spec,
                            request_id=pending.ticket.request_id,
                            context=pending.ticket.context,
                            data=data,
                            raw_frame=frame,
                            timestamp=now,
                        )
                    )
                    return
            for event_spec in self._registry.events:
                try:
                    matched, data = ResponseParser.match(event_spec, text)
                except CommandError as exc:
                    self.error_occurred.emit(exc)
                    return
                if matched:
                    self.enqueue_event(
                        DeviceEvent(
                            spec=event_spec,
                            data=data,
                            raw_frame=frame,
                            timestamp=now,
                        )
                    )
                    return
            for pending in tuple(self._streams):
                spec = pending.spec
                assert spec is not None
                if spec.pattern is None:
                    pending.raw_frames.append(frame)
                    pending.last_frame_at = now
                    self.enqueue_event(
                        DeviceEvent(
                            spec=spec,
                            request_id=pending.ticket.request_id,
                            context=pending.ticket.context,
                            data=text,
                            raw_frame=frame,
                            timestamp=now,
                        )
                    )
                    return
            for pending in tuple(self._inflight):
                spec = pending.spec
                if pending.byte_request is not None:
                    continue
                assert spec is not None
                if spec.mode is ResponseMode.MULTI and spec.pattern is None:
                    pending.raw_frames.append(frame)
                    pending.values.append(text)
                    pending.last_frame_at = now
                    if pending.first_frame_at is None:
                        pending.first_frame_at = now
                    if spec.count is not None and 0 < spec.count <= len(
                        pending.values
                    ):
                        self._finish(
                            pending,
                            CommandStatus.OK,
                            reason=CompletionReason.COUNT,
                        )
                    return
            self.enqueue_event(
                DeviceEvent(data=text, raw_frame=frame, timestamp=now)
            )

    def next_wait_s(self, now: float) -> float | None:
        """Return seconds until the next pump deadline, or None if idle."""
        with self._lock:
            delays: list[float] = []
            if self._drain_until:
                delays.append(max(0.0, self._drain_until - now))
            interval = self._runtime.stream_emit_interval_ms / 1000
            if self._events:
                delays.append(
                    max(0.0, self._last_event_emit_at + interval - now)
                )
            for pending in self._queue + self._inflight + self._streams:
                ticket_delay = pending.ticket.deadline - now
                if math.isfinite(ticket_delay):
                    delays.append(max(0.0, ticket_delay))
                request = pending.byte_request
                if request is not None:
                    if pending.started_at is None:
                        if request.queue_timeout_s is not None:
                            delays.append(
                                max(
                                    0.0,
                                    pending.queued_at
                                    + request.queue_timeout_s
                                    - now,
                                )
                            )
                    elif pending.protocol_started_at is not None:
                        delays.append(
                            max(
                                0.0,
                                pending.protocol_started_at
                                + request.response_timeout_s
                                - now,
                            )
                        )
                        if (
                            request.silence_s is not None
                            and pending.last_frame_at is not None
                        ):
                            delays.append(
                                max(
                                    0.0,
                                    pending.last_frame_at
                                    + request.silence_s
                                    - now,
                                )
                            )
                    continue
                spec = pending.spec
                if pending.started_at is None or spec is None:
                    continue
                if (
                    spec.total_timeout_s is not None
                    and spec.total_timeout_s > 0
                ):
                    delays.append(
                        max(
                            0.0,
                            pending.started_at + spec.total_timeout_s - now,
                        )
                    )
                if (
                    pending.first_frame_at is None
                    and spec.mode is not ResponseMode.STREAM
                ):
                    delays.append(
                        max(
                            0.0,
                            pending.started_at + pending.timeout_s - now,
                        )
                    )
                if (
                    spec.mode is ResponseMode.MULTI
                    and pending.last_frame_at is not None
                ):
                    delays.append(
                        max(
                            0.0,
                            pending.last_frame_at + spec.idle_timeout_s - now,
                        )
                    )
            if (
                self._connected
                and self._queue
                and not self._writing_pending
                and self._last_write_at is not None
            ):
                remaining = (
                    self._last_write_at
                    + self._runtime.min_command_interval_s
                    - now
                )
                if remaining > 0:
                    delays.append(remaining)
            return min(delays) if delays else None

    def flush_events(self) -> None:
        """Emit bounded queued events on the owner thread."""
        with self._lock:
            while self._events:
                self.event_received.emit(self._events.popleft())
            self._last_event_emit_at = self._clock()

    def stats(self) -> HandlerStats:
        """Return latency and dropped-event counters."""
        latency = self._latency.stats()
        return HandlerStats(
            srtt_s=latency.srtt_s,
            rttvar_s=latency.rttvar_s,
            poll_interval_s=latency.poll_interval_s,
            rto_s=self._auto_rto,
            dropped_events=self._dropped_events,
            rejected_commands=self._rejected_commands,
        )

    def receive_bytes(
        self, pending: PendingCommand, frame: bytes, now: float
    ) -> bool:
        """Match and parse a bytes transaction before any text decoding."""
        request = pending.byte_request
        assert request is not None
        if pending.completion_due is not None:
            return False
        try:
            if not request.accept(frame):
                return False
            pending.raw_frames.append(frame)
            pending.raw_bytes += max(1, len(frame))
            if (
                len(pending.raw_frames) > request.max_frames
                or pending.raw_bytes > request.max_response_bytes
            ):
                raise CommandError(
                    "byte response collection exceeded its limit"
                )
            value = (
                request.parser(frame) if request.parser is not None else frame
            )
            pending.values.append(value)
            pending.last_frame_at = now
            if pending.first_frame_at is None:
                pending.first_frame_at = now
            reason = (
                CompletionReason.COUNT
                if request.count is not None
                and len(pending.values) >= request.count
                else CompletionReason.UNTIL
                if request.until is not None
                and request.until(tuple(pending.raw_frames))
                else None
            )
            if reason is not None:
                pending.completion_due = reason
                if pending.protocol_started_at is not None:
                    self._finish(pending, CommandStatus.OK, reason=reason)
            return True
        # Application predicates/parsers must become a retained call failure.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            if not pending.raw_frames or pending.raw_frames[-1] is not frame:
                pending.raw_frames.append(frame)
            self._finish(
                pending,
                CommandStatus.PARSE_ERROR,
                error_message=str(exc),
                cause=exc,
            )
            return True

    def fail_byte_frames(self, error: FramingError) -> None:
        """Fail byte calls and preserve recoverable raw fragments."""
        with self._lock:
            for pending in tuple(self._inflight):
                if pending.byte_request is not None:
                    if (
                        isinstance(error, RecoverableFramingError)
                        and error.raw_data
                    ):
                        pending.raw_frames.append(error.raw_data)
                    self._finish(
                        pending,
                        CommandStatus.PARSE_ERROR,
                        error_message=str(error),
                        cause=error,
                    )

    def parse_command(
        self,
        spec: CommandSpec,
        frame: bytes,
        pending: PendingCommand,
        *,
        text: str | None = None,
    ) -> tuple[bool, Any]:
        """Check correlation keys and turn parser errors into results."""
        if text is None:
            text = frame.decode(self._profile.encoding, errors="replace")
        if spec.pattern is None:
            return (
                (True, text)
                if spec.mode is ResponseMode.STREAM
                else (False, None)
            )
        match = _cached_pattern(spec.pattern).fullmatch(text)
        if match is None:
            return False, None
        for key, value in match.groupdict().items():
            if key in pending.params and str(pending.params[key]) != value:
                return False, None
        try:
            return ResponseParser.convert(spec, text, match)
        except CommandError as exc:
            pending.raw_frames.append(frame)
            self._finish(
                pending,
                CommandStatus.PARSE_ERROR,
                error_message=str(exc),
                cause=exc,
            )
            return False, None

    def start(self, pending: PendingCommand, now: float) -> None:
        """Write one invocation and mark its response deadline."""
        with self._lock:
            if pending.finished:
                return
            if self._clock() >= pending.ticket.deadline:
                self._finish(
                    pending,
                    CommandStatus.TIMEOUT,
                    reason=CompletionReason.DEADLINE,
                )
                return
            pending.started_at = now
            spec = pending.spec
            if pending.byte_request is not None:
                self._inflight.append(pending)
            if spec is not None:
                if spec.timeout_s is TimeoutPolicy.AUTO:
                    pending.timeout_s = self._auto_rto
                else:
                    assert isinstance(spec.timeout_s, (int, float))
                    pending.timeout_s = float(spec.timeout_s)
                if spec.mode is ResponseMode.STREAM:
                    self._streams.append(pending)
                elif spec.mode is not ResponseMode.NO_REPLY:
                    self._inflight.append(pending)
        try:
            written = 0
            while written < len(pending.sent):
                with self._lock:
                    if pending.terminal or pending.ticket.cancelled:
                        self._finish(pending, CommandStatus.CANCELLED)
                        return
                    if self._clock() >= pending.ticket.deadline:
                        self.timeout(
                            pending, self._clock(), CompletionReason.DEADLINE
                        )
                        return
                count = self._write(pending.sent[written:])
                if not 0 < count <= len(pending.sent) - written:
                    raise OSError(
                        "serial write stalled or returned an invalid count"
                    )
                written += count
                with self._lock:
                    pending.accepted = pending.sent[:written]
        except TimeoutError as exc:
            with self._lock:
                self._finish(
                    pending,
                    CommandStatus.TIMEOUT,
                    reason=CompletionReason.WRITE_TIMEOUT,
                    error_message=str(exc),
                    cause=exc,
                )
            return
        except (OSError, RuntimeError) as exc:
            with self._lock:
                self._remember_retry(pending)
                self._finish(
                    pending,
                    CommandStatus.DISCONNECTED,
                    error_message=str(exc),
                    cause=exc,
                )
            return
        with self._lock:
            if written != len(pending.sent):
                self._remember_retry(pending)
                self._finish(
                    pending,
                    CommandStatus.DISCONNECTED,
                    error_message="serial write accepted too few bytes",
                )
                return
            self._last_write_at = now
            self.tx_written.emit(pending.sent, pending.route, spec)
            pending.protocol_started_at = self._clock()
            if pending.ticket.cancelled:
                self._finish(pending, CommandStatus.CANCELLED)
            elif pending.completion_due is not None:
                self._finish(
                    pending, CommandStatus.OK, reason=pending.completion_due
                )
            elif pending.byte_request is None and (
                spec is None or spec.mode is ResponseMode.NO_REPLY
            ):
                self._finish(
                    pending,
                    CommandStatus.OK,
                    reason=CompletionReason.WRITE,
                )

    def _remember_retry(self, pending: PendingCommand) -> None:
        """Retain one safe invocation after a failed transport write."""
        spec = pending.spec
        if (
            self._runtime.resend_idempotent
            and pending.started_at is not None
            and spec is not None
            and spec.idempotent
            and not pending.ticket.cancelled
            and not pending.finished
        ):
            self._retry_after_reconnect.append(
                (spec, pending.params, pending.priority, pending.ticket.context)
            )

    def timeout(
        self,
        pending: PendingCommand,
        now: float,
        reason: CompletionReason = CompletionReason.TIMEOUT,
    ) -> None:
        """Finish an expired invocation and isolate late exclusive frames."""
        spec = pending.spec
        if spec is not None and spec.timeout_s is TimeoutPolicy.AUTO:
            self._auto_rto = min(self._runtime.rto_max_s, self._auto_rto * 2)
        if (
            pending.byte_request is not None
            or (spec is not None and spec.correlation is Correlation.EXCLUSIVE)
        ) and pending.started_at is not None:
            self._drain_until = now + self._runtime.post_timeout_drain_s
        self._finish(pending, CommandStatus.TIMEOUT, reason=reason)

    def _finish(
        self,
        pending: PendingCommand,
        status: CommandStatus,
        *,
        error_message: str | None = None,
        cause: Exception | None = None,
        reason: CompletionReason = CompletionReason.NONE,
    ) -> None:
        """Publish exactly one terminal result for an accepted ticket."""
        if pending.finished:
            return
        if (
            status is CommandStatus.OK
            and pending.started_at is not None
            and pending.protocol_started_at is None
            and self._writing_pending is pending
        ):
            # A device may reply before a driver's write returns. Preserve
            # the response but retain the final result after byte acceptance.
            pending.completion_due = reason
            return
        if status is CommandStatus.BUSY:
            self._rejected_commands += 1
        if (
            status in (CommandStatus.CANCELLED, CommandStatus.PARSE_ERROR)
            and pending.byte_request is not None
            and pending.started_at is not None
        ):
            self._drain_until = (
                self._clock() + self._runtime.post_timeout_drain_s
            )
        if (
            status is CommandStatus.OK
            and self._clock() >= pending.ticket.deadline
        ):
            status = CommandStatus.TIMEOUT
            reason = CompletionReason.DEADLINE
            if pending.byte_request is not None or (
                pending.spec is not None
                and pending.spec.correlation is Correlation.EXCLUSIVE
            ):
                self._drain_until = (
                    self._clock() + self._runtime.post_timeout_drain_s
                )
        if reason is CompletionReason.NONE:
            reason = CompletionReason(status.value)
        pending.finished = True
        for collection in (self._queue, self._inflight, self._streams):
            if pending in collection:
                collection.remove(pending)
        now = self._clock()
        if (
            status is CommandStatus.OK
            and pending.started_at is not None
            and pending.first_frame_at is not None
            and pending.spec is not None
            and pending.spec.mode is ResponseMode.SINGLE
        ):
            self._latency.observe(max(now - pending.started_at, 0.000001))
            estimate = self._latency.stats().rto_s
            if estimate is not None:
                self._auto_rto = min(
                    self._runtime.rto_max_s,
                    max(self._runtime.rto_min_s, estimate),
                )
        data: Any = None
        if pending.values:
            if pending.byte_request is not None or (
                pending.spec is not None
                and pending.spec.mode is ResponseMode.MULTI
            ):
                data = list(pending.values)
            else:
                data = pending.values[0]
        result = CommandResult(
            spec=pending.spec,
            context=pending.ticket.context,
            route=pending.route,
            params=pending.params,
            sent=pending.accepted,
            status=status,
            data=data,
            raw_frames=tuple(pending.raw_frames),
            elapsed_s=(now - pending.started_at)
            if pending.started_at is not None
            else 0.0,
            request_id=pending.ticket.request_id,
            error_message=error_message,
            cause=_without_tracebacks(cause) if cause is not None else None,
            completion_reason=reason,
            complete=status is CommandStatus.OK
            and (
                reason
                in (
                    CompletionReason.RESPONSE,
                    CompletionReason.COUNT,
                    CompletionReason.UNTIL,
                )
                or (
                    reason is CompletionReason.IDLE
                    and (
                        pending.byte_request is not None
                        or (
                            pending.spec is not None
                            and (
                                pending.spec.completion is MultiCompletion.IDLE
                                or (
                                    pending.spec.count is None
                                    and pending.spec.until is None
                                )
                            )
                        )
                    )
                )
            ),
        )
        pending.ticket._complete(result)
        self.command_finished.emit(result)

    def enqueue_event(self, event: DeviceEvent) -> None:
        """Retain bounded event traffic until the next emission interval."""
        if len(self._events) >= self._runtime.event_queue_high_water:
            if (
                isinstance(event.spec, CommandSpec)
                and event.spec.mode is ResponseMode.STREAM
            ):
                for index, queued in enumerate(self._events):
                    if queued.spec is event.spec:
                        del self._events[index]
                        self._dropped_events += 1
                        break
                else:
                    for index, queued in enumerate(self._events):
                        if (
                            isinstance(queued.spec, CommandSpec)
                            and queued.spec.mode is ResponseMode.STREAM
                        ):
                            del self._events[index]
                            self._dropped_events += 1
                            break
                    else:
                        self._dropped_events += 1
                        return
                self._events.append(event)
                return
            for index, queued in enumerate(self._events):
                if (
                    isinstance(queued.spec, CommandSpec)
                    and queued.spec.mode is ResponseMode.STREAM
                ):
                    del self._events[index]
                    break
            else:
                self._events.popleft()
            self._dropped_events += 1
        self._events.append(event)


__all__ = ["CommandDispatcher"]
