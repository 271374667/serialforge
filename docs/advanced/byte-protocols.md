# 原始字节、混合协议与安全收尾

> 基线 commit: `9684d42`（2026-11-05）

> 串口助手里，一串十六进制字节看起来只是 `00 FF 0D 0A`。可一旦交给文本接口，CRLF 可能被改写，`FF` 可能变成替代字符，还可能平白多出一截结束符。设备未必喜欢这份热心。

本页从最简单的原样发送开始，再逐步接上完整帧、混合文本/二进制事务、分帧插件，最后收好断线重连和窗口关闭。下面发送片段假定 `forge` 已连接；注册型号、配置分帧与恢复策略的片段则放在首次连接前执行。GUI 先创建自己的 Qt 应用；纯脚本可用 `SerialForge(application="core")`。

## 先认路，再上高速

| 你要处理的情况 | 用哪个入口 |
| --- | --- |
| 文本命令，字符串编码和结束符照常处理 | `Spec` / `DeviceModel.add(...)` |
| 原样写一串字节，不等协议回复 | `forge.send_sync(bytes)` 或 `send_async(bytes)` |
| 按完整字节帧匹配、解析、收集设备回复 | `advanced.ByteRequest` |
| 文本和按声明长度提取的二进制帧混在一条串流 | `advanced.ByteFramer` 工厂 |
| 断线时指定重连策略，退出前发应用自定义清理命令 | `RecoveryPolicy` / `ClosePlan` |

下面先只发送，再增加回复条件；已有型号和文本 Spec 不必迁移。文中的 `show_written`、`is_notification`、`update_telemetry` 是应用自己的显示或分类函数，按需替换。

## 第一步：把字节原样送出去

文本命令继续走熟悉的路：声明里的字符串按型号 `encoding` 编码，发送规则照常处理结束符。只有协议明确要求你负责每一个字节时，才直接传 `bytes`：

```python
payload = b"\x00\xff\r\n"  # NUL、非法 UTF-8、CR、LF 都是载荷
message = forge.send_sync(payload)

assert message.ok               # 驱动接受了发送
assert not message.complete     # 这不代表设备已经确认收到
assert message.sent == payload  # 不解码、不 strip、不加行尾
```

这条路不会查命令注册表，也不会替你加结束符。设备要 `CRLF`，就把 `b"\r\n"` 写进 bytes；设备不要，就别加。

如果十六进制来自输入框，可先用 `bytes.fromhex("00 FF 0D 0A")` 转成 bytes。直接发字符串 `"00 FF"`，设备收到的会是字符 `0`、`0`、空格、`F`、`F`；它没有义务替人类脑补十六进制。

GUI 不想在按钮槽里等串口时，用同一个异步入口：

```python
call = forge.send_async(payload)
call.add_done_callback(lambda message: show_written(message.sent))
```

`send_async` 默认 3 秒期限，文本用法不变。`raw_sent` 只报告驱动明确接受的字节；驱动分段接受时，它可能分几次发出。它不是“设备已执行”的回执，USB 驱动的缓冲也不等于数据已经从物理 TX 脚发完。提交用返回的 `CommandCall` 表示，设备确认则要等符合协议的响应。

部分写入会从确认过的位置继续；驱动返回 0、写超时或断线时，调用进入失败终态。`Message.sent` 保存当时已知被驱动接受的前缀。若取消正好撞上驱动完成，随后到达的 `raw_sent` 观察仍可能表明驱动接受了字节；本地取消不能让设备把已经收到的命令当作没发生。

## 第二步：从字节流里认出完整帧 {: #byte-framer }

串口没有“消息边界”这根线。设备可以把一帧拆成好几次 `read()`，也可以把三帧粘在一次 `read()` 里。SerialForge 已经有 `LINE`、`DELIMITED`、`LENGTH_PREFIX` 和 `SILENCE_GAP` 四种常规定界；它们的默认行为保持原样。

如果协议一边发文字、一边按长度塞二进制值，或有一条不带行尾的特殊回复，就在首次连接前配置分帧工厂。下面沿用仓库演示的规则：`@4:` 后面精确跟 4 个载荷字节，`@0:` 表示空值，`!` 是一条完整的无行尾响应，其余文本按行结束。

```python
from serialforge import SerialForge, Spec
from serialforge.advanced import FramingConfig

# 仓库里的可运行演示插件；自己的项目请换成本地协议实现。
from examples.advanced.mixed_protocol import MixedFramer

forge = SerialForge(application="core")
VERSION = Spec("Version", r"Software version (?P<version>\d+\.\d+)")
model = forge.add_device(
    "controller",
    baudrates=[115200],
    probe=VERSION,
    framing=FramingConfig(factory=MixedFramer),
)
```

