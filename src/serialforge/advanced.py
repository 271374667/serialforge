"""Advanced configuration and diagnostics types.

The names in this module are intentionally outside the daily top-level API.
They let an application tune transport details without coupling normal code to
the implementation subpackages.
"""

from __future__ import annotations

# Lazy advanced re-exports avoid definition/implementation cycles.
# pylint: disable=import-outside-toplevel
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from serialforge.byte_framer import ByteFramer
from serialforge.byte_request import ByteRequest
from serialforge.close_plan import ClosePlan
from serialforge.close_report import CloseReport
from serialforge.enums import (
    Checksum,
    CommandPriority,
    CompletionReason,
    DataBits,
    FlowControl,
    FramingMode,
    MultiCompletion,
    Parity,
    SendRoute,
    StopBits,
    TimeoutPolicy,
)
from serialforge.errors import ConfigError
from serialforge.recovery_policy import RecoveryPolicy

if TYPE_CHECKING:
    from serialforge.connection.command_call import CommandCall
    from serialforge.connection.connect_call import ConnectCall
    from serialforge.connection.scan_call import ScanCall
    from serialforge.discovery.device_finder import DeviceFinder
    from serialforge.enums import SpecRole
    from serialforge.models import DeviceProfile, LogConfig


def _finite_number(value: object, name: str) -> float:
    """Validate a finite real number and return it as float."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ConfigError(f"{name} must be a finite number")
    return float(value)


def _positive_int(value: object, name: str) -> int:
    """Validate a positive integer, rejecting bool and float."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{name} must be a positive integer")
    return value


# Public schemas intentionally expose all transport knobs in one frozen object.
# pylint: disable=too-many-instance-attributes
@dataclass(frozen=True)
class SerialConfig:
    """Store low-level port settings, defaulting to 8N1 without flow control.

    Args:
        data_bits: DataBits value; EIGHT by default.
        parity: Parity value; NONE by default.
        stop_bits: StopBits value; ONE by default.
        flow_control: FlowControl value; NONE by default.
        write_timeout_s: Positive maximum write-blocking seconds (1.0 default).
        rx_buffer_size: Positive driver receive capacity, or None to leave it.
        dtr: Explicit DTR state, or None to keep the backend default.
        rts: Explicit RTS state, or None to keep the backend default.
        rs485_switch_delay_s: Optional non-negative switching delay in seconds.
        settle_time_s: Non-negative opening wait, in seconds (0.3 default).

    Note:
        DTR/RTS settings do not promise to prevent Windows driver open pulses.

    Example:
        >>> SerialConfig().data_bits is DataBits.EIGHT
        True
    """

    data_bits: DataBits = DataBits.EIGHT
    parity: Parity = Parity.NONE
    stop_bits: StopBits = StopBits.ONE
    flow_control: FlowControl = FlowControl.NONE
    write_timeout_s: float = 1.0
    rx_buffer_size: int | None = None
    dtr: bool | None = None
    rts: bool | None = None
    rs485_switch_delay_s: float | None = None
    settle_time_s: float = 0.3

    def __post_init__(self) -> None:
        """Validate serial timing and buffer settings."""
        if _finite_number(self.write_timeout_s, "write_timeout_s") <= 0:
            raise ConfigError("write_timeout_s must be positive")
        if self.rx_buffer_size is not None:
            _positive_int(self.rx_buffer_size, "rx_buffer_size")
        if self.rs485_switch_delay_s is not None and (
            _finite_number(self.rs485_switch_delay_s, "rs485_switch_delay_s")
            < 0
        ):
            raise ConfigError("rs485_switch_delay_s cannot be negative")
        if _finite_number(self.settle_time_s, "settle_time_s") < 0:
            raise ConfigError("settle_time_s cannot be negative")


