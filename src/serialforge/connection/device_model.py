"""Assemble and seal one device model without copying declarations."""

from __future__ import annotations

# Explicit field overloads mirror the approved public declaration contract.
# pylint: disable=too-many-arguments,too-many-locals
import math
import threading
from collections.abc import Callable, Sequence
from typing import Any, Literal, TypeVar, overload

from serialforge.advanced import (
    FramingConfig,
    ProbeSpec,
    RuntimeConfig,
    SerialConfig,
)
from serialforge.connection.command_registry import CommandRegistry
from serialforge.enums import (
    Correlation,
    MultiCompletion,
    ResponseMode,
    TimeoutPolicy,
)
from serialforge.errors import CommandError, ConfigError
from serialforge.models import CommandSpec, DeviceProfile, EventSpec
from serialforge.qt_core import QCoreApplication, QThread
from serialforge.spec import Spec

T = TypeVar("T")


class DeviceModel:
    """Own one model's transport profile and identity-preserving declarations.

    Registration does not seal a model. The first scan or connection seals
    it, so concurrent discovery always observes one immutable assembly.

    Args:
        name: Nonempty registration name, unique within a manager.
        profile: Advanced profile, mutually exclusive with transport fields.
        commands: Initial declarations, retained by identity.
        init_sequence: Registered commands or fully rendered command text.
        **fields: DeviceProfile transport fields; a text probe also requires
            probe_pattern, with optional probe_timeout_s (default one second).
    """

    @overload
    def __init__(
        self,
        name: str,
        *,
        profile: DeviceProfile,
        commands: Sequence[CommandSpec | EventSpec] = (),
        init_sequence: Sequence[CommandSpec | str] = (),
    ) -> None: ...

    @overload
    def __init__(
        self,
        name: str,
        *,
        baudrates: Sequence[int],
        probe: Spec[Any] | ProbeSpec,
        vid_pid: Sequence[tuple[int, int]] = (),
        terminator: str = "\r\n",
        encoding: str = "utf-8",
        echo: bool = False,
        heartbeat_s: float = -1.0,
        serial: SerialConfig | None = None,
        framing: FramingConfig | None = None,
        runtime: RuntimeConfig | None = None,
        commands: Sequence[CommandSpec | EventSpec] = (),
        init_sequence: Sequence[CommandSpec | str] = (),
    ) -> None: ...

    @overload
    def __init__(
        self,
        name: str,
        *,
        baudrates: Sequence[int],
        probe: str,
        probe_pattern: str,
        probe_timeout_s: float = 1.0,
        vid_pid: Sequence[tuple[int, int]] = (),
        terminator: str = "\r\n",
        encoding: str = "utf-8",
        echo: bool = False,
        heartbeat_s: float = -1.0,
        serial: SerialConfig | None = None,
        framing: FramingConfig | None = None,
        runtime: RuntimeConfig | None = None,
        commands: Sequence[CommandSpec | EventSpec] = (),
        init_sequence: Sequence[CommandSpec | str] = (),
    ) -> None: ...

    def __init__(
        self,
        name: str,
        *,
        profile: DeviceProfile | None = None,
        commands: Sequence[CommandSpec | EventSpec] = (),
        init_sequence: Sequence[CommandSpec | str] = (),
        **fields: Any,
    ) -> None:
        """Validate a complete model before making it available for use."""
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("device model name must be nonempty")
        if profile is not None and fields:
            raise ConfigError(
                "profile cannot be combined with transport fields"
            )
        if profile is None:
            options = dict(fields)
            probe = options.get("probe")
            if isinstance(probe, str):
                if not options.get("probe_pattern"):
                    raise ConfigError("text probe requires probe_pattern")
                options["probe"] = Spec(
                    probe,
                    options.pop("probe_pattern"),
                    timeout_s=options.pop("probe_timeout_s", 1.0),
                )
            elif "probe_pattern" in options or "probe_timeout_s" in options:
                raise ConfigError("probe object cannot have text probe options")
            heartbeat = options.pop("heartbeat_s", -1.0)
            if (
                type(heartbeat) not in (int, float)
                or not math.isfinite(heartbeat)
                or (heartbeat <= 0 and heartbeat != -1)
            ):
                raise ConfigError(
                    "heartbeat_s must be -1 or finite positive seconds"
                )
            options["heartbeat_s"] = None if heartbeat == -1 else heartbeat
            options["name"] = name
            try:
                profile = DeviceProfile(**options)
            except TypeError as exc:
                raise ConfigError(str(exc)) from exc
        if not isinstance(profile, DeviceProfile):
            raise ConfigError("profile must be DeviceProfile")
        self._name: str = name
        self._profile: DeviceProfile = profile
        self._sealed: bool = False
        self._lock: threading.RLock = threading.RLock()
        self._guards: list[Callable[[], None]] = []
        self._registry: CommandRegistry = CommandRegistry(profile.terminator)
        self._init_sequence: tuple[CommandSpec | str, ...] = ()
        self._registry.register(*commands)
        self.set_init_sequence(init_sequence)

    @property
    def name(self) -> str:
        """Return the immutable registration name."""
        return self._name

    @property
    def profile(self) -> DeviceProfile:
        """Return the normalized immutable transport profile."""
        return self._profile

    @property
    def sealed(self) -> bool:
        """Report whether discovery or connection has frozen this assembly."""
        return self._sealed

    @property
    def commands(self) -> tuple[CommandSpec, ...]:
        """Return the ordered immutable command snapshot."""
        return self._registry.commands

    @property
    def events(self) -> tuple[EventSpec | Spec[Any], ...]:
        """Return the ordered immutable event snapshot."""
        return self._registry.events

    @property
    def init_sequence(self) -> tuple[CommandSpec | str, ...]:
        """Return initialization steps retained by identity."""
        return self._init_sequence

    def _require_mutable(self) -> None:
        """Reject sealed, off-main-thread or busy-owner assembly changes."""
        app = QCoreApplication.instance()
        if threading.current_thread() is not threading.main_thread() or (
            app is not None and QThread.currentThread() != app.thread()
        ):
            raise ConfigError("modify device models on the Qt main thread")
        if self._sealed:
            raise ConfigError("device model is sealed; rebuild it to modify")
        for guard in self._guards:
            guard()

    def _seal(self) -> None:
        """Freeze a validated assembly under its model lock."""
        with self._lock:
            self._sealed = True

    @overload
    def add(self, spec: Spec[T], /) -> Spec[T]: ...

    @overload
    def add(
        self, spec: CommandSpec | EventSpec, /
    ) -> CommandSpec | EventSpec: ...

    @overload
    def add(
        self, request: str, pattern: str, result_type: type[T], **options: Any
    ) -> Spec[T]: ...

    @overload
    def add(self, request: str, pattern: str, **options: Any) -> Spec[str]: ...

    @overload
    def add(
        self,
        request: str,
        pattern: str,
        *,
        name: str = "",
        mode: ResponseMode = ResponseMode.SINGLE,
        correlation: Correlation = Correlation.EXCLUSIVE,
        count: int = -1,
        until: str = "",
        error_pattern: str = "",
        timeout_s: float | TimeoutPolicy = 1.0,
        idle_timeout_s: float = 0.3,
        total_timeout_s: float = -1.0,
        idempotent: bool = False,
        completion: MultiCompletion = MultiCompletion.LEGACY,
        parser: Callable[[str], str] | Literal[""] = "",
    ) -> Spec[str]: ...

    @overload
    def add(
        self,
        request: str,
        pattern: str,
        result_type: type[T],
        *,
        name: str = "",
        mode: ResponseMode = ResponseMode.SINGLE,
        correlation: Correlation = Correlation.EXCLUSIVE,
        count: int = -1,
        until: str = "",
        error_pattern: str = "",
        timeout_s: float | TimeoutPolicy = 1.0,
        idle_timeout_s: float = 0.3,
        total_timeout_s: float = -1.0,
        idempotent: bool = False,
        completion: MultiCompletion = MultiCompletion.LEGACY,
        parser: Callable[[str], T] | Literal[""] = "",
    ) -> Spec[T]: ...

    @overload
    def add(
        self,
        request: str,
        *,
        mode: Literal[ResponseMode.NO_REPLY],
        name: str = "",
        idempotent: bool = False,
    ) -> Spec[Any]: ...

    @overload
    def add(
        self,
        *,
        pattern: str,
        result_type: type[T],
        name: str = "",
        parser: Callable[[str], T] | Literal[""] = "",
    ) -> Spec[T]: ...

    @overload
    def add(
        self,
        *,
        pattern: str,
        name: str = "",
        parser: Callable[[str], str] | Literal[""] = "",
    ) -> Spec[str]: ...

    def add(self, *args: Any, **options: Any) -> CommandSpec | EventSpec:
        """Register an existing declaration or construct one from fields."""
        self._require_mutable()
        if args and isinstance(args[0], (CommandSpec, EventSpec)):
            if len(args) != 1 or options:
                raise CommandError(
                    "spec object cannot be combined with declaration fields"
                )
            spec = args[0]
        else:
            spec = Spec(*args, **options)
        self._require_mutable()
        with self._lock:
            if self._sealed:
                raise ConfigError(
                    "device model is sealed; rebuild it to modify"
                )
            self._registry.register(spec)
        return spec

    def remove(self, spec: CommandSpec | EventSpec, /) -> None:
        """Remove a declaration atomically if initialization remains valid."""
        self._require_mutable()
        with self._lock:
            if self._sealed:
                raise ConfigError(
                    "device model is sealed; rebuild it to modify"
                )
            candidate = CommandRegistry(self.profile.terminator)
            candidate.register(*self.commands, *self.events)
            candidate.unregister(spec)
            self._validate_init(candidate, self._init_sequence)
            self._registry = candidate

    def _validate_init(
        self, registry: CommandRegistry, items: Sequence[CommandSpec | str]
    ) -> None:
        """Resolve every step before committing any model state."""
        for item in items:
            if isinstance(item, CommandSpec):
                if not registry.contains(item) or item not in registry.commands:
                    raise CommandError("init command is not registered")
                if item.placeholders:
                    raise CommandError(
                        "init command with placeholders requires text"
                    )
            elif isinstance(item, str):
                if registry.resolve_text(item, self.profile.terminator) is None:
                    raise CommandError("init command text is not registered")
            else:
                raise CommandError("init sequence accepts CommandSpec or str")

    def set_init_sequence(self, items: Sequence[CommandSpec | str]) -> None:
        """Validate and atomically replace registered initialization steps."""
        self._require_mutable()
        with self._lock:
            if self._sealed:
                raise ConfigError(
                    "device model is sealed; rebuild it to modify"
                )
            steps = tuple(items)
            self._validate_init(self._registry, steps)
            self._init_sequence = steps

    def get(self, name: str) -> CommandSpec | EventSpec | None:
        """Return the first declaration with this name, or None."""
        return next(
            (
                spec
                for spec in (*self.commands, *self.events)
                if spec.name == name
            ),
            None,
        )


__all__ = ["DeviceModel"]
