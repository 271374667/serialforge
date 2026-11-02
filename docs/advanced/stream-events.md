# 声明信号、流式与主动上报

> 基线 commit: `4573487`（2026-11-02）

本页的 `model` 是 `forge.add_device(...)` 返回的型号；命令在首次扫描/连接前装配。

> 普通命令是“问答”，流式采集是“开水龙头”，而主动上报是“设备突然自己按了门铃”。

绝大多数指令是回合制的：你问一嘴，设备答一嘴。但工业现场往往有两种打破回合制的特殊情况：
1. **持续采样（流式，`STREAM`）**：上位机发一句 `START_ADC`，下位机立刻以每秒 50 次的速度源源不断灌波形数据过来。
2. **紧急通知（主动上报，`EVENT`）**：上位机什么都没问，但下位机检测到电机过载，突然自己往串口塞了一句 `ALARM: OVERHEAT`。

SerialForge 为这两种非回合制场景提供了原生的处理模型。

## 先选结果入口

| 入口 | 接收内容 | 适用方式 |
| --- | --- | --- |
| `forge.bind(spec).received` | 此实例、此声明的完整解析 `Message[T]` | 持续订阅某条命令、主动上报或流帧 |
| `call.add_done_callback(...)` | 本次成功调用的 Message，须在发送期限内启动回调 | 某次按钮操作的就地闭包 |
| `call.result()` / `send_sync(...)` | 成功结果，失败抛异常 | 主动读取或同步脚本 |
| `forge.received` | 含非空 `raw_data` 的原始接收 Message | 收发日志、未知帧排查 |

`forge.bind(spec)` 返回一个 `BoundSpec[T]`（具名类型在 `serialforge.advanced`）。它拥有标准 Qt `received` 信号，支持 `.connect()` / `.disconnect()`，可以连接普通函数、lambda 和 Qt 槽。

`bind` 在 Qt 主线程调用；声明必须已经注册在这个实例的某个型号里。重复绑定返回同一对象，`binding.spec is spec`。型号密封后仍可以订阅，协议声明无需重建。

| 来源 | 通知次数与 category |
| --- | --- |
| SINGLE | 成功完成后一次，COMMAND_RESULT |
| MULTI | 按声明完成规则成功结束后一次汇总，COMMAND_RESULT |
| 主动上报 | 每条匹配并解析成功的 DEVICE_EVENT |
| STREAM | 每个匹配并解析成功的 STREAM_FRAME |
| 当前设备的初始化、心跳 | 对应声明的成功回复同样通知 |
| 候选探测、NO_REPLY、RAW、未知帧 | 不发绑定信号 |
| 失败、超时、取消、解析错误 | 不发成功通知；错误仍从调用对象或 check_errors 获取 |

MULTI 使用 LEGACY 时，未收齐但按空闲返回 OK 的部分结果也会通知，需查看 `message.complete`。需要确保收齐时使用 `MultiCompletion.STRICT`。

命令成功消息与调用对象、成功闭包共享同一 Message；同时订阅两种通知会分别执行，业务自行选择用途。主动上报和流帧的 `status=NONE`、`ok=False` 表示它不是命令终态，不能用 `if not message.ok` 把这些有效数据过滤掉。

---

## 1. 流式采集（STREAM）：开水龙头容易，关水龙头要有讲究

流式命令必须通过异步接口 `send_async` 发出，传入的 `timeout_s` 代表**你打算采集的最长时间**：

```python
from serialforge import Message, ResponseMode
from serialforge.advanced import CommandPriority

# 声明流式指令
START_STREAM = model.add("START_STREAM", r"ADC:\s*(?P<val>\d+)", result_type=int, mode=ResponseMode.STREAM)
STOP_STREAM = model.add("STOP", mode=ResponseMode.NO_REPLY)

# 先订阅，再发送；每个 Message.data 是单元素列表。
def on_data_arrived(message: Message[int]) -> None:
    print("波形数据:", message.data[0])
    print("原始帧:", message.raw_frame)

forge.bind(START_STREAM).received.connect(on_data_arrived)

# 完成型号装配并连接设备后，发起最多 60 秒的流式调用。
ticket = forge.send_async(START_STREAM, timeout_s=60.0)
```

### 停流时的“双重关停法则”（至关重要！）
想要提前结束采集，代码里必须完成两个动作：

```python
# 第一步：发指令给设备，让硬件停下来（使用 URGENT 优先级插队，且 NO_REPLY 不等回复）
stop_call = forge.send_async(STOP_STREAM, priority=CommandPriority.URGENT)

# 第二步：在停机发出去后，叫停上位机本地的等待任务
stop_call.add_done_callback(lambda _: ticket.cancel())
```

为什么必须两个都做？
- **只发硬件停机命令，不 cancel 本地句柄**：硬件倒是闭嘴了，但上位机这边的 `ticket` 还在傻傻等满 60 秒才算结束。
- **只调本地 `ticket.cancel()`，不给硬件发停机命令**：上位机自己塞住耳朵不听了，但硬件单片机还在狂吐字节。这些无家可归的残余字节会污染你下一条发出的正常指令！

