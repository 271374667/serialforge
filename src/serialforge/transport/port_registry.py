"""Process-local exclusive ownership of serial ports."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock

from serialforge.errors import PortBusyError

_PORT_PREFIXES: tuple[str, ...] = ("\\\\.\\", "\\\\?\\")


def normalize_port(port: str) -> str:
    """Normalize a Windows port name for process-local ownership keys."""
    value = port.strip()
    for prefix in _PORT_PREFIXES:
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return value.upper()


class PortRegistry:
    """Track port ownership with re-entrant, process-local leases."""

    _owners: dict[str, object] = {}
    _lock = RLock()

    @classmethod
    def acquire(cls, port: str, owner: object) -> None:
        """Claim ``port`` or raise ``PortBusyError``."""
        key = normalize_port(port)
        with cls._lock:
            current = cls._owners.get(key)
            if current is not None and current is not owner:
                raise PortBusyError(f"serial port is busy: {port}")
            cls._owners[key] = owner

    @classmethod
    def release(cls, port: str, owner: object) -> None:
        """Release a port only when owned by ``owner``."""
        key = normalize_port(port)
        with cls._lock:
            if cls._owners.get(key) is owner:
                del cls._owners[key]

    @classmethod
    def is_owned(cls, port: str) -> bool:
        """Return whether the port is currently leased."""
        with cls._lock:
            return normalize_port(port) in cls._owners

    @classmethod
    @contextmanager
    def lease(cls, port: str, owner: object) -> Iterator[object]:
        """Acquire a port for a context and release it afterwards."""
        cls.acquire(port, owner)
        try:
            yield owner
        finally:
            cls.release(port, owner)

    @classmethod
    def clear(cls) -> None:
        """Clear all leases; intended for isolated test cleanup."""
        with cls._lock:
            cls._owners.clear()


__all__ = ["PortRegistry", "normalize_port"]
