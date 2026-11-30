# 角色卡与宿主基本事实

> 记录职责与关键边界。卡片结构、校验和启动细节查源码。

- 正式宿主只运行内置尼克斯，卡片位于 `nyx/cards/nyx/`。初始内在文档和长期欲望只初始化一次，已有存档继续沿用。
- 启动时把旧宿主的选择归一到尼克斯。已归档的尼克斯从原库恢复。其他角色的宿主记录、卡片、数据库和工作区作为旧档保留，仍受本地工具访问边界保护。
- 本地沿用宿主和尼克斯的 SQLite 路径，托管使用原 `host` 和 `character_nyx` PostgreSQL schema。老客户端可继续读取尼克斯状态，旧角色管理写操作返回 410。
- 设备配对继续使用宿主现有凭证库。OneBot 固定连接正式尼克斯，配置绑定到旧角色时暂停 OneBot 并记录提示。
- 评测沙箱使用内置卡、独立进程和临时存储。正式宿主退出时先停止沙箱，再等待正式运行时的写入完成。

## 源码入口

- `nyx/character_cards.py`、`nyx/bootstrap.py`：内置卡读取和初始状态。
- `nyx/app_context.py`、`nyx/runtime.py`：宿主、尼克斯生命周期和桌面观察。
- `nyx/api/routes.py`：设备配对、尼克斯状态和兼容 API。
- `frontend/src/stores/characterStore.ts`、`frontend/src/api/characterScope.ts`：宿主版本检查和迟到响应隔离。
