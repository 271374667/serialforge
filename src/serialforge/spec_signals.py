"""Own lazy native Qt signals without changing immutable declarations."""

from __future__ import annotations

import threading
import weakref
from typing import ClassVar

from serialforge.errors import ConfigError
from serialforge.qt_core import QCoreApplication, QObject, QThread, Signal


class SpecSignals(QObject):
    """Keep one native emitter per declaration identity, across connections.

    Note:
        A weak registry keeps runtime subscription state outside frozen Spec
        fields. Emitters are created only on explicit signal access after the
        host application exists. Their Qt lifetime ends safely on the main
        event loop when the declaration is collected, or with the application.
    """

    received = Signal(object)
    _emitters: ClassVar[weakref.WeakKeyDictionary[object, SpecSignals]] = (
        weakref.WeakKeyDictionary()
    )
    _lock: ClassVar[threading.RLock] = threading.RLock()

    def __init__(self, declaration: object, app: QCoreApplication) -> None:
        """Use Qt parenting and weak cleanup without owning the declaration."""
        super().__init__(app)
        cleanup = weakref.finalize(declaration, self.deleteLater)
        cleanup.atexit = False

        def detach_cleanup() -> None:
            """在 Qt 对象销毁时解除声明上的最终化回调。"""
            cleanup.detach()

        self.destroyed.connect(detach_cleanup)

    @classmethod
    def for_spec(cls, declaration: object) -> SpecSignals:
        """Get the emitter, creating it on first access from the Qt main thread.

        Raises:
            ConfigError: First access occurs before application creation or
                outside its main thread.
        """
        with cls._lock:
            emitter = cls._emitters.get(declaration)
            if emitter is None:
                app = QCoreApplication.instance()
                if app is None or QThread.currentThread() != app.thread():
                    raise ConfigError(
                        "first access Spec.received on the Qt main thread "
                        "after creating QCoreApplication or QApplication"
                    )
                emitter = cls(declaration, app)
                cls._emitters[declaration] = emitter
            return emitter

    @classmethod
    def existing(cls, declaration: object) -> SpecSignals | None:
        """Find an existing emitter without creating a QObject during I/O."""
        with cls._lock:
            return cls._emitters.get(declaration)