@dataclass(frozen=True)
class ProbeSpec:
    """Describe a custom probe when a SINGLE CommandSpec is insufficient.

    Args:
        request: Non-empty text without placeholders.
        expect: Full-match response regex or text predicate; must reject echo.
        timeout_s: Positive response timeout in seconds.
        settle_time_s: Optional non-negative override for the opening wait.
    """

    request: str
    expect: str | Callable[[str], bool]
    timeout_s: float = 1.0
    settle_time_s: float | None = None

    def __post_init__(self) -> None:
        """Validate the custom probe declaration."""
        if not isinstance(self.request, str) or not self.request.strip():
            raise ConfigError("ProbeSpec.request must not be empty")
        if "{" in self.request or "}" in self.request:
            raise ConfigError("ProbeSpec.request cannot contain placeholders")
        if _finite_number(self.timeout_s, "ProbeSpec.timeout_s") <= 0:
            raise ConfigError("ProbeSpec.timeout_s must be positive")
        if self.settle_time_s is not None and (
            _finite_number(self.settle_time_s, "ProbeSpec.settle_time_s") < 0
        ):
            raise ConfigError("ProbeSpec.settle_time_s cannot be negative")
        if not isinstance(self.expect, str) and not callable(self.expect):
            raise ConfigError("ProbeSpec.expect must be a regex or callable")
        if isinstance(self.expect, str):
            try:
                pattern = re.compile(self.expect)
            except re.error as exc:
                raise ConfigError(f"invalid ProbeSpec.expect: {exc}") from exc
            if pattern.fullmatch(self.request.strip()):
                raise ConfigError("ProbeSpec.expect must not match its request")


# Framing options are a single public schema by design.
# pylint: disable=too-many-instance-attributes
@dataclass(frozen=True)
class FramingConfig:
    """Describe receive framing independently of request termination.

    Args:
        mode: LINE, DELIMITED, LENGTH_PREFIX or SILENCE_GAP strategy.
        terminator: LINE receive delimiter (CRLF by default).
        start_marker: DELIMITED frame prefix.
        end_marker: DELIMITED frame suffix.
        length_offset: Non-negative offset of the binary length field.
        length_size: Positive byte width of the binary length field.
        byteorder: Binary length order: little or big.
        max_frame_length: Positive maximum frame size in bytes.
        max_buffer_bytes: Positive receive buffer capacity in bytes.
        silence_gap_s: Positive idle seconds; required for SILENCE_GAP.
        checksum: Reserved for future checksum verification. Only NONE is
            accepted; pass a ByteFramer or parser for application checksums.
        factory: Optional fresh bounded ByteFramer per reader/probe attempt;
            when supplied, replaces mode framing without changing TX bytes.
    """

    mode: FramingMode = FramingMode.LINE
    terminator: bytes = b"\r\n"
    start_marker: bytes = b""
    end_marker: bytes = b""
    length_offset: int = 0
    length_size: int = 2
    byteorder: str = "little"
    max_frame_length: int = 65536
    max_buffer_bytes: int = 262144
    silence_gap_s: float | None = None
    checksum: Checksum = Checksum.NONE
    factory: Callable[[FramingConfig], ByteFramer] | None = None

    def __post_init__(self) -> None:
        """Validate framing boundaries."""
        if not isinstance(self.mode, FramingMode):
            raise ConfigError("mode must be FramingMode")
        if self.mode is FramingMode.LINE and not self.terminator:
            raise ConfigError("LINE framing requires a non-empty terminator")
        if self.mode is FramingMode.DELIMITED:
            if not self.start_marker or not self.end_marker:
                raise ConfigError(
                    "DELIMITED framing requires non-empty markers"
                )
            if self.start_marker == self.end_marker:
                raise ConfigError(
                    "DELIMITED start_marker and end_marker must differ"
                )
        if self.mode is FramingMode.SILENCE_GAP and self.silence_gap_s is None:
            raise ConfigError("SILENCE_GAP framing requires silence_gap_s")
        if (
            isinstance(self.length_offset, bool)
            or not isinstance(self.length_offset, int)
            or self.length_offset < 0
        ):
            raise ConfigError("length_offset must be a non-negative integer")
        _positive_int(self.length_size, "length_size")
        if self.byteorder not in {"little", "big"}:
            raise ConfigError("byteorder must be 'little' or 'big'")
        _positive_int(self.max_frame_length, "max_frame_length")
        _positive_int(self.max_buffer_bytes, "max_buffer_bytes")
        if self.silence_gap_s is not None and (
            _finite_number(self.silence_gap_s, "silence_gap_s") <= 0
        ):
            raise ConfigError("silence_gap_s must be positive")
        if not isinstance(self.checksum, Checksum):
            raise ConfigError("checksum must be Checksum")
        if self.checksum is not Checksum.NONE:
            raise ConfigError(
                "FramingConfig.checksum verification is not implemented; "
                "use a ByteFramer or parser"
            )


