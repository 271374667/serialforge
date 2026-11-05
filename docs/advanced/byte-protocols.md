# 字节协议、恢复与受控关闭

> 基线 commit: `a90875e` 后续（2026-11-05，S4）

`send_sync` / `send_async` 继续使用原端口、队列和调用对象。文本声明照常编码并追加原有终止符；直接传 `bytes` 则逐字节发送，空字节、CR/LF、NUL、非法 UTF-8 都不做转换。

```python
text = forge.send_sync(model.VERSION)  # 现有文本行为与声明身份保持
written = forge.send_sync(b"\x00\xff\r\n")
assert written.sent == b"\x00\xff\r\n"
assert written.ok and not written.complete  # 驱动接受，尚无设备确认
```

排队提交由返回的 `CommandCall` 表示；`raw_sent` 只报告驱动明确接受的字节，部分写入按偏移补齐。`Message.sent` 保存终态时已知接受的前缀。驱动抛出写超时而没有返回接受量时，不推测已经发送了多少。取消可能与驱动完成竞态，终态之后驱动才确认的字节仍经 `raw_sent` 观察；本地取消不表示设备回滚。

## 请求级字节事务

```python
from serialforge.advanced import ByteRequest

request = ByteRequest(
    b"read\x00\xff",
    accept=lambda raw: raw.startswith(b"@"),
    parser=lambda raw: raw.split(b":", 1)[1],
    count=2,
    response_timeout_s=0.5,
    queue_timeout_s=1.0,
)
reply = forge.send_sync(request, wait_timeout_s=2.0, context={"page": "values"})
assert reply.complete
# 两个完整帧即使分别解析为空 bytes，也会得到 [b"", b""]，不是无响应。
```

`ByteRequest[T]` 从 `advanced` 导入，不注册、不临时修改密封的 `DeviceModel`。`accept`、`parser` 与 `until` 接收完整原始字节，运行在后台接收链路，不经过替换式解码；必须有界，不能读写串口、等待其他调用或操作 UI。省略 parser 时返回原帧。回调抛异常会以 `PARSE_ERROR` 结束当前调用，保留原帧、部分值与原因。

完成条件为 count 或 `until(tuple_of_original_frames)`，二者任一满足即成功。省略二者时，至少一帧匹配后按 silence_s 静默完成。显式目标未达到而先静默则是 `IDLE_TIMEOUT`，保留部分响应。`silence_s=None` 禁用静默，此时必须指定 count/until。总协议期限先到仍是失败，不把持续回复误判完整成功。

| 预算 | 起算点 | 终态原因 |
| --- | --- | --- |
| send_async.timeout_s / send_sync.wait_timeout_s（默认 3 秒） | 提交，覆盖排队、写入与响应 | DEADLINE |
| ByteRequest.queue_timeout_s（可选） | 提交，只约束未开始写入的排队 | QUEUE_TIMEOUT |
| ByteRequest.response_timeout_s | 完整请求被驱动接受后 | TOTAL_TIMEOUT |
| ByteRequest.silence_s | 最后一条匹配帧 | IDLE 或 IDLE_TIMEOUT |
| SerialConfig.write_timeout_s | 单次驱动写入 | WRITE_TIMEOUT |

调用期限仍是总上限；要让协议享有完整预算，应用应给调用期限留足排队与写入空间。初始化、探测、恢复还有各自显式预算。无关通知不更新匹配静默时钟。字节事务单在途独占，普通发送不能越过它。收集受 max_frames/max_response_bytes 限制，超限为可解释的失败。

超时、取消与解析失败会启用 `RuntimeConfig.post_timeout_drain_s` 隔离窗；窗内帧仍可观察，但不交给下一事务。无关联号的协议无法可靠区分任意晚到的旧回复，应用需选择足够隔离时长，必要时重新连接。新连接使用全新分帧状态。

## 分帧插件

`FramingConfig(factory=MyFramer)` 的工厂接收当前配置，每次连接读取线程、清理读取线程及每次探测尝试都新建一个实例。插件实现公共 `advanced.ByteFramer`：

```python
class MyFramer:
    def __init__(self, config: FramingConfig) -> None: ...
    def feed(self, data: bytes) -> list[bytes]: ...
    def flush(self) -> list[bytes]: ...
    def reset(self) -> None: ...
```

`feed` 可以输出零帧或多帧，保留半帧；`flush` 在无新字节时也周期执行，负责半帧超时。`reset` 清空状态。实现须执行 config.max_buffer_bytes/max_frame_length，并在错误后恢复可用边界。长度字段必须先完整读到，再按字节长度取载荷；载荷里的换行不是边界。空载荷完整帧与半载荷超时必须分开处理。特殊无行尾完整响应应由插件显式识别。

坏帧恢复后抛 `errors.RecoverableFramingError(message, raw_data)`：字节调用以 PARSE_ERROR 结束并保存残片；接收继续，错误也可从 check_errors 读取，stats().framing_errors 增加。其他插件异常包装为 FramingError，结束当前传输会话，并按恢复策略处理。探测中的分帧失败只跳过候选。工厂异常同样包装。库限制输入批量、输出帧长度和输出总量；插件自身必须有界，库不会强制终止任意 Python 代码。

不传 factory 时，LINE / DELIMITED / LENGTH_PREFIX / SILENCE_GAP 保持原有默认。静默定界适用于协议自身以静默结束的字节，不代替混合协议的长度解析。

## 原始接收与完整帧观察

`received` 保持非空原始接收契约：内置 LINE 为保留行尾的非空完整行，其他模式及自定义插件为非空 read 字节。`frames_received` 新增主线程完整帧批次信号，参数为 `tuple[bytes, ...]`，包含合法空帧；正常连接中的匹配回复、通知、未知帧各观察一次，事务汇总不会再次触发它。关闭清理的回复通过 CloseReport 获取，关闭后旧会话尚未发射的完整帧通知作废。

