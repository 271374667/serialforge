"""Single-thread monotonic deadline scheduler for invocation expiry."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from heapq import heappop, heappush
from typing import ClassVar

from loguru import logger

from serialforge.settings import LOG_ENABLED


class DeadlineScheduler:
    """Run callbacks at monotonic deadlines using one lazily started thread."""

    _shared: ClassVar[DeadlineScheduler | None] = None
    _shared_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        """Create an idle scheduler; no thread starts until first scheduling."""
        self._condition: threading.Condition = threading.Condition()
        self._heap: list[tuple[float, int, Callable[[], None]]] = []
        self._scheduled: set[int] = set()
        self._cancelled: set[int] = set()
        self._next_token: int = 0
        self._thread: threading.Thread | None = None

    @classmethod
    def shared(cls) -> DeadlineScheduler:
        """Return the process-wide deadline scheduler."""
        with cls._shared_lock:
            if cls._shared is None:
                cls._shared = cls()
            return cls._shared

    def schedule(self, deadline: float, callback: Callable[[], None]) -> int:
        """Arrange ``callback`` to run once at monotonic ``deadline``."""
        with self._condition:
            self._next_token += 1
            token = self._next_token
            heappush(self._heap, (deadline, token, callback))
            self._scheduled.add(token)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self.run,
                    name="serialforge-deadlines",
                    daemon=True,
                )
                self._thread.start()
            self._condition.notify()
            return token

    def cancel(self, token: int) -> None:
        """Cancel a scheduled callback if it has not already started."""
        with self._condition:
            if token in self._scheduled:
                self._cancelled.add(token)

    def run(self) -> None:
        """Drain due callbacks in deadline order on one daemon thread."""
        while True:
            with self._condition:
                while True:
                    while self._heap and self._heap[0][1] in self._cancelled:
                        _, token, _ = heappop(self._heap)
                        self._cancelled.discard(token)
                        self._scheduled.discard(token)
                    if not self._heap:
                        self._condition.wait()
                        continue
                    deadline, token, callback = self._heap[0]
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        self._condition.wait(remaining)
                        continue
                    heappop(self._heap)
                    self._scheduled.discard(token)
                    if token in self._cancelled:
                        self._cancelled.discard(token)
                        continue
                    break
                try:
                    callback()
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    if LOG_ENABLED:
                        logger.debug("deadline callback failed: {}", exc)


__all__ = ["DeadlineScheduler"]
