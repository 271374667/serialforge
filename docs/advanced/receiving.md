# 原始接收与日志

> 基线 commit: `7ca2a8b` + 2026-12-23 审查修复（开发工作树）

原始报文用于观察线上字节，解析后的业务消息通过调用结果或 Spec 自身的信号交付。

做上位机软件，界面右侧或底部往往会预留一个大文本框，像串口调试助手一样实时滚动显示“发了什么、收了什么”。

很多初学者自己写信号时，容易把原始字节、解析后的对象、命令结束通知全部塞进同一个 Signal 里。结果就是日志窗口疯狂复读：下位机回了一句 `OK`，日志框里瞬间把原始数据、解析帧、状态变更打印了三四遍，刷屏刷得让人眼晕。

`SerialForge` 门面提供四个观察信号；结构化业务通知仍直接使用每份声明的 `spec.received`。

---

## 四个观察窗口，各看各的

四个门面信号都在 Qt 主线程交付。连接到其他线程 QObject 的槽时，槽的执行线程仍遵循 Qt 连接规则。

| 信号名称 | 参数类型 | 派发时机与用途 |
| --- | --- | --- |
| **`received`** | `Message[Any]` | 收到非空原始数据时触发。默认 LINE 每条完整行一次；做原始报文窗口认准它。 |
| **`raw_sent`** | `bytes` | 串口驱动确认接受的字节。包含握手、探针、心跳与重试；部分写入可能分次报告。 |
| **`connection_state_changed`** | `ConnectionState` | 物理连接状态发生变动（断开、探测中、已连接、失败）。 |
| **`frames_received`** | `tuple[bytes, ...]` | 完整分帧结果的有界批次，包含空帧；混合/二进制协议用它观察通知与未知帧。 |

`raw_sent` 说明软件驱动接受了哪些字节，不是线路分析仪：USB 驱动里可能还有缓冲，而且它不代表设备确认或执行了命令。

> 主线程交付有界：`received` 与声明事件按 `RuntimeConfig.event_queue_high_water`
>（默认 1000）批量排队，主线程长时间不处理事件时丢弃最旧消息；`received` 的丢弃数看
> `stats().dropped_received`，事件的丢弃数并入 `stats().dropped_events`。这是内存保护，
> 无损归档请在校验后自行落盘。

---

## 为什么 `received` 只发非空的原始字节？

这是经过深思熟虑的设计抉择。

当设备发来一串 `TEMP: 25.4\r\n` 时，内部系统其实经历了好几层转化：
1. 物理读到了字节 `b"TEMP: 25.4\r\n"`
2. 定界器剥离换行符，识别出一帧 `TEMP: 25.4`
3. 正则解析器将其转换成数值 `25.4`
4. 对应调用的状态变更为 `OK`

如果每个阶段都去触发一次 `received`，你的日志框就会变成复读机。

因此，**`received` 信号严格只为 `raw_data` 非空的消息放行**：
- 在默认的 `LINE` 行模式下：每当拼装好一行完整的原始文本（末尾保留换行符），就派发一次。
- 在二进制或无换行模式下：只要串口单次 `read()` 读到了非空字节，就原样派发一次。

解析后的数据类、字典和命令状态通过 `send_sync()`、调用句柄、成功闭包或 `spec.received` 交付。上报和流数据通常使用声明信号：

```python
# model 已注册到 forge，声明需在首次扫描/连接前添加。
alarm = model.add(pattern=r"ALARM:(?P<code>\d+)", result_type=int)

def on_alarm(message: Message[int]) -> None:
    print("报警码:", message.data[0], "原始帧:", message.raw_frame)

alarm.received.connect(on_alarm)
```

`forge.received` 的 `raw_data` 保留原始接收定界；声明信号的解析消息看 `data` 与 `raw_frames`，无需自己检查原始字节前缀。完整的触发和重连规则见[声明信号、流式与上报](stream-events.md)。

---

## 5 行代码做一个带颜色的收发终端

有了 `received` 和 `raw_sent`，文本协议的串口监控面板只需要几行：

```python
# 监听发送出去的字节（标记为绿色）
def on_raw_sent(data: bytes):
    text = data.decode("utf-8", "replace")
    self.log_text_edit.appendHtml(f"<span style='color: green;'>&gt;&gt; {text}</span>")

# 监听接收到的原始字节（标记为蓝色）
def on_raw_received(msg: Message[Any]):
    text = msg.raw_data.decode("utf-8", "replace")
    self.log_text_edit.appendHtml(f"<span style='color: blue;'>&lt;&lt; {text}</span>")

# 声明信号
forge.raw_sent.connect(on_raw_sent)
forge.received.connect(on_raw_received)
```
原始接收与发送确认都在 Qt 主线程交付，不需要自己再搭一座线程桥。要显示混合协议的完整帧或空载荷帧，用 `frames_received`：

```python
def on_frames(batch: tuple[bytes, ...]) -> None:
    for frame in batch:
        print(frame.hex(" "))

forge.frames_received.connect(on_frames)
```

这是另一扇观察窗口，不会改变 `received` 原来“仅非空原始数据”的约定。它按批次交付并有界限；如果 GUI 长时间不处理事件，最旧的完整帧可能被丢弃，`forge.stats().dropped_frames` 会留下计数。用于显示和通知分发很合适，做无损归档则请让应用自行落盘或及时消费。

---

## 文件日志与调试记录

如果你需要在客户现场排查偶发通信故障，光靠界面上的文本框是不够的。

通过 `serialforge.advanced.LogConfig`，你可以开启落盘的文件日志：

```python
from pathlib import Path

from serialforge.advanced import LogConfig

log_cfg = LogConfig(
    enabled=True,
    save_to_file=True,
    dir=Path("./logs"),
    max_file_bytes=10 * 1024 * 1024,
    max_files=5,
)

forge = SerialForge(log=log_cfg)
```

库内部使用的是 loguru，默认处于静默状态，不会往控制台胡乱喷大段调试信息。只有当你主动配置或者开启文件日志时，它才会默默记录完整的诊断轨迹。

下一步：[流式与主动上报](stream-events.md)。遇到文本接口接不住的报文，可继续读[原样发送 bytes、完整帧与字节事务](byte-protocols.md)。