工厂每次遇到新连接、探测尝试或接收线程，都会创建一份新解析状态。不要把同一个已经开始工作的 framer 实例塞进两个会话里；那样半截报文也会跟着串门。

插件实现 `advanced.ByteFramer` 这三个方法。下面只展示接口形状；真正注册的是上一段导入的完整实现，别把三个省略号当解析器寄给设备：

```python
class MixedFramer:
    def __init__(self, config: FramingConfig) -> None:
        ...

    def feed(self, data: bytes) -> list[bytes]:
        ...

    def flush(self) -> list[bytes]:
        ...

    def reset(self) -> None:
        ...
```

`feed()` 要保留半帧，并一次交出所有已完成帧；`flush()` 会在没有新字节时定期调用，方便给卡在半路的报文计时；`reset()` 则在会话边界清空残留。解析器应先读完整的长度头，再按声明长度提取载荷。长度为零可以是合法空值，不能和“还没收完整”混为一谈。载荷中间的 CR/LF 也是数据，不能因为它看起来很像标点就提前断句。

分帧器要遵守 `max_buffer_bytes` 和 `max_frame_length`，解析计算也必须有界。错误分两种：

- 插件已经重新找到边界时，抛 `serialforge.errors.RecoverableFramingError(message, raw_data)`。当前字节事务失败并保留残片，接收线程继续听下一帧。
- 插件抛出其他异常时，库将其作为致命分帧错误结束本次会话，再按恢复策略处理。探测阶段仍按候选失败跳过。

即使你写了一个需要按长度分帧的协议，也不必把它伪装成 `SILENCE_GAP`。安静一会儿只能说明线路停顿了，不能替设备数清楚载荷长度。

