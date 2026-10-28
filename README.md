# SerialForge

面向 Windows 10/11 x64、Python 3.11+ 的 QtCore 串口通讯库，支持 PySide6、PyQt6 和 PyQt5。
声明设备型号和命令后，库负责发现、收发、帧定界、排队、超时及重连。

```powershell
uv add serialforge
# 环境尚未安装 Qt 时，选择一个 extra：
uv add "serialforge[pyside6]"
```

## 扫描、连接与发送

假设设备收到 `PING` 后回复 `PONG`。波特率是串口双方约定的传输速率；探针用请求和回复确认设备身份。

```python
from serialforge import SerialForge, Spec

forge = SerialForge(application="core")
PING = Spec("PING", r"PONG")
model = forge.add_device("controller", baudrates=[115200], probe=PING)
model.add(PING)
try:
    devices = forge.scan_sync()
    if devices:
        forge.connect_sync(devices)  # 非空列表自动取首项
        print(forge.send_sync(PING).data)
finally:
    forge.disconnect()
```

`application="core"` 在没有应用实例时创建并保留 `QCoreApplication`，不会自动执行事件循环。
GUI 项目先创建自己的 Qt 应用，再在主线程构造 `SerialForge()`。
同步方法阻塞调用线程；界面使用 `scan_async`、`connect_async` 和 `send_async`。
句柄的 `add_done_callback` 在 Qt 主线程交付成功结果；失败通过 `result()` 或 `check_errors()` 读取。

## 多型号

每个 `DeviceModel` 保存自己的探针、候选波特率、USB 身份、命令表及初始化序列。
不同型号可以各自声明 `READ?`，发送只使用当前激活型号的声明。
`add_device` 返回型号对象；注册后仍可 `model.add`，首次扫描或连接使用时密封。
密封后要改命令，应重建型号；当前激活型号不能删除，先切换到其他型号再移除旧注册。

扫描端口之间并行，同一端口依次尝试型号，每个端口最多返回一项。
结果的 `model_name` 标记命中型号；`scan_sync(model="controller")` 限定型号，
`connect_sync(model="controller")` 自动发现并连接该型号。
`list_devices()` 只枚举可用端口，不开口、不探测，可在注册型号前使用。

## 从旧门面迁移

| 原入口（已移除） | 新入口 |
| --- | --- |
| `forge.add/remove` | `model.add/remove` |
| `forge.set_init_sequence` | `model.set_init_sequence` |
| `forge.configure`、构造 `profile` | `forge.add_device` 或 `DeviceModel` |
| 扫描时传波特率、探针或 profile | 注册时保存，扫描时仅选 `model` / `mode` / `port` |

## 无硬件示例

```powershell
uv run python examples/simple/first_command.py
uv run python examples/simple/async_callback.py
uv run python examples/advanced/multi_models.py
uv run python examples/advanced/multi_completion.py
uv run python examples/advanced/interactive.py
```

导入包不创建应用、线程、文件或串口，只使用 QtCore。
软件测试不替代硬件验证，M7 真机矩阵仍排队。

[快速开始](docs/beginner/getting-started.md) · [扫描与连接](docs/advanced/scan-connect.md) ·
[声明与响应](docs/advanced/declarations.md) · [API](docs/api.md)