@dataclass(frozen=True)
class ReadLoopConfig:
    """Configure adaptive read polling, with all durations in seconds.

    Args:
        poll_min_s: Positive lower bound, below poll_initial_s (0.005 default).
        poll_max_s: Upper bound, at least poll_initial_s (0.100 default).
        poll_initial_s: Cold-start interval between the bounds (0.050 default).
        poll_factor: Positive factor relating RTT to the polling interval.
        min_samples: Positive samples required before adapting the interval.

    Note:
        Nominal intervals do not guarantee the host's timer or driver precision.
    """

    poll_min_s: float = 0.005
    poll_max_s: float = 0.100
    poll_initial_s: float = 0.050
    poll_factor: float = 0.25
    min_samples: int = 5

    def __post_init__(self) -> None:
        """Validate adaptive polling bounds."""
        _finite_number(self.poll_min_s, "poll_min_s")
        _finite_number(self.poll_max_s, "poll_max_s")
        _finite_number(self.poll_initial_s, "poll_initial_s")
        if not 0 < self.poll_min_s < self.poll_initial_s <= self.poll_max_s:
            raise ConfigError(
                "poll_min_s < poll_initial_s <= poll_max_s is required"
            )
        if _finite_number(self.poll_factor, "poll_factor") <= 0:
            raise ConfigError("poll_factor must be positive")
        _positive_int(self.min_samples, "min_samples")


