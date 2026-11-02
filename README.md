# SerialForge

> 基线 commit: `177eac1` + Spec.received（开发工作树，2026-11-02）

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

## 直接从 Spec 订阅命令回复和主动上报

使用 `spec.received.connect(slot)` 直接订阅某条声明，槽函数收到完整的 `Message`，`data` 仍为列表。同一个 Spec 的全部槽都会收到通知；不同设备/业务使用独立的 Spec 对象。

```python
from serialforge import Message, SerialForge

forge = SerialForge(application="core")
model = forge.add_device(
    "controller", baudrates=[115200], probe="PING", probe_pattern="PONG",
)
alarm = model.add(pattern=r"ALARM:(?P<code>\d+)", result_type=int)

def on_alarm(message: Message[int]) -> None:
    print("报警码:", message.data[0])

alarm.received.connect(on_alarm)
# 取消这个槽的订阅：alarm.received.disconnect(on_alarm)
```

声明要在首次扫描/连接前加入型号；信号可以在型号密封后连接或断开。Spec 可以提前声明；首次访问信号需要已创建 Qt 应用并位于主线程。以上代码完成注册与订阅，实际接收还需要连接设备并运行 Qt 事件循环；GUI 使用宿主应用的事件循环，脚本可运行 `QCoreApplication.instance().exec()`。

- 单条回复成功后通知一次，多条回复按声明完成规则成功结束后通知一次汇总；主动上报和流数据逐帧通知。
- 不同设备即使指令文本相同，也建议分别创建 Spec，互不影响；主动复用同一个对象时，其所有槽都会收到消息。`message.spec` 保持原对象身份。
- 扫描探测、失败、超时、取消、`NO_REPLY` 不触发这个信号；当前连接上的初始化、心跳成功回复会触发。
- 声明信号没有额外的主线程交付期限；已成功消息可稍后交付，但旧会话尚未发射的通知会在断开/重连时作废。订阅保留在 Spec 上，不再需要时显式断开槽。
- 单次 `add_done_callback` 仍受本次发送期限约束；同时注册成功闭包和声明信号时，两条途径独立通知，命令终态共享同一 Message。
- `forge.received` 用于非空原始字节日志；`spec.received` 用于解析后的业务消息。两者可以同时使用，详见[完整规则](docs/advanced/stream-events.md)。
