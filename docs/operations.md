# 使用与本地操作

所有命令从仓库根执行，明确标注的前端命令除外。代码验证见 [评测文档](eval/README.md)，生产同步见 [线上操作](deployment.md)。

## 安装与启动

需要 Python 3.11+、Node.js 18+。桌面构建另需 Tauri v2 对应的 Rust/Windows 构建环境。

```powershell
uv sync --locked --extra dev
uv run --extra embedding-export python -m scripts.export_embedding
uv sync --locked --extra dev
Push-Location frontend
npm ci
Pop-Location
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

在 `.env` 填入所选模型的密钥，默认使用 `DEEPSEEK_API_KEY`；不要把真实值放入命令或提交。检查 `config.yaml` 中的联网、视觉和 OneBot 开关，关闭本次不用的能力；启用 QQ 时需先完成下方配置。

```powershell
python dev.py
```

后端监听 8000，Vite 监听 5173，浏览器打开 `http://localhost:5173`，Ctrl+C 退出。桌面开发模式使用 `python dev.py --desktop`。开发入口监测后端和现有配置变化，前端由 Vite 热更新。

启动器会检查旧 Nyx 实例、端口与本次后端身份；未知程序占用 8000 时拒绝启动，不要用结束未知进程的方式绕过检查。

单独运行：

```powershell
uv run --no-sync python -m nyx.main
```

另一终端：

```powershell
Push-Location frontend
npm run dev
# 或 npm run tauri dev
Pop-Location
```

首次安装或更换 embedding 模型时先执行导出：默认模型产物缓存到 Hugging Face 缓存目录，运行时保持离线、FP32 和 512 token。导出依赖只在构建时使用，Linux 导出使用锁定的 CPU 版 PyTorch，之后的 `uv sync` 会移除 PyTorch 等额外依赖。自定义本地模型使用 `--model <来源目录> --output <新目录>` 导出，并将 `embedding.model` 指向导出目录；已有导出目录不会被覆盖。

需要对现有 SQLite 记忆库验证新旧向量兼容性时运行 `uv run --extra embedding-export python -m scripts.evaluate_embedding --database <数据库路径>`。源库只读，召回与语义去重在临时副本中对照；结束后重新执行普通 `uv sync --locked --extra dev` 移除评测依赖。

## 桌面构建

```powershell
uv sync --locked --extra dev --extra desktop-build
uv run --extra embedding-export python -m scripts.export_embedding
uv sync --locked --extra dev --extra desktop-build
uv run --no-sync python dev.py --build-sidecar
Push-Location frontend
npm run tauri build
cargo check --manifest-path src-tauri/Cargo.toml --release --locked
Pop-Location
uv run --no-sync python scripts/check_release_version.py
uv run --no-sync python scripts/smoke_release.py
```

构建包含本地 embedding 模型、公开配置、prompt 和内置角色卡，不包含 `.env`；运行环境仍需提供模型密钥。开发模式通过不代表冻结制品通过，需检查实际制品的 REST/SSE、实例握手与退出回收。交互式 WebView 和各平台覆盖情况见 [待办](TODO.md)。

冻结制品冒烟验证的临时数据和日志在结束后自动清理；失败时在终端显示日志末尾。

## 配置、认证与配对

- 公开配置在 `config.yaml`，字段与支持的环境覆盖以 `nyx/config.py`、`.env.example` 为准；不要复制维护另一套字段清单。
- `NYX_CONFIG` 可选择运行配置；`NYX_DATABASE_URL` 选择 PostgreSQL，未设置时使用 SQLite。使用测试配置时同时隔离数据目录与部署环境变量。
- `NYX_AUTH_TOKEN` 启用根凭证；`NYX_PUBLIC_ORIGIN` 指定 HTTPS 入口。根凭证只经已授权的环境变量或 Secret 来源提供，不放到 URL 或前端 `VITE_*`。
- 启用认证后，连接页可用根令牌登录；在设置中用根凭证生成配对码，另一设备在连接页输入配对码和设备名。配对码一次性、十分钟有效；设备可独立撤销。
- 本机 HTTPS 使用根 `Caddyfile`。后端与 Caddy 进程需设置一致的认证环境和 `NYX_PUBLIC_ORIGIN=https://localhost:8443`，先构建 `frontend/dist`，再启动 `caddy run --config Caddyfile`。
- 本机 Caddy 使用内部 CA；需要系统信任时由用户主动执行 `caddy trust`。公开域名应使用公开证书，并去掉本机配置中的 `tls internal`；生产使用 [Railway 操作](deployment.md)。

## 播放回复与朗读

点聊天气泡旁的播放按钮即可听回复。EPUB 阅读器中的「朗读」会从当前段落开始，
连续播放并保存阅读位置。网页使用浏览器提供的本地普通话音色，Windows 桌面使用
已安装的普通话语音包，Android App 使用系统的文字转语音引擎。各设备的音色
取决于所安装的语音。Android 继续播放时，可能会重念正在读的短句。

### 单独试听定制音色

在本机 `.env` 填入中国内地（北京）百炼工作空间的 `DASHSCOPE_API_KEY` 和
`NYX_SPEECH_WORKSPACE_ID`。每次运行会创建一个音色方案，试听文件写到指定的新目录。

```powershell
uv run --no-sync python -m scripts.preview_nyx_voice "$env:TEMP\nyx-voice-1"
```