# Runtime tuning is grouped here so callers do not pass a long parameter list.
# pylint: disable=too-many-instance-attributes
@dataclass(frozen=True)
class RuntimeConfig:
    """Configure queueing, probing, reconnect and backpressure behavior.

    Args:
        min_command_interval_s: Non-negative spacing between writes in seconds.
        queue_limit: Positive pending command capacity.
        post_timeout_drain_s: Late exclusive-reply isolation seconds.
        rto_min_s: Positive lower bound for AUTO response timeouts in seconds.
        rto_max_s: AUTO upper bound, at least rto_min_s.
        stream_emit_interval_ms: Positive interval for queued events, in ms.
        event_queue_high_water: Positive event queue capacity.
        traffic_ring_size: Positive in-memory traffic capacity.
        hex_truncate_bytes: Positive maximum hex-display bytes per frame.
        resend_idempotent: Retry only safe declarations after reconnect.
        queue_while_reconnecting: Accept new queued work while reconnecting.
        reconnect_initial_s: Positive initial backoff in seconds.
        reconnect_max_s: Backoff ceiling, at least reconnect_initial_s.
        reconnect_max_attempts: Positive retry limit, or None for no limit.
        reprobe_on_reconnect: Recheck the device identity after losing a handle.
        hotplug_poll_s: Positive delay between absent-device scans, in seconds.
        probe_pool_size: Positive maximum concurrently probed ports.
        probe_total_timeout_s: Positive total discovery deadline in seconds.
        probe_open_timeout_s: Positive budget for one port open call; a stuck
            driver is abandoned and the port is skipped.
        probe_activity_window_s: Non-negative seconds that screen a rate for
            any reply byte before waiting for the full probe timeout; 0
            disables the screen.  Only devices that answer at any baudrate
            benefit.
        recovery: Explicit RecoveryPolicy; None retains legacy recovery.
    """

    min_command_interval_s: float = 0.0
    queue_limit: int = 256
    post_timeout_drain_s: float = 0.2
    rto_min_s: float = 0.05
    rto_max_s: float = 5.0
    stream_emit_interval_ms: int = 50
    event_queue_high_water: int = 1000
    traffic_ring_size: int = 1000
    hex_truncate_bytes: int = 64
    resend_idempotent: bool = False
    queue_while_reconnecting: bool = False
    reconnect_initial_s: float = 0.5
    reconnect_max_s: float = 10.0
    reconnect_max_attempts: int | None = None
    reprobe_on_reconnect: bool = True
    hotplug_poll_s: float = 1.5
    probe_pool_size: int = 4
    probe_total_timeout_s: float = 30.0
    probe_model_timeout_s: float = 2.0
    probe_open_timeout_s: float = 1.0
    probe_activity_window_s: float = 0.3
    recovery: RecoveryPolicy | None = None

    def __post_init__(self) -> None:
        """Validate runtime limits and timeout ranges."""
        # Independent queue, connection and discovery budgets are one schema.
        # pylint: disable=too-many-branches
        if self.recovery is not None and not isinstance(
            self.recovery, RecoveryPolicy
        ):
            raise ConfigError("recovery must be RecoveryPolicy or None")
        if (
            _finite_number(
                self.min_command_interval_s, "min_command_interval_s"
            )
            < 0
        ):
            raise ConfigError("min_command_interval_s cannot be negative")
        _positive_int(self.queue_limit, "queue_limit")
        _positive_int(self.event_queue_high_water, "event_queue_high_water")
        if (
            _finite_number(self.post_timeout_drain_s, "post_timeout_drain_s")
            < 0
        ):
            raise ConfigError("post_timeout_drain_s cannot be negative")
        _finite_number(self.rto_min_s, "rto_min_s")
        _finite_number(self.rto_max_s, "rto_max_s")
        if not 0 < self.rto_min_s <= self.rto_max_s:
            raise ConfigError("rto_min_s must be <= rto_max_s and positive")
        _positive_int(self.stream_emit_interval_ms, "stream_emit_interval_ms")
        _positive_int(self.traffic_ring_size, "traffic_ring_size")
        _positive_int(self.hex_truncate_bytes, "hex_truncate_bytes")
        _finite_number(self.reconnect_initial_s, "reconnect_initial_s")
        _finite_number(self.reconnect_max_s, "reconnect_max_s")
        if not 0 < self.reconnect_initial_s <= self.reconnect_max_s:
            raise ConfigError("reconnect backoff bounds are invalid")
        if self.reconnect_max_attempts is not None:
            _positive_int(self.reconnect_max_attempts, "reconnect_max_attempts")
        if _finite_number(self.hotplug_poll_s, "hotplug_poll_s") <= 0:
            raise ConfigError("hotplug_poll_s must be positive")
        _positive_int(self.probe_pool_size, "probe_pool_size")
        for name, seconds in (
            ("probe_total_timeout_s", self.probe_total_timeout_s),
            ("probe_model_timeout_s", self.probe_model_timeout_s),
        ):
            if (
                type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds <= 0
            ):
                raise ConfigError(f"{name} must be finite positive seconds")
        if (
            type(self.probe_open_timeout_s) not in (int, float)
            or not math.isfinite(self.probe_open_timeout_s)
            or self.probe_open_timeout_s <= 0
        ):
            raise ConfigError("probe_open_timeout_s must be positive seconds")
        window = self.probe_activity_window_s
        if (
            type(window) not in (int, float)
            or not math.isfinite(window)
            or window < 0
        ):
            raise ConfigError(
                "probe_activity_window_s must be non-negative seconds"
            )


