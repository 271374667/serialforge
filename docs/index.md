# SerialForge

> 基线 commit: `177eac1` + Spec.received（开发工作树，2026-11-02）

SerialForge 为 Qt 应用管理串口发现、命令发送和接收解析。每种设备用 DeviceModel 集中保存配置和声明，一个管理器每次连接一个设备。

先读[快速开始](beginner/getting-started.md)，再看[扫描与连接](advanced/scan-connect.md)与[API 参考](api.md)。

设备主动上报、流数据和需要长期处理的命令回复，可以用 `spec.received.connect(slot)` 取得完整的解析消息。不同设备/业务分别创建 Spec，显式共享同一对象会通知它的全部槽，详见[声明信号、流式与上报](advanced/stream-events.md)。原始日志仍使用 `forge.received`。

无需硬件即可运行：

```powershell
uv run python examples/simple/first_command.py
uv run python examples/advanced/multi_models.py
```

支持 Windows 10/11 x64、Python 3.11+，仅使用已有 Qt 绑定的 QtCore。GUI 程序先创建自己的 Qt 应用；同步脚本可用 application="core" 显式托管应用实例。
