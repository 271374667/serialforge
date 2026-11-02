"""Route structured successes through owner-local, session-scoped signals."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any, TypeVar, cast

from serialforge.connection.bound_spec import BoundSpec
from serialforge.enums import ConnectionState, MessageCategory, ResponseMode
from serialforge.message import Message
from serialforge.qt_core import QObject
from serialforge.spec import Spec

T = TypeVar("T")


class SpecBindings:
    """Cache per-owner signals and suppress notifications from ended sessions.

    Note:
        Session eligibility is checked both before queueing and immediately
        before emission. The dispatcher separately clears buffered frames on
        transport loss, so isolation does not rely on host clock resolution.
    """

    def __init__(
        self,
        owner: QObject,
        dispatch: Callable[[Callable[[], None]], None],
    ) -> None:
        """Use the owner's main-thread bridge without creating extra threads."""
        self._owner: QObject = owner
        self._dispatch: Callable[[Callable[[], None]], None] = dispatch
        self._bindings: dict[Spec[Any], BoundSpec[Any]] = {}
        self._lock: threading.RLock = threading.RLock()
        self._epoch: int = 0
        self._active: bool = False

    def bind(self, spec: Spec[T]) -> BoundSpec[T]:
        """Return one stable Qt object per declaration identity and owner."""
        with self._lock:
            binding = self._bindings.get(spec)
            if binding is None:
                binding = BoundSpec(spec, self._owner)
                self._bindings[spec] = binding
            return cast(BoundSpec[T], binding)

    def connection_changed(self, state: ConnectionState) -> None:
        """Start before initialization and invalidate on loss or discovery."""
        with self._lock:
            if state is ConnectionState.CONNECTED:
                return
            self._epoch += 1
            self._active = state is ConnectionState.CONNECTING

    def invalidate(self) -> None:
        """Revoke queued delivery as soon as explicit teardown begins."""
        self.connection_changed(ConnectionState.DISCONNECTED)

    def publish(self, message: Message[Any]) -> None:
        """Queue successful terminal replies, push events and stream frames."""
        notification = self.prepare(message)
        if notification is not None:
            self._dispatch(notification)

    def prepare(self, message: Message[Any]) -> Callable[[], None] | None:
        """Capture current recipients before exposing a completed call.

        A bind after send_sync returns must not receive that historical result,
        even if the dispatcher has not emitted its internal completion yet.
        """
        spec = message.spec
        if not isinstance(spec, Spec):
            return None
        if message.category is MessageCategory.COMMAND_RESULT:
            if not message.ok or spec.mode not in (
                ResponseMode.SINGLE,
                ResponseMode.MULTI,
            ):
                return None
        elif message.category not in (
            MessageCategory.DEVICE_EVENT,
            MessageCategory.STREAM_FRAME,
        ):
            return None
        with self._lock:
            binding = self._bindings.get(spec)
            if binding is None or not self._active:
                return None
            epoch = self._epoch
        return lambda: self.deliver(binding, message, epoch)

    def deliver(
        self, binding: BoundSpec[Any], message: Message[Any], epoch: int
    ) -> None:
        """Emit on the main thread while the captured session is still valid.

        Native Qt slots run outside the router lock. There is no additional
        callback deadline: successful replies survive a busy main event loop.
        """
        with self._lock:
            eligible = self._active and epoch == self._epoch
        if eligible:
            binding.received.emit(message)
