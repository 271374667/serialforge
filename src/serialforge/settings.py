"""Default values kept in one place for the public configuration models."""

from __future__ import annotations

from pathlib import Path

LOG_ENABLED: bool = False
LOG_SAVE_TO_FILE: bool = False
LOG_DIR: Path | None = None
LOG_MAX_FILES: int = 50
LOG_MAX_FILE_BYTES: int = 20 * 1024 * 1024

DEFAULT_TERMINATOR: str = "\r\n"
DEFAULT_ENCODING: str = "utf-8"

CLOSE_IO_RETRY_LIMIT_S: float = 2.0
CLOSE_IO_RETRY_INTERVAL_S: float = 0.02
DISCONNECT_WAIT_S: float = 5.0
WORKER_IDLE_POLL_S: float = 0.05