可用 `--description` 传入自己的音色描述，每次换一个输出目录。试听 `chat.wav`
和 `reading.mp3`，选中的音色 ID 保存在 `voice_id.txt`。试听工具会把试听样本文本
发送给百炼，费用按百炼的语音模型定价计算。

## 尼克斯角色卡与旧存档

内置角色卡位于 `nyx/cards/nyx/`。设置展示她的初始资料，成长记录在内在状态中查看。

升级后宿主只启动尼克斯，沿用她的数据库、工作区和设备配对。其他角色的宿主记录和文件保留在原地。需要备份时，仍应一起保存宿主索引、数据库、卡片和工作区。

## 安卓手机端

- 手机浏览器使用同一个 HTTPS 入口的 `/mobile`。第一次连接在桌面设置生成配对码，手机输入配对码和设备名。手机从现有角色书库续读，EPUB 仍从桌面导入。
- APK 由仓库的 `mobile/` 构建。使用干净检出以排除本机 Gradle 和 SDK 目录。先在该目录运行 `npm ci` 和 `npm run check`，再登录 EAS，使用 `eas build --platform android --profile private` 生成内部分发 APK。后续覆盖安装使用同一个包名和签名。
- 安卓 App 完成首次配对后将设备凭证保存在 SecureStore，重新打开会恢复登录。清除访问凭证、清除 App 数据或在电脑端撤销设备后，需要重新配对。
- 构建可通过 `NYX_MOBILE_ORIGIN` 指定私有 HTTPS 入口。APK 使用与网页相同的设备配对、聊天和书库。
- 给绑定的尼克斯角色安排共读后，已启用的 OneBot 会把到期邀请发到配置的本人 QQ 私聊。打开安卓 App 的「对话」，用同一条邀请续读，或从「书架」继续共享进度。锁屏提醒由 QQ 的通知设置控制。

## OneBot 私聊

Windows 本地 NapCat 的安装包和运行文件统一放在 `runtime/napcat/`，该目录不提交 Git，也不进入 Docker 构建上下文。已有 Shell 包在 `runtime/napcat/NapCat.52230.Shell/` 中，进入该目录运行 `napcat.bat` 启动。

1. 安装并登录 NapCat/LLOneBot，启用 OneBot v11 正向 WebSocket 与消息数组格式；本机示例监听 `127.0.0.1:3001`，设置 `access_token`。
2. 在本机 `.env` 中设置相同的 `ONEBOT_ACCESS_TOKEN`。
3. 在 `config.yaml` 的 `onebot` 中启用连接，填写机器人 `self_id`、本人 `owner_id` 与服务地址。旧配置使用其他 `character_id` 时改为 `nyx`，也可直接移除该字段以使用默认值。
4. 重启 Nyx，从本人账号私聊机器人，核对回复和“💭 内心话”的展示。断开再恢复服务，检查未确认消息续发；验收仅在用户授权的真实外发范围内进行。

只接指定本人的私聊，和桌面共用正式尼克斯。QQ 不可用时出向保留待续发，极端崩溃窗口仍可能重复一次。不要建立竞争的第二条生产会话。

## 本地 PostgreSQL

先准备 `.env`；Compose 要求根凭证，模型密钥按需填写。下例只在尚未设置根凭证的本机模板中写入随机值，不输出它：

```powershell
python -c "from pathlib import Path; import secrets; p=Path('.env'); s=p.read_text(); p.write_text(s.replace('NYX_AUTH_TOKEN=\n', 'NYX_AUTH_TOKEN=' + secrets.token_urlsafe(32) + '\n', 1))"
docker compose up --build
```

应用在 `http://localhost:8000`。`docker compose down` 停止服务并保留数据；只有明确要清空本地数据库卷时才使用 `docker compose down -v`。

## SQLite 迁移到 PostgreSQL

1. 停止源端写入并备份数据库、角色卡与工作区。将 `$sourceDataRoot`、`$targetDataRoot` 设为已核对的源和目标绝对路径。准备独立的空目标，通过 `NYX_DATABASE_URL` 或 `--database-url-env` 指定的环境变量提供连接 URL，不将 URL 写在命令参数里。
2. 先只读预检源数据根：

```powershell
uv run --no-sync python -m scripts.migrate_sqlite_to_postgres --source $sourceDataRoot
```

3. 确认预检支持源版本、目标 schema 为空、目标文件目录正确后，再显式导入：

```powershell
uv run --no-sync python -m scripts.migrate_sqlite_to_postgres --source $sourceDataRoot --import --target-data-root $targetDataRoot
```

4. 检查报告中的表行数、主键、事件顺序、版本、角色路径、凭证摘要及文件校验；全部成功后才切换运行时。导入器不覆盖、合并已有目标，不删除源文件；非空 SQLite checkpoint 暂不导入。
5. 失败时检查本次目标清理结果，保留源端与备份；回退旧 SQLite 只是回到迁移前快照，不会自动接回 PostgreSQL 上的新增写入。恢复须匹配数据库和文件，生产操作另按 [线上文档](deployment.md)。

支持的版本与具体校验逻辑查 `scripts/migrate_sqlite_to_postgres.py`，不在文档维护版本清单。

## 网页问卷

Windows 优先使用已安装的 Edge；其他环境按需执行 `uv run playwright install chromium`。在设置中开启联网探索，在活动页提交公开问卷 URL，或在聊天中委派填写；最终结果在活动页查看。登录和验证码页面不自动填写。