```python
def on_frames(batch: tuple[bytes, ...]) -> None:
    for raw in batch:
        if is_notification(raw):
            consume_notification(raw)

forge.frames_received.connect(on_frames)
```

每次调用的 Message 是请求结果视图，长期观察是全帧视图。应用从长期观察分发通知，从调用对象消费回复，避免再把结果中的帧广播成第二份事件。主线程堵塞时完整帧队列按 event_queue_high_water 丢弃最旧帧，stats().dropped_frames 可见；不要依赖 GUI 观察做有保证的数据存储。队列过载产生 BUSY 调用终态和 rejected_commands 计数，后台错误溢出也有计数。旧 received/raw_sent 的观察语义保持。

## 恢复策略

```python
from serialforge.advanced import RecoveryPolicy, RuntimeConfig

disabled = RuntimeConfig(recovery=RecoveryPolicy(enabled=False))
bounded = RuntimeConfig(recovery=RecoveryPolicy(
    mode="original_port", total_timeout_s=8.0, max_attempts=4,
    verify_identity=True, run_init=False,
))
# 在 DeviceModel 注册时传 runtime=disabled 或 bounded；首次使用后不能修改。
```

recovery=None 保留原恢复默认。original_port 不沿用设备身份去其他 COM；identity 沿用原身份发现策略。显式策略默认重新验证型号 probe 后才恢复 CONNECTED，run_init 控制恢复时的初始化。总窗口与次数分别约束，次数未设置则沿用 reconnect_max_attempts。关闭/切换会立即取消恢复等待和探测；迟到 open 只回收，不启动接收或初始化。

ByteRequest 和普通 bytes 永不自动重放。旧文本仅在 resend_idempotent=True 且声明 idempotent=True 时沿用安全重放。应用控制初始化内容；不安全写入不能因重连自动重试，调用失败也不等于设备没有执行。

## 受控关闭与所有终态收尾

```python
from serialforge.advanced import ClosePlan

call = forge.close_async(ClosePlan(
    cleanup=(b"application-defined-cleanup",),
    timeout_s=2.0, cleanup_timeout_s=0.4,
))
```

调用立刻拒绝新业务，取消全部正常调用和成功闭包，反复中断正常读写覆盖 Windows 提交竞态。正常 I/O 停止后清空旧输入/取消输出，原连接 worker 使用同一调度器执行清理；清理可用 ByteRequest 等完整应答。整个批次共享 cleanup_timeout_s，且受总期限约束。清理期间新业务仍被拒绝，不会在清理每条命令时重新计算完整关闭时限。

close_sync/close_async 都返回 Message[CloseReport]，后者通过原 CommandCall 保存。成功表示资源释放且清理无失败；清理失败可伴随 released=True，预算耗尽且仍有资源则 released=False。失败仍从调用对象/异常读取，报告位于 `terminal_result().data[0]`，各清理结果在 cleanup_results 中。未释放的线程、句柄和端口租约继续被保留回收，不能销毁持有它们的门面；驱动永不返回时库不会假报释放或 terminate。

重复关闭共享正在执行或已释放的结果。上一次报告未释放时可再次调用 close_async 检查实际回收；显式重新 connect/scan 需有已确认释放的关闭结果。disconnect 保留原立即取消与兼容等待行为，不执行应用清理。

成功闭包仍只在成功且期限内执行，不承担失败或最终收尾。GUI 应保留门面和调用对象，用宿主绑定的 QtCore.QTimer 观察 done；取消、失败及主线程延迟导致闭包过期后也要收尾：

```python
from PySide6.QtCore import QTimer  # 替换为宿主自己的 Qt 绑定
from serialforge.errors import CommandExecutionError

def watch_terminal(call, finish):
    timer = QTimer(forge)
    timer.setInterval(20)
    def poll():
        if not call.done:
            return
        timer.stop()
        try:
            result = call.result()
        except CommandExecutionError as error:
            result = error.result
        finally:
            timer.deleteLater()
        finish(result)  # 成功/失败/取消/回调过期都恢复应用状态
    timer.timeout.connect(poll)
    timer.start()
    return timer

# app 保存这个 timer，直到 poll 收尾。不要只注册成功回调。
watcher = watch_terminal(call, on_close_terminal)
```

## BT Lab 适配边界

不需要访问内部线程或注册表。应用在自身模块提供 U985/U987 分帧工厂及 `decode_frame(raw) -> BLEFrame`，把原 request 封装为：

```python
def request(command_bytes, accept, timeout, silence=0.3):
    rule = ByteRequest(command_bytes,
        accept=lambda raw: accept(decode_frame(raw)), parser=decode_frame,
        response_timeout_s=timeout, silence_s=silence, queue_timeout_s=queue_budget)
    return tuple(forge.send_sync(rule,
        wait_timeout_s=queue_budget + write_budget + timeout).data)
```

适配层 send 使用普通 bytes，同队列完成后返回；on_frame 从 frames_received 处理分类后的通知。BLE 错误帧可纳入 accept 后由应用检查，保留现有 BLECommandError。端口恢复、初始化、关闭清理内容及 DUT/扫描/订阅代次由 BT Lab 决定。本仓库未修改 BT Lab，也未实际执行宿主集成。

可运行的文本兼容及混合协议示例：`uv run python examples/advanced/mixed_protocol.py`。其中插件展示每个长度边界、零长度、非法 UTF-8、无行尾响应和错误恢复；测试还对每个分片边界与故障执行验收。软件通过不代表 Windows 10、物理拔插、睡眠唤醒、TX/RX 回环、DTR/RTS 脉冲或 U985/U987 真机已验收。
