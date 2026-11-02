"""Expose a real Qt signal for one declaration on one connection owner."""

from __future__ import annotations

from typing import Generic, TypeVar

from serialforge.qt_core import QObject, Signal
from serialforge.spec import Spec

T = TypeVar("T")


class BoundSpec(QObject, Generic[T]):
    """Receive successful messages belonging to one owner's original Spec.

    Obtain this object through SerialForge.bind(), on the Qt main thread.
    received carries one Message[T]; connect/disconnect use native Qt rules.
    Connections survive serial disconnects and follow the owning SerialForge.
    An explicitly different physical target therefore needs application-side
    subscription cleanup when the old handlers must not follow that owner.

    Note:
        Keeping the QObject here preserves frozen Spec declarations and lets
        the same original Spec be registered on independent device owners.
    """

    received = Signal(object)

    def __init__(self, spec: Spec[T], parent: QObject) -> None:
        """Retain a declaration under the lifetime of its connection owner.

        Args:
            spec: Original immutable declaration, retained by identity.
            parent: SerialForge owning this signal and its Qt thread affinity.
        """
        super().__init__(parent)
        self._spec: Spec[T] = spec

    @property
    def spec(self) -> Spec[T]:
        """Return the original declaration without copying or rebuilding it."""
        return self._spec


__all__ = ["BoundSpec"]