上面的 `MixedFramer` 由仓库示例提供，不是库内置的设备协议。完整实现、运行命令与输出见[混合协议示例](examples.md#mixed-protocol)。自建插件只需满足 `ByteFramer` 协议，无需继承特定基类。

## 第三步：按完整字节帧等回复

若请求和回复都不是普通文本，不要注册一个临时 Spec、改写已密封型号，或先用 `errors="replace"` 把证据擦掉再尝试解码。沿用上一节的 `MixedFramer`，用 `ByteRequest[T]` 把本次事务的规矩放在调用旁边。下面发给演示虚拟设备；真实设备请替换请求和匹配规则：

```python
from serialforge.advanced import ByteRequest

read_value = ByteRequest(
    request=b"read\x00\xff",            # 与演示虚拟设备的请求一致
    accept=lambda raw: raw.startswith(b"@"),
    parser=lambda raw: raw.partition(b":")[2],
    count=2,
    response_timeout_s=0.8,
    queue_timeout_s=0.5,
)
message = forge.send_sync(read_value, wait_timeout_s=2.0)

assert message.complete
assert message.data == [b"\r\n\x00\xff", b""]
value = message.data[0]       # bytes；不会偷偷变成 str
frame = message.raw_frames[0] # b"@4:\r\n\x00\xff"
```

`accept` 和 `parser` 收到的是分帧器交出的完整 `bytes`。没提供 `parser` 时，解析结果就是原始帧本身。`accept`、`parser`、`until` 都运行在后台接收链路，不应访问界面、等待其他任务或再次操作串口；把它们当成一小段快速的纯解析代码。

上面的调用需要两帧。演示设备会夹进一条 `NOTE` 和一个 `!`，但只有 `@` 开头的值帧会被这次事务认领。型号即使已经密封，也能直接执行这个请求，不需要重新注册命令。

### 一条请求收集多帧

另一种常见文本响应会先发多条 `VALUE:`，最后用 `END` 报到齐；此例假定设备手册采用这种回复。让 `accept` 认出回复，再用 `count`、`until` 或匹配帧静默来决定什么时候收工：

```python
reply = ByteRequest(
    request=b"READ ALL",
    accept=lambda raw: raw.startswith(b"VALUE:") or raw == b"END",
    parser=lambda raw: raw,
    until=lambda frames: frames[-1] == b"END",
    silence_s=0.25,
    response_timeout_s=2.0,
)
message = forge.send_sync(reply, wait_timeout_s=3.0)
```

收到 `END` 就成功；如果只收到两条 `VALUE`，接着安静下来，调用以 `IDLE_TIMEOUT` 失败，但部分帧仍保存在结果中。`count` 和 `until` 任一满足就能成功，不必把两张签到表都填满。省略二者时，至少收到一条匹配帧后，匹配帧之间安静 `silence_s` 即成功。`silence_s=None` 会关闭静默完成，因此必须另设 `count` 或 `until`。

空值不是无响应：例如长度头声明零字节并正常结束，插件交出完整帧，`parser` 可以返回 `b""`，成功结果里会有 `[b""]`。反之，如果只有半个长度头或半个载荷，插件超时并报告残片；如果一帧都没收到，`raw_frames` 则为空。区分无响应、空值和半帧，要一起看 `status`、`complete`、`completion_reason` 与 `raw_frames`，别只问 `bool(data)`。

字节事务和普通发送共用端口所有权、队列和取消机制。单在途事务是独占的，后续普通发送排队等候。只有 `accept` 认领的帧会重置回复静默时钟；夹进来的通知照常进入长期观察，不会让请求一直“再等一下”。

### 解析失败时，也有结果可查

`accept` / `parser` / `until` 抛出异常会让当前请求以 `PARSE_ERROR` 结束。已经收到的原始帧、部分值、发送字节和 `context` 都保留，不会只剩一句“解析失败”。

```python
from serialforge.errors import CommandExecutionError

try:
    message = forge.send_sync(read_value, wait_timeout_s=2.0)
except CommandExecutionError as error:
    message = error.result
    print(message.completion_reason, message.raw_frames, message.data)
```

字节请求没有临时 Spec，所以结果的 `spec` 为 `None`。应用用 `context` 或自己保存的调用对象关联业务即可。收集默认最多 256 帧、262144 字节，空帧也计入限额；需要调整时显式设置 `max_frames` / `max_response_bytes`，超限会失败并保留当时现场。

## 几个钟，各自管一段路

串口超时最容易变成一锅粥。下面每个预算都有自己的起点：

| 设置 | 从哪里开始计时 | 管什么 |
| --- | --- | --- |
| `send_async(timeout_s=3.0)` | 调用提交时 | 默认总期限，覆盖排队、写入和响应 |
| `send_sync(wait_timeout_s=3.0)` | 调用提交时 | 同步调用的总等待期限 |
| `ByteRequest.queue_timeout_s` | 调用提交时 | 可选排队期限，只管还没开始写的请求 |
| `ByteRequest.response_timeout_s` | 请求完整写入后 | 协议响应总期限 |
| `ByteRequest.silence_s` | 最后一条匹配帧后 | 匹配帧静默完成条件 |
| `SerialConfig.write_timeout_s` | 每次驱动写入时 | 单次驱动阻塞上限 |

`ByteRequest` 的协议总预算默认 4 秒，调用总期限仍默认 3 秒；要用足更长的协议预算，调用时记得一起放宽。总调用期限仍是总上限；如果调用期限只有 3 秒，就不能指望排了 2.8 秒队后再独享完整 4 秒协议预算。把总期限留够，或明确调大调用期限。独占请求超时后，`post_timeout_drain_s` 会隔离可能的迟到回复。协议没有关联编号时，任意久以后到达的回复无法被库可靠辨认为旧回复；需要更长隔离时长或重新连接。

## 回复与通知：两份名单，不要双重点名

普通 `forge.received` 面向原始 RX 观察：只发非空原始数据；默认 LINE 保留完整行及行尾。新的 `forge.frames_received` 面向已经分好的完整帧，主线程收到批次 `tuple[bytes, ...]`，允许其中有合法空帧：

```python
def on_frames(batch: tuple[bytes, ...]) -> None:
    for raw in batch:
        if is_notification(raw):
            update_telemetry(raw)

forge.frames_received.connect(on_frames)
```

一条完整帧只进这个长期观察一次，即使它同时是事务回复也一样。事务自己的回复另从 `message.raw_frames` 和 `message.data` 读取；不要再把事务结果广播一遍当作通知。关闭清理阶段收到的回复放在关闭报告里。门面信号和成功回调在 Qt 主线程交付，应用仍须运行 Qt 事件循环。

如果主线程忙到观察队列装满，库会丢弃最旧帧，`forge.stats().dropped_frames` 会记数；
`received` 与事件通知批次也有同样的有界保护，丢弃分别计入 `dropped_received` 与 `dropped_events`。因此这个信号适合刷新界面、分发业务通知，不是保证无损的协议存档。队列请求被过载拒绝时，调用会以 `BUSY` 结束，`rejected_commands` 会记数。错误队列溢出的数量可从 `dropped_background_errors` 查看。

## 恢复时，要不要回原来的设备？

不设置 `recovery` 时，保留现有默认恢复行为。若应用有明确策略，把 `RecoveryPolicy` 放进型号的 `RuntimeConfig`，并在型号注册时交给 `DeviceModel`：

```python
from serialforge.advanced import RecoveryPolicy, RuntimeConfig

runtime = RuntimeConfig(
    recovery=RecoveryPolicy(
        enabled=True,
        mode="original_port",
        total_timeout_s=8.0,
        max_attempts=4,
        verify_identity=True,
        run_init=False,
    )
)
model = forge.add_device(
    "controller", baudrates=[115200], probe=VERSION, runtime=runtime
)
```

`enabled=False` 表示断线后不自动恢复；`original_port` 只尝试原 COM，`identity` 沿用身份发现策略。总时间窗和尝试次数分别生效，不能拿次数冒充时间窗。`total_timeout_s=None` 不额外限制总窗，`max_attempts=None` 沿用型号 runtime 的 `reconnect_max_attempts`。显式策略默认在恢复后重新验证型号 probe；`run_init` 控制恢复时是否执行型号初始化序列。连接关闭或切换会取消等待与探测，迟到打开的句柄只会被回收。

普通 bytes 和 `ByteRequest` 绝不会自动重放，因为库不知道它们是不是“再按一次就扣两次钱”的写入。文本命令只有在 `resend_idempotent=True` 且声明 `idempotent=True` 时，才遵循已有的安全重试规则。

## 关程序前，先收尾再松手 {: #controlled-close }

`disconnect()` 仍然提供兼容的立即取消关闭。若要先取消业务，再发送由应用指定的安全收尾命令，使用 `ClosePlan`：

```python
from serialforge.advanced import ByteRequest, ClosePlan

# 假定设备手册要求下列命令；bytes中的结束符也由应用负责。
plan = ClosePlan(
    cleanup=(
        ByteRequest(
            b"STOP\r\n",
            accept=lambda raw: raw == b"STOPPED",
            count=1,
        ),
        b"DISCONNECT\r\n",
    ),
    timeout_s=2.0,
    cleanup_timeout_s=0.5,
)
```

顺序是：拒绝新业务、取消排队与在途调用、打断正常读写、在同一通讯调度器上运行清理批次，最后回收线程和串口。整批命令共享半秒清理预算；不是每条命令都另送一只新沙漏。库不知道 `STOP` 或 `DISCONNECT` 是什么，内容完全由应用提供，也不会自动重放不安全写入。

### GUI 里异步关门

窗口线程不必堵在门口等。异步发起关闭，轮询调用句柄的终态，无论成功、清理失败、取消还是期限到，都把应用状态收好：

```python
from PySide6.QtCore import QTimer  # 换成宿主正在使用的 Qt 绑定
from serialforge.errors import CommandExecutionError

close_call = forge.close_async(plan)
close_timer = QTimer(forge)
close_timer.setInterval(20)

def check_close() -> None:
    if not close_call.done:
        return
    close_timer.stop()
    try:
        message = close_call.result()
    except CommandExecutionError as error:
        message = error.result  # 失败也能读 CloseReport 与清理结果
    report = message.data[0]
    try:
        if report.released:
            finish_window_close(report)  # 应用函数：释放UI/展示清理失败信息
        else:
            show_close_error(report.error_message)  # 保留forge，待资源回收
    finally:
        close_timer.deleteLater()

close_timer.timeout.connect(check_close)
close_timer.start()
```

上例的 `finish_window_close` / `show_close_error` 是应用自己的界面逻辑，`close_call`、`close_timer` 和 `forge` 应由窗口或控制器保留。没有清理命令时，也可以直接 `forge.close_async()`。

`report.released` 只在线程、句柄和租约确实释放时为真。若为假，库会保留资源继续回收，不会为了给按钮一个好看的绿色勾号就谎报已经关闭。清理失败也可能同时 `released=True`，请检查 `report.error_message` 与 `report.cleanup_results`。`close_sync(plan)` 使用同一报告，但会阻塞调用它的线程，GUI 主线程请选 `close_async`。

重复调用 `close_async` 会复用正在进行或已经报告释放的关闭调用；若上次 `released=False`，可稍后再次发起关闭检查实际回收。确认释放后才能显式 `connect/scan` 开启新会话。`close_call.cancel()` 会中止清理并抑制成功闭包，但资源回收仍会继续。

`CommandCall.add_done_callback()` 仍只为成功结果工作，且只在期限内执行。如果界面可能先关，别只注册成功闭包；要么像上面一样观察 `done/result()`，要么确保应用妥善保留关闭调用，直到报告被消费。

## BT Lab 的后续接法

U985/U987 的具体头格式、长度字段和 `BLEFrame` 仍留在 BT Lab。后续适配时，把应用自己的 framer 工厂交给 `FramingConfig`，用同一 `decode_frame(raw)` 在 `ByteRequest.accept/parser` 中做匹配和解释，再从 `frames_received` 分发通知。现有 `request(command_bytes, accept, timeout, silence)` 可以对应成一个 `ByteRequest`，`send(bytes)` 则走直接字节发送；扫描、订阅恢复与业务清理继续由 BT Lab 决定。

完整混合协议示例可以这样运行：

```powershell
uv run python examples/advanced/mixed_protocol.py
```

它使用内存假设备，不需要找 COM 口、接跳线或说服实验室里最贵的设备配合演示。此示例和三绑定软件测试不能代替 Windows 10、U985/U987 真机、物理 TX/RX 回环、拔插、睡眠唤醒或 DTR/RTS 脉冲验收。