@dataclass(frozen=True)
class HandlerStats:
    """Expose immutable latency estimates and drop counters.

    Attributes:
        srtt_s: Smoothed RTT seconds; None before measurements.
        rttvar_s: Smoothed RTT variation seconds; None before measurements.
        poll_interval_s: Current polling seconds, if observed.
        rto_s: Current response timeout estimate in seconds, if available.
        dropped_events: Number discarded by event backpressure.
        dropped_traffic_lines: Number discarded by the file traffic cap.
        framing_errors: Recoverable or fatal receive parser failures.
        dropped_frames: Complete frames discarded by main-thread backpressure.
        rejected_commands: BUSY terminal results from queue/stream overload.
        dropped_received: Raw receive messages discarded by main-thread
            backpressure before delivery.
    """

    srtt_s: float | None = None
    rttvar_s: float | None = None
    poll_interval_s: float | None = None
    rto_s: float | None = None
    dropped_events: int = 0
    dropped_traffic_lines: int = 0
    dropped_background_errors: int = 0
    framing_errors: int = 0
    dropped_frames: int = 0
    rejected_commands: int = 0
    dropped_received: int = 0


@dataclass(frozen=True)
class TrafficRecord:
    """Describe one traffic line emitted through traffic_logged.

    Attributes:
        direction: TX, RX or EVT.
        timestamp: Wall-clock seconds since the Unix epoch.
        port: Port name for the connection.
        data: Raw traffic bytes or encoded lifecycle text.
        route: SendRoute for TX; None otherwise.
        spec: Original TX declaration; None for raw sends or receive traffic.
    """

    direction: str
    timestamp: float
    port: str
    data: bytes
    route: SendRoute | None = None
    spec: object | None = None


class CommandTicket:
    """Represent an asynchronous command and allow local cancellation."""

    request_id: str
    spec: object | None
    route: SendRoute
    context: Mapping[str, object]
    deadline: float
    _cancelled: bool

    def __init__(
        self,
        request_id: str,
        spec: object | None,
        route: SendRoute,
    ) -> None:
        """Create a ticket for a queued command.

        Args:
            request_id: Unique invocation identifier.
            spec: Original registered declaration, or None for raw text.
            route: Resolution path taken by the send entry point.
        """
        self.request_id = request_id
        self.spec = spec
        self.route = route
        self._cancelled = False
        self.deadline = float("inf")
        self.context = MappingProxyType({})

    def cancel(self) -> None:
        """Request local cancellation of the command."""
        self._cancelled = True

    def _complete(self, result: object) -> None:
        """Allow invocation handles to retain completion before notification."""

    @property
    def cancelled(self) -> bool:
        """Return whether cancellation was requested."""
        return self._cancelled


__all__ = [
    "MultiCompletion",
    "CompletionReason",
    "SerialConfig",
    "DataBits",
    "Parity",
    "StopBits",
    "FlowControl",
    "ProbeSpec",
    "FramingMode",
    "FramingConfig",
    "ByteFramer",
    "ByteRequest",
    "RecoveryPolicy",
    "ClosePlan",
    "CloseReport",
    "Checksum",
    "CommandPriority",
    "CommandTicket",
    "SendRoute",
    "TimeoutPolicy",
    "TrafficRecord",
    "ReadLoopConfig",
    "RuntimeConfig",
    "HandlerStats",
]


def __getattr__(name: str) -> Any:
    """Resolve advanced facade types lazily to avoid implementation cycles."""
    if name == "CommandCall":
        from serialforge.connection.command_call import CommandCall

        return CommandCall
    if name == "ScanCall":
        from serialforge.connection.scan_call import ScanCall

        return ScanCall
    if name == "ConnectCall":
        from serialforge.connection.connect_call import ConnectCall

        return ConnectCall
    if name == "SpecRole":
        from serialforge.enums import SpecRole

        return SpecRole
    if name in ("DeviceProfile", "LogConfig"):
        from serialforge.models import DeviceProfile, LogConfig

        return {"DeviceProfile": DeviceProfile, "LogConfig": LogConfig}[name]
    if name == "DeviceFinder":
        from serialforge.discovery.device_finder import DeviceFinder

        return DeviceFinder
    raise AttributeError(name)


__all__ += [
    "CommandCall",
    "ScanCall",
    "ConnectCall",
    "SpecRole",
    "DeviceProfile",
    "LogConfig",
    "DeviceFinder",
]
