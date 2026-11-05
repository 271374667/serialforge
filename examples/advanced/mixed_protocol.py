"""演示文本、长度载荷、无行尾帧与受控关闭；全程使用内存设备。

运行：uv run python -m examples.advanced.mixed_protocol
MixedFramer 是应用插件，@length: 与 ! 只是合成协议，不是设备命令。
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from serialforge.advanced import FramingConfig
from serialforge.errors import RecoverableFramingError


class MixedFramer:
    """Frame text lines, ! without a suffix, and @length:binary payloads."""

    def __init__(
        self,
        config: FramingConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config: FramingConfig = config
        self.buffer: bytearray = bytearray()
        self.started: float | None = None
        self.clock: Callable[[], float] = clock

    def reset(self) -> None:
        """Discard the incomplete frame after error or session end."""
        self.buffer.clear()
        self.started = None

    def fail(self, message: str) -> None:
        """Report the original discarded bytes after resetting state."""
        raw = bytes(self.buffer)
        self.reset()
        raise RecoverableFramingError(message, raw)

    def feed(self, data: bytes) -> list[bytes]:
        """Extract lengths before interpreting any newline inside payloads."""
        self.flush()
        self.buffer.extend(data)
        if self.buffer and self.started is None:
            self.started = self.clock()
        if len(self.buffer) > self.config.max_buffer_bytes:
            self.fail("mixed buffer limit")
        frames: list[bytes] = []
        while self.buffer:
            if self.buffer[0] in (10, 13):
                del self.buffer[0]
                continue
            if self.buffer[0] == ord("!"):
                end = 1
            elif self.buffer[0] == ord("@"):
                colon = self.buffer.find(b":")
                if colon < 0:
                    break
                try:
                    size = int(self.buffer[1:colon])
                except ValueError:
                    self.fail("invalid length")
                    return []
                end = colon + 1 + size
                if size < 0 or end > self.config.max_frame_length:
                    self.fail("mixed frame limit")
                if len(self.buffer) < end:
                    break
            else:
                newline = self.buffer.find(b"\n")
                if newline < 0:
                    break
                end = newline
                frame = bytes(self.buffer[:end]).removesuffix(b"\r")
                del self.buffer[: newline + 1]
                frames.append(frame)
                continue
            frames.append(bytes(self.buffer[:end]))
            del self.buffer[:end]
            self.started = self.clock() if self.buffer else None
        if not self.buffer:
            self.started = None
        return frames

    def flush(self) -> list[bytes]:
        """Fail an incomplete frame after a fixed synthetic 100 ms budget."""
        if self.started is not None and self.clock() - self.started >= 0.1:
            self.fail("mixed partial frame timeout")
        return []


def main() -> int:
    """Keep existing text commands and new binary calls on one connection."""
    from examples.qt_app import QCoreApplication
    from examples.virtual_device import VERSION
    from serialforge import DeviceInfo, SerialForge
    from serialforge.advanced import (
        ByteRequest,
        ClosePlan,
        RecoveryPolicy,
        RuntimeConfig,
        SerialConfig,
    )
    from tests.support import FakeBackend, SimulatedDevice, use_fake_backend

    application = QCoreApplication.instance() or QCoreApplication([])
    payload = b"\r\n\x00\xff"
    backend = FakeBackend(
        [
            SimulatedDevice(
                1,
                2,
                port="MEMORY",
                responses={
                    b"Version\r\n": b"Software version 1.02\r\n",
                    b"read\x00\xff": b"NOTE\r\n@4:" + payload + b"@0:!",
                    b"cleanup": b"OK\r\n",
                },
            )
        ]
    )
    forge = SerialForge()
    forge.add_device(
        "mixed",
        baudrates=[115200],
        probe=VERSION,
        commands=[VERSION],
        framing=FramingConfig(factory=MixedFramer),
        serial=SerialConfig(settle_time_s=0),
        runtime=RuntimeConfig(recovery=RecoveryPolicy(enabled=False)),
    )
    forge.frames_received.connect(lambda frames: print("完整帧:", frames))
    with use_fake_backend(backend):
        forge.connect_sync(DeviceInfo(port="MEMORY", model_name="mixed"))
        try:
            print("文本兼容:", forge.send_sync(VERSION).data)
            reply = forge.send_sync(
                ByteRequest(
                    b"read\x00\xff",
                    accept=lambda raw: raw.startswith(b"@"),
                    parser=lambda raw: raw.split(b":", 1)[1],
                    count=2,
                    response_timeout_s=0.5,
                    queue_timeout_s=1.0,
                ),
                wait_timeout_s=2.0,
            )
            assert reply.data == [payload, b""]
            print("精确载荷:", reply.data, "完整:", reply.complete)
            application.processEvents()
        finally:
            closed = forge.close_sync(
                ClosePlan(
                    (
                        ByteRequest(
                            b"cleanup",
                            accept=lambda raw: raw == b"OK",
                            count=1,
                        ),
                    ),
                    timeout_s=1.0,
                    cleanup_timeout_s=0.2,
                )
            )
            print("资源释放:", closed.data[0].released)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
