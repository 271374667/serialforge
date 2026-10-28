# 快速开始

安装库并选择 Qt 绑定：

```powershell
uv add "serialforge[pyside6]"
```

## 声明型号和命令

先建管理器，再注册型号；波特率、探针和 USB 身份都属于型号。探针是一条能确认设备身份的请求。
正则描述可接受的回复；声明保留对象身份，结果的 `message.spec is PING` 可用于业务判断。

```python
from serialforge import SerialForge, Spec

forge = SerialForge(application="core")
PING = Spec("PING", r"PONG")
model = forge.add_device("controller", baudrates=[115200], probe=PING)
model.add(PING)
voltage = model.add("GET_VOLT", r"VOLT:(?P<value>[\d.]+)", float)
try:
    matches = forge.scan_sync()
    if matches:
        forge.connect_sync(matches)
        print(forge.send_sync(PING).data)
finally:
    forge.disconnect()
```

首次扫描或连接时型号密封。所有命令和初始化序列必须在此前装配好；失败的装配不会改变旧状态。
未注册型号时 scan/connect 抛 ConfigError；无匹配时扫描返回空列表。

## GUI 中使用异步方法

先创建 GUI 应用，再在 Qt 主线程创建 `SerialForge()`。GUI 的事件循环负责执行闭包：

```python
def on_scanned(devices):
    if devices:
        forge.connect_async(devices).add_done_callback(on_connected)

def on_connected(device):
    forge.send_async(PING).add_done_callback(lambda message: print(message.data))

call = forge.scan_async()
call.add_done_callback(on_scanned)
```

成功闭包在主线程执行；失败从句柄的 `result()` 读取。默认发送总期限 3 秒，包含队列等待和回调投递；超时不执行成功闭包。
同步方法会阻塞调用线程，界面按钮槽中应使用异步路径。

接着阅读[多型号扫描与连接](../advanced/scan-connect.md)或运行[完整示例](examples.md)。
