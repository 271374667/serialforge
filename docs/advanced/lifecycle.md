# 生命周期与重连

> 基线 commit: `fd434c7`（2026-11-02）

> 正常的通信像开店：早晨开门营业、白天招待客人、晚上打烊锁门；意外断线就像遭遇断电，关键在于电来了之后能不能自己爬起来。

编写稳健的工业上位机，最考验功力的往往不是正常工作时的流程，而是异常与退出的善后处理：
- 用户点了右上角的红叉关闭窗口，后台线程会不会变成僵尸进程赖在任务管理器里？
- 工人踢了一脚工控机的机箱，USB 串口松了一下又弹回去，软件能不能自己重新连上？
- 软件刚连上板子，需要先发 3 条初始化配置指令，怎么确保每次重连后这 3 条命令都能自动补发？

---

## 优雅退场：`disconnect()` 的讲究

在传统的 `pyserial` 代码里，关闭窗口时如果不小心，很容易因为后台读写线程没退出，导致端口被占用锁死，下次再打开软件就会提示“拒绝访问（Access Denied）”。

SerialForge 在这方面做了严格的双重防护：

1. **自动挂载 Qt 退出事件**：
   在创建门面时，库会把内部清理接到 `app.aboutToQuit`，覆盖 Qt 正常退出路径。强制结束进程或断电时不保证执行退出清理。
2. **在窗口 `closeEvent` 中主动关闭**：
   ```python
   def closeEvent(self, event):
       # disconnect() 是线程安全的，且可重复安全调用
       # 它会通知所有后台工作线程撤退，并安全等待串口物理句柄释放
       self.forge.disconnect()
       super().closeEvent(event)
   ```

`disconnect()` 会等待后台回收；清理失败时会抛异常，调用方应处理失败，不能假定一次退出请求必然完成物理资源回收。

## 绑定订阅在断开与重连时的行为

`spec.received` 的槽连接与串口会话分开管理：

- 正常断开、准备扫描、连接失败或进入自动重连时，旧会话尚未发射的成功通知作废，底层缓存的旧上报/流帧也会清理。
- Spec 和 `.connect(slot)` 保留；重新连接后沿用同一 Spec，不需要反复添加同一个槽。
- 已成功消息在会话有效时允许主线程延后处理，没有额外 UI 交付期限；单次 `add_done_callback` 的期限保持不变。
- 槽连接跟随 Spec，单个连接断开不会清除声明的槽。不同业务建议分别创建声明；如果显式共享同一 Spec，另一个有效连接仍能向其全部槽通知。
- 隔离截至库发射信号前；已经发射到其他线程的 Qt 排队槽由 Qt 按连接规则交付。

关闭窗口时，若连接实例还会继续使用，应解除该窗口的长期订阅：

```python
self.ALARM.received.disconnect(self.on_alarm)
# 取消某个单次调用不会解除这条长期订阅。
self.pending_call.cancel()
```

---

## 一套标准的生命周期流程

一个成熟的上位机界面，通常遵循这样的生命周期节奏：

```text
1. 软件启动 ───▶ 创建 QApplication ───▶ 创建 SerialForge ───▶ 集中声明 Spec 命令
                                                                      │
2. 用户点击连接 ───▶ forge.scan_async() ───▶ 闭包中 forge.connect_async()
                                                       │
3. 业务通讯 ◀──────────────────────────────────────────┘
      ├── 发送控制指令: forge.send_async().add_done_callback(...)
      ├── 订阅解析结果: spec.received.connect(...)
      ├── 观察收发数据: forge.received.connect(...) / forge.raw_sent.connect(...)
      └── 监控连接状态: forge.connection_state_changed.connect(...)
                               │
4. 退出或断线 ───▶ forge.disconnect() ───▶ 物理资源完全归还系统
```

---

## 掉线重连与健康心跳

### 1. 监听连接状态变化
不要在界面上开个定时器去猜设备还在不在。直接监听 `connection_state_changed` 信号：

```python
from serialforge.enums import ConnectionState

def on_state_changed(state: ConnectionState):
    if state == ConnectionState.CONNECTED:
        self.status_icon.setStyleSheet("background-color: green;")
        self.status_text.setText("设备在线")
    elif state == ConnectionState.DISCONNECTED:
        self.status_icon.setStyleSheet("background-color: gray;")
        self.status_text.setText("已断开")
    elif state == ConnectionState.PROBING:
        self.status_text.setText("正在尝试重连...")
    elif state == ConnectionState.FAILED:
        self.status_icon.setStyleSheet("background-color: red;")
        self.status_text.setText("连接失败")

forge.connection_state_changed.connect(on_state_changed)
```

### 2. 健康心跳（Heartbeat）
如果设备长时间不说话，你怎么知道线有没有被拔掉？
心跳机制会在静默时周期性发一条微小的探针命令去确认设备存活。

```python
# 每隔 2 秒发一次心跳
model = forge.add_device("controller",
    baudrates=[115200],
    probe=PING,
    heartbeat_s=2.0,
)
```

> **注意**：有些结构脆弱的小型单片机一旦被频繁问话，内部状态机容易紊乱。如果你的设备“经不起多问”，把心跳显式关掉即可：`heartbeat_s=-1.0`（库的默认值就是禁用心跳）。

### 3. 初始化序列（Init Sequence）
有些设备在刚连上（或者断线重连恢复）时，必须先发几条握手指令进行初始化，比如 `RESET`、`SET_MODE_AUTO`。

使用 `set_init_sequence` 注册后，首次连接及自动重连都会按序执行这组初始化命令，再发布 `CONNECTED`；具体业务初始化是否成功，仍应按相应命令的结果确认：

```python
# 设置开机/重连后必走的初始化仪式
model.set_init_sequence([INIT_CFG, CALIBRATE])
```

当前连接的初始化、心跳若使用已绑定的 Spec，成功回复也会进入声明信号。扫描与连接时的候选探测不触发声明信号，原始探测字节仍可从门面日志信号观察。

你再也不需要在每次重连的回调里手忙脚乱地重复写初始化代码了。

下一步：[错误与诊断](errors.md)


通用字节扩展、独立分帧工厂、恢复策略及限时清理关闭见[字节协议与受控关闭](byte-protocols.md)。
