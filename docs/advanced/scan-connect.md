# 扫描与连接

一个管理器可以注册多个型号，每个型号持有自己的探针、候选波特率和命令表。同名请求允许分属不同型号。

```python
from serialforge import SerialForge
from serialforge.advanced import RuntimeConfig

forge = SerialForge(application="core", runtime=RuntimeConfig(
    probe_pool_size=4, probe_total_timeout_s=30, probe_model_timeout_s=2,
))
pump = forge.add_device("pump", baudrates=[9600], probe="PUMP?", probe_pattern="PUMP")
pump_read = pump.add("READ?", r"FLOW:(?P<value>\d+)", int)
sensor = forge.add_device("sensor", baudrates=[115200], probe="SENSOR?", probe_pattern="SENSOR")
sensor_read = sensor.add("READ?", r"TEMP:(?P<value>\d+)", int)
found = forge.scan_sync()
for device in found:
    print(device.port, device.model_name, device.baudrate)
```

## 顺序与预算

端口之间并行，同一端口内型号串行，候选波特率也串行。端口只 open 一次，型号切换时重新应用串口参数。
USB 身份（vid_pid）按各型号取并集过滤；有型号未设过滤时保留全部端口。端口精确匹配某型号的 USB 身份时，该型号优先，其余按注册顺序。
指定 `port=` 绕过 USB 过滤，仍需探测确认。每端口最多一个结果。

| 参数 | 设置位置 | 含义 |
| --- | --- | --- |
| probe_pool_size | SerialForge(runtime=...) | 同时探测的端口数 |
| probe_total_timeout_s | 管理器 runtime | 整轮预算 |
| probe_model_timeout_s | 管理器 runtime | 每端口、每型号的预算，默认 2 秒 |
| probe_open_timeout_s | DeviceModel(runtime=...) | 打开端口预算，默认 1 秒 |
| probe_activity_window_s | 型号 runtime | 无回包字节时提前切速率，默认 0.3 秒；0 关闭 |

型号 runtime 的队列、重连和背压参数在该型号激活后生效。
响应慢于活动窗口的设备需要调大窗口或设 0。端口打不开、写入失败、回复不匹配或超时会跳过候选；全无匹配返回 `[]`。
打开超时后辅助线程若迟到取得句柄，会关闭它并释放端口租约。

`ScanMode.ALL` 扫描全部候选；`FIRST_MATCH` 命中后协作取消其余探测，等待回收再返回。
`cancel_scan()` 或异步句柄 `cancel()` 可取消扫描；结果保留已完成匹配，取消不执行成功闭包。
进阶 `DeviceFinder.model_probe_progress` 提供 `(port, model_name, baudrate)`；旧 `probe_progress(port, baudrate)` 保留。

## 连接目标

```python
forge.connect_sync(found)            # 非空列表取第一个，按 model_name 激活
forge.connect_sync(model="pump")     # 只发现 pump
forge.connect_sync()                 # 全型号 FIRST_MATCH
listed = forge.list_devices()        # 不开口、不探测；型号和波特率为空
if listed:
    forge.connect_sync(listed)        # 在该端口重新配对探测
forge.disconnect()
```

`model=` 与显式 `target` 不可同时给。端口名字符串不作为连接目标；先枚举再传 DeviceInfo。
携带已注册 model_name 的 DeviceInfo 直接打开；未探测波特率时取该型号首档速率。
每次 scan/connect 先完整 disconnect，旧回收失败就停止；扫描结束保持断开。
激活后只装载该型号的命令和 init_sequence；旧型号 Spec 发送抛 CommandError。
disconnect 保留最近 model_name；自动重连继续使用该型号。

## 密封与迁移

注册后可继续 model.add/remove/set_init_sequence；首次被扫描或连接使用后 sealed=True。
装配和注册管理只在主线程空闲时进行。密封型号须重建；当前激活型号不能 remove_device。
旧 forge.configure/add/remove/set_init_sequence 和扫描配置重载已移除。
DeviceProfile 仍在 advanced，作为 `DeviceModel(name, profile=profile)` 的进阶入口。

完整无硬件演示：

--8<-- "examples/advanced/multi_models.py"
