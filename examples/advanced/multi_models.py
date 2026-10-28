"""演示同名请求分属不同型号、配对扫描和型号切换；无需硬件。

运行：uv run python examples/advanced/multi_models.py
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from serialforge import SerialForge
from serialforge.advanced import RuntimeConfig, SerialConfig
from tests.support import FakeBackend, SimulatedDevice, use_fake_backend


def main() -> int:
    """扫描两种设备，并分别装载它们的 READ? 声明。"""
    forge = SerialForge(
        application="core", runtime=RuntimeConfig(probe_model_timeout_s=0.2)
    )
    pump = forge.add_device(
        "pump",
        baudrates=[9600],
        probe="PUMP?",
        probe_pattern="PUMP",
        serial=SerialConfig(settle_time_s=0),
    )
    pump_read = pump.add("READ?", r"FLOW:(?P<value>\d+)", int)
    sensor = forge.add_device(
        "sensor",
        baudrates=[115200],
        probe="SENSOR?",
        probe_pattern="SENSOR",
        serial=SerialConfig(settle_time_s=0),
    )
    sensor_read = sensor.add("READ?", r"TEMP:(?P<value>\d+)", int)
    backend = FakeBackend(
        [
            SimulatedDevice(
                None,
                None,
                port="PUMP",
                baudrate=9600,
                responses={
                    b"PUMP?\r\n": b"PUMP\r\n",
                    b"READ?\r\n": b"FLOW:12\r\n",
                },
            ),
            SimulatedDevice(
                None,
                None,
                port="SENSOR",
                baudrate=115200,
                responses={
                    b"SENSOR?\r\n": b"SENSOR\r\n",
                    b"READ?\r\n": b"TEMP:23\r\n",
                },
            ),
        ]
    )
    with use_fake_backend(backend):
        try:
            found = forge.scan_sync()
            assert {item.model_name for item in found} == {"pump", "sensor"}
            for device in found:
                forge.connect_sync(device)
                spec = pump_read if forge.model_name == "pump" else sensor_read
                message = forge.send_sync(spec)
                assert message.spec is spec
                print(f"{device.port}: {forge.model_name} = {message.data}")
        finally:
            forge.disconnect()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
