# 完整示例

> 基线 commit: `9684d42`（2026-11-05）

先选与你项目最接近的示例运行，再对照代码接入自己的设备。

这些示例使用仓库自带的虚拟设备或内存后端，安装项目开发环境后即可运行，完全不需要真实硬件。

在真实硬件项目里，只要把代码里的 `VID_PID`、`BAUD_RATE` 和命令正则换成你自己设备的实际规约即可。

---

## 示例概览

| 文件路径 | 演示的核心特性 | 适合的场景 |
| --- | --- | --- |
| `examples/advanced/async_callbacks.py` | 集中声明 + 异步扫描连接 + 成功闭包 + 按声明绑定的回复、STREAM 和上报 | 使用结构化消息与 Qt 槽的桌面软件 |
| `examples/advanced/auto_connect.py` | 扫描参数（VID/PID 过滤、`FIRST_MATCH` 先到先得）与三种连接入口 | 需要自动化寻机、即插即用的现场测试工具 |
| `examples/advanced/quick_start.py` | 五种对话模式全家福（单收、多收、流式、主动上报、无回复） | 协议复杂、同时包含采集与控制的设备 |
| `examples/advanced/multi_models.py` | 两个型号共享 READ?，配对扫描并切换命令集 | 多型号设备接入 |
| `examples/advanced/mixed_protocol.py` | 一个连接里混用文本命令、长度二进制帧、零长度载荷与受控关闭 | 开发或测试混合协议插件 |
| `examples/advanced/interactive.py` | 带实时命令提示符的交互式控制台控制终端 | 需要在控制台里手动敲指令排错的场景 |

用 `uv` 可以一键启动它们：

```powershell
uv run python examples/advanced/async_callbacks.py
uv run python examples/advanced/auto_connect.py
uv run python examples/advanced/quick_start.py
uv run python examples/advanced/interactive.py
uv run python examples/advanced/mixed_protocol.py
```

`mixed_protocol.py` 用内存假设备展示完整流程，不会扫描或打开真实 COM 口。它自带的 `MixedFramer` 只认演示协议：`@长度:` 开头的是二进制载荷，`!` 是无行尾完整帧，其余文本按行切分。接入时请把这些格式换成设备手册规定的内容。逐步改造方法见[原始字节、混合协议与安全收尾](byte-protocols.md)；示例源码位于仓库的 `examples/advanced/mixed_protocol.py`。

---

## 1. 生产推荐主干：异步扫描、连接与闭包

先看 `async_callbacks.py`。它是官方最推崇的上位机工程结构：
- 在类的 `__init__` 里集中声明所有 `Spec`；
- 连接时走 `scan_async(...)`，在扫描完成的闭包里衔接 `connect_async(devices[0])`；
- 业务发送使用 `send_async(...).add_done_callback(闭包)`；
- 长期消费使用 `spec.received.connect(slot)`，命令回复、流帧和主动上报分别绑定；原始日志仍用 `forge.received`；
- 采集使用 `STREAM`，并通过紧急优先级发 `STOP` 与本地 `cancel()` 配合平稳收尾。

运行输出（节选）：

```text
[连接] SIM-DEVICE@115200

=== 1. add_done_callback 消费成功结果 ===
  回调: [VersionInfo(version='1.02')]  context=7
  done=True  callback_expired=False
  闭包 / result() 同一对象: True
  声明信号 / 闭包 / result() 同一对象: True
  同期原始接收行: b'Software version 1.02\r\n'

=== 2. 超时不回调，失败从 result() 重抛 ===
  done=True  成功闭包执行次数=0
  result() 重抛 CommandTimeoutError

=== 3. STREAM 解析帧从声明信号来，cancel() 收尾 ===
  流式解析值: {'value': '1'}
  流式解析值: {'value': '2'}
  流式解析值: {'value': '3'}
  流式命令终态: cancelled

=== 4. 设备主动上报从声明信号来 ===
  温度解析值: Telemetry(celsius=22)
  报警解析值: Alarm(code='42')
  非命令终态: category=device_event, ok=False
```

完整源码：

```python title="examples/advanced/async_callbacks.py"
--8<-- "examples/advanced/async_callbacks.py"
```

---

## 2. 自动连接与扫描参数实战

