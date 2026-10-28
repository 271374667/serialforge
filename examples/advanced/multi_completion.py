"""展示严格多行、部分结果和显式空闲完成；不访问真实串口。

运行：uv run python examples/advanced/multi_completion.py
示例的 Qt 垫片供三绑定 CI 使用；实际项目直接从宿主 Qt 绑定导入应用。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from examples.qt_app import QCoreApplication
from examples.virtual_device import VERSION, VirtualDevice
from serialforge import ResponseMode, SerialForge, Spec
from serialforge.advanced import MultiCompletion, SerialConfig
from serialforge.errors import CommandTimeoutError


def main() -> int:
    """对三帧虚拟回复分别使用严格计数、缺帧计数和空闲策略。"""
    _application = QCoreApplication.instance() or QCoreApplication([])
    device = VirtualDevice()
    with device.attached():
        forge = SerialForge()
        try:
            for completion, count in (
                (MultiCompletion.STRICT, 3),
                (MultiCompletion.STRICT, 4),
                (MultiCompletion.IDLE, -1),
            ):
                model = forge.add_device(
                    f"{completion.value}-{count}",
                    baudrates=[device.baud_rate],
                    probe=VERSION,
                    vid_pid=device.vid_pid,
                    serial=SerialConfig(settle_time_s=0),
                )
                query = model.add(
                    Spec(
                        "ReadAll",
                        r"VALUE (?P<value>\d+)",
                        int,
                        mode=ResponseMode.MULTI,
                        count=count,
                        completion=completion,
                        idle_timeout_s=0.05,
                    )
                )
                forge.connect_sync(model=model.name)
                try:
                    result = forge.send_sync(query)
                except CommandTimeoutError as error:
                    result = error.result
                print(
                    f"{completion}: status={result.status}, "
                    f"reason={result.completion_reason}, "
                    f"complete={result.complete}, data={result.data}"
                )
        finally:
            forge.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