具体停止指令和顺序由设备协议决定。上面的 `STOP` 需要确实适用于你的设备；`NO_REPLY` 成功仅代表写入被驱动接受，不是设备停流确认。流式调用的取消终态从 `ticket.terminal_result()` 读取，不通过绑定成功信号重复通知。

---

## 2. 主动上报：没有 request，只有 pattern

很多智能设备具备自我保护逻辑，例如高温警报、限位开关触发、低电量提醒。这些通知随时可能从下位机冒出来。

在 SerialForge 里，声明一个主动上报只需要**提供 `pattern`，省略 `request`**：

```python
# 声明一个由设备自发推送的报警事件
TEMP_ALARM = model.add(
    pattern=r"ALARM:\s*(?P<sensor>\w+)\s+(?P<temp>[\d\.]+)",
    result_type=dict,
)

def on_alarm(message: Message[dict[str, str]]) -> None:
    alarm = message.data[0]
    print("传感器:", alarm["sensor"], "温度:", alarm["temp"])

forge.bind(TEMP_ALARM).received.connect(on_alarm)
```

匹配到 `TEMP_ALARM` 后库会自动路由到 `on_alarm`，不需要自己解析原始日志或检查命令名。事件无需发送；设备上报时触发。`result_type=dict` 的捕获值保持字符串，需要强类型字段时可用数据类或自定义 parser。

## 3. 多台设备共享声明

同一个 Spec 可以注册到多个实例，信号由各自的绑定对象持有。假定宿主已经创建 Qt 应用：

```python
from serialforge import SerialForge, Spec

ALARM = Spec(pattern=r"ALARM:(?P<code>\d+)", result_type=int)
forge_a, forge_b = SerialForge(), SerialForge()
for owner in (forge_a, forge_b):
    device_model = owner.add_device(
        "controller", baudrates=[115200], probe="PING", probe_pattern="PONG",
    )
    device_model.add(ALARM)

forge_a.bind(ALARM).received.connect(lambda msg: print("设备 A:", msg.data))
forge_b.bind(ALARM).received.connect(lambda msg: print("设备 B:", msg.data))
```

两个实例分别连接目标设备后，各自只发射所属连接的消息。`message.spec` 都仍是原来的 `ALARM`，不复制声明；`Spec` 本身没有共享的 `received` 信号。

## 4. 期限、线程与重连

- 需要 Qt 事件循环。库在应用主线程排队发射；普通函数和主线程槽可以处理界面数据，其他线程 QObject 的槽按 Qt 连接类型执行。
- 协议执行仍受发送总期限与声明时限约束。已成功的消息没有额外 UI 投递期限，只要会话有效，主线程恢复后仍可发射；`add_done_callback` 继续遵守本次发送截止时间。
- 绑定只订阅后续通知，不补发历史结果；断开/重连使旧会话尚未发射的通知作废，并清理底层缓存。绑定和槽连接保留，自动重连后继续接收。
- 绑定跟随 SerialForge 实例。实例主动改接另一台物理设备时，显式断开不再适用的槽；一个实例固定负责一个目标设备更便于管理。
- `binding.received.disconnect(slot)` 解除某个槽；`call.cancel()` 取消单次调用，不解除长期订阅。窗口关闭后不再需要的订阅应主动断开。
- 已经发射给其他线程的 Qt 排队槽遵循原生 Qt 交付规则，库不能撤回已发出的信号。槽异常也按宿主 Qt 绑定的规则处理。

```python
binding = forge.bind(TEMP_ALARM)
binding.received.disconnect(on_alarm)
```

原有匹配优先级保持：命令响应、流帧、事件按协议匹配处理，不将一帧广播给所有相似 pattern。回复与上报格式相同时，应由设备协议提供可区分的标记。

### 高频数据刷新 UI 的防卡秘诀
如果下位机以每秒 500 次的速度狂发数据，**千万不要在每次收到数据时直接调 `label.setText()` 或重绘曲线**！

Qt 的主线程虽然很强，但如果每秒钟被塞进几百个绘制事件，事件队列会被塞爆，界面会以肉眼可见的速度变慢变卡。

**正确的姿势是“数据油水分离”**：
- 回调收到数据后，只负责往一个 Python `deque`（双端队列）或者数组里压数据，不碰界面；
- 启动一个 30ms 触发一次（约 30 FPS）的 `QTimer`，每次定时器跳动时，从队列里取出这一批数据统一刷新图表。

批量刷新能减少绘制开销。底层事件缓存仍受 `RuntimeConfig.event_queue_high_water` 限制，溢出计入 `forge.stats().dropped_events`；绑定信号不新增无损队列或背压保证，持续高频数据需要按实际吞吐验证。

可运行的无硬件示例见[完整示例](examples.md)，其中 `async_callbacks.py` 同时展示成功闭包、结构化流帧和主动上报。

下一步：[接收定界与编码](framing.md)