`auto_connect.py` 演示了不同扫描策略的真实耗时与行为表现：
- 省略 VID/PID 时，每个串口都会被敲门；
- 提供 VID/PID 时，无关端口在打开前就被精准剔除，扫描极速完成；
- `ScanMode.FIRST_MATCH` 只要捕获首台设备立刻收兵，不等后续端口；
- 拿到扫描返回的 `DeviceInfo` 直接连接，跳过二次探测。

运行输出（节选）：

```text
=== 异步扫描：省略 VID/PID（全部串口都会被探测） ===
  找到 ['SIM-DEVICE']

=== 异步扫描：给 VID/PID（名单外的端口打开前就被跳过，扫描更快） ===
  找到 ['SIM-DEVICE']

=== 异步扫描：ScanMode.FIRST_MATCH（拿到第一个成功者就取消其他探测） ===
  找到 ['SIM-DEVICE']

=== 连接入口：DeviceInfo(SIM-DEVICE@115200)，跳过重新探测 ===
  已连接 SIM-DEVICE，状态=connected
  收到: [{'name': 'serialforge'}]  原始帧: b'HELLO serialforge'
```

完整源码：

```python title="examples/advanced/auto_connect.py"
--8<-- "examples/advanced/auto_connect.py"
```

---

## 3. 五种对话模式全家福

`quick_start.py` 演示五种响应模式的基本收发，保留 `forge.received` 打印原始报文的用法。需要解析后的流数据和主动上报时，使用上面的 `async_callbacks.py` 与声明信号。

运行输出（节选）：

```text
=== 1. 单发单收（SINGLE）===
  请求文本: 'Version'
  解析结果: [VersionInfo(version='1.02')]  原始帧: b'Software version 1.02'

=== 2. 单发多收（MULTI）===
  count=3 第 1 帧: {'value': '1'}
  until=END 收到 2 行样本
  最后一帧: b'END'

=== 3. 流式输出（STREAM）===
  原始帧: b'ADC 1\r\n'
  流式命令终态: cancelled

=== 4. 主动上报（设备自己发的事件）===
  上报原始帧: b'TEMP 22\r\n'
  报警原始帧: b'ALARM 42\r\n'

=== 5. 无回复（NO_REPLY）===
  终态: ok  数据: []
  已写出字节: b'Report 0\r\n'
```

完整源码：

```python title="examples/advanced/quick_start.py"
--8<-- "examples/advanced/quick_start.py"
```

---

## 4. 实时交互控制台

`interactive.py` 提供了一个类似终端的交互式命令行：

```powershell
uv run python examples/advanced/interactive.py
```

敲入 `help` 可以看到所有支持的测试指令。你可以像在真实设备现场调试一样，手动输入命令，实时观察终端里带标签的回显。

运行示例：

```text
serialforge> Version
  [原始] Software version 1.02
  [结果] Version 状态=ok 数据=[VersionInfo(version='1.02')]
serialforge> monitor
  已开始采集；发 stop 或 status 结束
  [流] ADC 1
serialforge> stop
  [结果] Stop 状态=ok 数据=[]
  [结果] Monitor 状态=cancelled 错误=cancelled
```

完整源码：

```python title="examples/advanced/interactive.py"
--8<-- "examples/advanced/interactive.py"
```

## 5. 混合协议：文字里夹着一袋原始字节 {: #mixed-protocol }

`mixed_protocol.py` 把几件事放在一条连接里演示：已有文本命令继续发送、载荷按长度提取、空值也有完整回复、通知不抢事务，最后执行共享预算的清理批次。

```powershell
uv run python examples/advanced/mixed_protocol.py
```

你会看到类似下面的输出（帧批次可能因线程调度拆成几次交付，帧内容与顺序保持）：

```text
文本兼容: [VersionInfo(version='1.02')]
精确载荷: [b'\r\n\x00\xff', b''] 完整: True
完整帧: (b'Software version 1.02', b'NOTE', b'@4:\r\n\x00\xff', b'@0:', b'!')
资源释放: True
```

第一份值里含 CR/LF/NUL/非法 UTF-8，第二份值长度是零。它们都没有被字符串清洗误伤。`NOTE` 和 `!` 也仍可观察，只有 `@` 开头的值帧被请求收集。协议、分帧器和虚拟设备都在示例里；库源码不认识这些合成命令。

完整源码：

```python title="examples/advanced/mixed_protocol.py"
--8<-- "examples/advanced/mixed_protocol.py"
```

遇到具体的方法签名或参数默认值，随时翻阅 [API 参考](../api.md)。
