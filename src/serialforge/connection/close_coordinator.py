"""Bound lifecycle cancellation without depending on Qt callback delivery."""

from __future__ import annotations

import threading
import time
import uuid
from typing import TYPE_CHECKING

from serialforge.advanced import ClosePlan, CloseReport
from serialforge.connection.command_call import CommandCall
from serialforge.enums import (
    CommandStatus,
    CompletionReason,
    ConnectionState,
    SendRoute,
)
from serialforge.models import CommandResult

if TYPE_CHECKING:
    from serialforge.connection.serial_forge import SerialForge

# Lifecycle orchestration uses private components; I/O stays in the worker.
# pylint: disable=protected-access


class CloseCoordinator:
    """Bound waiting while the connection worker performs cleanup."""

    def __init__(self, forge: SerialForge, plan: ClosePlan) -> None:
        self._forge: SerialForge = forge
        self._plan: ClosePlan = plan
        self._deadline: float = time.monotonic() + plan.timeout_s
        self.call: CommandCall[CloseReport] = CommandCall(
            uuid.uuid4().hex,
            None,
            SendRoute.NONE,
            context={},
            timeout_s=plan.timeout_s,
            deadline=self._deadline,
            dispatch=forge._dispatch,
            cancel=self.cancel,
        )
        self._thread: threading.Thread = threading.Thread(
            target=self.run, name="serialforge-close", daemon=True
        )

    def start(self) -> None:
        """Start after the facade has synchronously refused new business."""
        self._thread.start()

    def cancel(self, _ticket: object, _status: CommandStatus) -> None:
        """Abort cleanup while retaining the obligation to reclaim resources."""
        core = self._forge._core
        if core is not None and core._worker is not None:
            core._worker.request_stop()

    def run(self) -> None:
        """Resolve all paths within one total deadline, without facade locks."""
        forge = self._forge
        released = False
        report = CloseReport(False)
        try:
            while time.monotonic() < self._deadline:
                forge.cancel_scan()
                core = forge._core
                worker = core._worker if core is not None else None
                if worker is not None:
                    worker.request_close(self._plan, self._deadline)
                    worker.cancel_close_io()
                    worker.wait(5)
                with forge._lock:
                    lifecycle_done = (
                        not forge._connecting
                        and not forge._scanning
                        and not forge._async_scan_active
                        and not forge._async_connect_active
                        and all(
                            event.is_set() for event in forge._probe_resources
                        )
                    )
                released = lifecycle_done and (
                    worker is None
                    or (not worker.isRunning() and worker.resources_released)
                )
                error = worker.cleanup_error if worker is not None else ""
                if (
                    released
                    and self._plan.cleanup
                    and (worker is None or not worker.cleanup_results)
                ):
                    error = error or "cleanup unavailable on an ended session"
                report = CloseReport(
                    released,
                    tuple(worker.cleanup_results) if worker is not None else (),
                    error,
                )
                if released:
                    if core is not None:
                        core._transition(ConnectionState.DISCONNECTED)
                    break
                time.sleep(0.005)
            if not released:
                report = CloseReport(
                    False,
                    report.cleanup_results,
                    report.error_message
                    or "close deadline exhausted; live resources remain owned",
                )
                self.cancel(self.call, CommandStatus.TIMEOUT)
            status = (
                CommandStatus.CANCELLED
                if self.call.cancelled
                else CommandStatus.OK
                if released and not report.error_message
                else CommandStatus.DISCONNECTED
                if released
                else CommandStatus.TIMEOUT
            )
            self.call._complete(
                CommandResult(
                    data=report,
                    status=status,
                    complete=status is CommandStatus.OK,
                    request_id=self.call.request_id,
                    context={},
                    completion_reason=CompletionReason.WRITE
                    if status is CommandStatus.OK
                    else CompletionReason(status.value),
                    error_message=report.error_message or None,
                )
            )
        # A lifecycle helper must always resolve its public call, even if a
        # user-supplied transport raises outside its declared exception set.
        except Exception as exc:  # pylint: disable=broad-exception-caught
            report = CloseReport(
                False, report.cleanup_results, f"close failed: {exc}"
            )
            self.call._complete(
                CommandResult(
                    data=report,
                    status=CommandStatus.DISCONNECTED,
                    request_id=self.call.request_id,
                    error_message=report.error_message,
                    cause=exc,
                )
            )
