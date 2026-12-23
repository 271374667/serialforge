# Changelog

## v1.12.14 (2026-12-23)

### 新功能

- **bytes**: 接入精确字节发送与独立分帧工厂 (3f3c2fc)
- **bytes**: 复用调度器实现字节事务与完整帧观察 (03979d7)
- **lifecycle**: 增加恢复策略与限时受控清理关闭 (5909641)

### Bug 修复

- **transport**: 修复断开时取消无挂起 I/O 的 TypeError (afe7060)
- **serialforge**: 修复审查发现的可靠性与性能问题 (8f926ae)
- **connection**: 修复重连状态与调度器断连不同步竞态 (e2d3c3e)

### 重构

- **signals**: 具名化信号销毁清理回调 (d54cc11)

### 文档

- **bytes**: 用渐进教程讲解字节协议与受控关闭 (9693b8a)

### 测试

- **bytes**: 完成故障注入与三绑定安装包验收 (76d043e)

## 1.12.4 - 2026-12-14

- 修复 Windows 上 `SerialForge.disconnect()` 可能抛 `TypeError: byref() argument must be a ctypes instance, not 'NoneType'` 的缺陷：`SerialTransport` 现在跟踪在途读写，只对确实挂起的 pyserial 操作调用 `cancel_read()` / `cancel_write()`，并且仅把竞态下已无 pending overlapped I/O 的 `TypeError` 视为无害兜底。
- `SerialTransport.close()` 关闭成功后清空内部连接并保持幂等，关闭后的取消不会再次触碰到已释放的句柄。
- `ConnectionWorker.request_stop()`、取消清理与受控 cleanup 路径会记录 cancel 失败到 `cleanup_error`，不再中断 worker join、状态切换和端口释放。
- 新增回归测试覆盖无在途 I/O、取消竞态、真实驱动的其它异常继续上抛、重复 `disconnect()`、`connect → disconnect → connect` 以及 cleanup 路径；新增默认跳过的 U920A 真机 disconnect 用例。
- 验证：`uv run pytest` 390 通过、10 跳过（软件路径全量通过）；U920A 真机项未在本环境执行。

## 1.12.3 - 2026-11-05

- 待填写发布说明。

## 1.9.8 - 2026-11-04

- 待填写发布说明。

## 未发布（支持 Python 3.10，2026-11-04）

- `requires-python` 下调为 `>=3.10`，新增 Python 3.10 classifier；Ruff target-version 与 ty python-version 同步为 3.10。
- 新增内部 `src/serialforge/_compat.py`：3.10 用标准库 `Enum` 复刻 `StrEnum` 语义，并以 `TypeVar` 兜底 `Self`；3.11+ 直接转发标准库对象。安装包运行时不引入 `typing_extensions`，静态检查在 3.10 下仍使用其 `Self`。
- 开发脚本与发布测试在 3.10 下回退 `tomli`：dev group 用 `python_version < '3.11'` 环境标记声明，3.11+ 开发环境不会安装它；CI 矩阵扩为 3.10–3.14，默认 wheel 冒烟改用最低版本 3.10，最低依赖验证也改在 3.10 上执行。
- 修复 `test_old_dispatcher_buffer_cannot_leak_across_reconnect` 与调度器周期 flush 的竞态：改为等待公开 `received` 交付，不再窥视内部队列；该用例在 3.10 上曾偶发失败。
- 验证：Python 3.10.17 + PySide6-Essentials 6.11.2 全量连续两次 318 通过、6 跳过，Python 3.11 全量 318 通过、6 跳过；3.10 干净 wheel 环境（无 `typing_extensions`/`tomli`）导入与枚举行为正常；本次修改文件 Ruff、ty、pylint 通过。PyQt6/PyQt5、其余 Python 版本与真机矩阵未重跑。

## 1.9.7 - 2026-11-02

- 待填写发布说明。

## 未发布（Spec 直接信号，2026-11-02）

- 改为 `spec.received.connect(slot)`，原生 Qt 信号直接交付完整 Message；删除 SerialForge.bind 和 advanced.BoundSpec。
- 不同设备/业务分别创建声明；显式共享一个 Spec 时向其全部槽广播，原声明与结果身份保持。
- 成功 SINGLE/MULTI 每次一次汇总，上报/STREAM 逐帧；保留失败/NO_REPLY/候选探测不通知及原回调期限规则。
- 按来源连接保留会话资格，断开/重连清理旧未发射通知，不移除声明的槽连接；首次订阅才惰性创建 Qt 对象。
- 同步 README、API、教程和可运行示例。

## 1.1.0 - 2026-10-23

- 待填写发布说明。

## 1.0.0 - 2026-10-19

- 待填写发布说明。

## 0.0.1 - 2026-10-08

- 公共 API 改造 R1–R5：新增 `SerialForge` 门面、统一 `Spec` 声明与 `Message` 结果，日常配置、扫描、连接、发送和观察都走门面。
- 同步 `scan_sync()` / `connect_sync()` / `send_sync()` 阻塞；异步扫描/连接返回 `ScanCall`/`ConnectCall`，`add_done_callback` 在主线程交付结果，失败不回调。
- 异步发送返回 `CommandCall`，成功回调在主线程投递，默认 3 秒期限且超时不回调。
- 收发观察收敛为 `connection_state_changed` / `received` / `raw_sent` 三个信号，公开移除 `traffic_logged`；兼容入口 `SerialHandler` 保留旧方法名桥接但不再暴露旧信号。
- 新增 PyQt6 绑定支持（与 PySide6 二选一，extra `pyqt6` / `pyside6`）与 mkdocs-material 使用文档站点。
- 完成 M1–M6：QtCore 串口传输、帧定界、调度、日志、连接生命周期、发现与波特率探测。
- 增加 M7 无硬件集成 Demo、API 快照、发布前检查脚本和 Windows 验证矩阵模板。
- 增加默认跳过的 `hardware` 回环测试；未验证的系统、芯片和电源管理组合保持明确标记。
- 统一绝对导入；测试替身移至 `tests/support/`，移除 `serialforge.testing`，wheel 和 sdist 不包含测试组件。
- 修复生产线程对开发专用 `typing_extensions` 的依赖，支持只有声明运行依赖的干净 wheel 环境。
- 最低依赖实测发现旧版 Qt 信号连接与 `SerialHandler.connect()` 冲突；将 PySide6-Essentials 下限收紧至完整套件通过的 6.11.2，pyserial 3.5 与 loguru 0.7.0 保持通过。
