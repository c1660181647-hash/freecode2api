# freecode2api

将 **`freecode.sh`** 转换为标准 **OpenAI 兼容 API**（同时支持 `/v1/chat/completions` 与 `/v1/responses`）的轻量级多账号 Cookie + WebSocket 代理网关。**支持完整工具调用（Tool Calling）、本地文件读写、>16k 超长上下文自动分片、单账号自动 FIFO 排队与后台模型映射**，开箱即接 **DeepSeek Harness（`dsh`，工具调用最推荐）**、**Magpie（喜鹊）**、**New API**、**OpenClaw（小龙虾）**、**Hermes（爱马仕）**、**Cline / Roo Code**、**Codex CLI** 及任意 OpenAI SDK 客户端。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](./requirements.txt)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com)
[![LINUX DO](https://img.shields.io/badge/Community-LINUX%20DO-ffb000.svg)](https://linux.do/)

> **重要提醒**：本项目仅供个人学习与技术研究使用，与 `freecode.sh` / Freecode Inc. 无关。`freecode.sh` 条款包含 *standing content license*（可能收集提示词、工具输出与源码上下文用于训练及广告匹配），**切勿将私有代码、公司仓库或密钥路由到本服务**。完整条款见下方[免责声明](#免责声明)。

---

## 工具调用（Tool Calling）支持与客户端推荐

**支持工具调用、读文件、改代码、跑命令！** 但由于 `freecode.sh` 上游是封装云端 Agent（默认注入 ~9.7k tokens 云端提示词，且单次 `/prompt` 限 16,000 字符），不同客户端和模型的实战体验差异较大：

| 客户端 | 协议 | 工具调用体验 | 说明 |
| --- | --- | --- | --- |
| **DeepSeek Harness (`dsh`)** | `openai-completions` / `responses` | **最推荐（实测最稳）** | 实测 **35 个工具全量透传、单轮多工具并发**，成功读取本地文件并分析源码（`free` 与 `gemini-neon` 均已跑通） |
| **Cline / Roo Code / OpenCode / OpenClaw（小龙虾）/ Hermes（爱马仕）** | `/v1/chat/completions` + `tools` | **推荐** | 标准 OpenAI `function` 工具可直接命中 `<<<RELAY>>>` 桥接协议 |
| **New API / Magpie / Cherry Studio / Chatbox / LobeChat** | `/v1/chat/completions` | **日常对话推荐** | 纯聊天响应快（4~7s）；若经中转接 Agent 干活，务必确认中转层**未剥离 `tools`** 且超时设 ≥ `120s` |
| **Codex CLI / Desktop** | `/v1/responses` | **可兼容** | 已适配 `function` / `custom`（如 `apply_patch`）/ `local_shell` / `shell`；部分中转或自定义模型未开启 `supports_tools: true` 时会发出 `raw_tools=0` 导致无法调工具 |

**模型选用建议（针对读文件 / 调工具）：**
- **`free`（DeepSeek 4.1 Flash）**：**工具调用首选**，遵循 `<<<RELAY>>>` 协议最稳，日额度消耗极低。
- **`gemini-neon`**（上游限时开放时）：**速度极快**（实测可达 `200+ tok/s`），在 `dsh` 中同样可读取本地大文件。
- **`muse-ember`**：日常纯聊天不错，但倾向拒绝读取本机磁盘并推荐 `freecode-desktop`，**不建议用于本地工具调用**。

---

## 界面预览

> 以下截图均使用脱敏演示数据生成，不含任何真实账号、密钥或服务器信息。

**账号池总览**（多账号状态、会话倒计时、日额度进度条、云时长/存储、批量操作与导入导出）

![账号池总览](./docs/images/accounts.png)

**调用日志**（模型映射追踪、`free` / `gemini-neon` / `muse-ember`、工具调用数 `✓ (1)` / `✓ (2)` 与真实 Token 消耗）

![调用日志](./docs/images/logs.png)

**接入配置与模型映射**（快速复制 Magpie / Codex CLI / cURL 片段、可视化配置精确映射与 `*` 兜底通配）

![接入配置与模型映射](./docs/images/settings.png)

**API Keys 管理**（默认脱敏防截图泄露、一键复制完整值、独立并发上限与 Token 统计）

![API Keys 管理](./docs/images/keys.png)

**Chrome / Edge Cookie 获取插件**（一键复制或直推账号池，支持面板密码 / `ADMIN_KEY` 登录态缓存）

<img src="./docs/images/extension.png" alt="Chrome Cookie 获取插件" width="340" />

---

## 核心特性

- **双协议/三协议 OpenAI + Anthropic 兼容**
  - `GET /v1/models`、`GET /v1/models/{model_id}`（动态同步上游 `funded-models`，并露出自定义模型映射）
  - `POST /v1/chat/completions`（流式 SSE / 非流式、`reasoning_content`、真实 `usage`、兼容旧版 `functions` / `function_call`）
  - `POST /v1/responses`（兼容流式 SSE 事件、`function_call` / `custom_tool_call` / `local_shell_call` / `shell_call` 及对应 `*_output` 回合闭环）
  - `POST /v1/messages`（**新增**：Desktop DPoP 账号直通原生 Anthropic Messages，支持 Claude Code 等客户端，带 `x-freecode-request-id` / `x-freecode-model-tier` 透传）
- **双通道架构：Desktop DPoP 原生 + Web Cookie 共存**
  - **Desktop 通道（推荐，免装桌面端）**：管理面板点击 **「+ 设备登录 (Desktop)」**，浏览器打开链接输码确认即可入池（OAuth Device Flow + RFC 9449 ES256 DPoP + 每账号独立合成强指纹 + `refresh_token` 自动轮换续期）。直走 `api.freecode.sh/api/workspace/inference/v1/messages`：**无 16k 单条限制、无 9.7k 强制云端提示词、原生 `tools` / `tool_use` 与 Prompt Caching**。调度时自动优先选取健康 Desktop 账号。
  - **Web 通道（兼容保留）**：浏览器 Cookie + WebSocket，配合 `<<<RELAY>>>` 桥接、自动分片与 Chrome 扩展照常可用。
- **抗劫持 `<<<RELAY>>>` 工具调用桥接**
  - 针对上游云端 Agent 容易误触原生工具调用槽（报 `No tool named ... available`）的问题，采用 **`<<<RELAY>>>...<<<END_RELAY>>>` 纯文本中继协议 + `host_fn_*` 双向别名映射 + 防沙箱提示词**（同时向后兼容 `<tool_call>` 解析），避免误触云端 `/workspace` 或盲目推荐 `freecode-desktop`。
  - 工具定义 JSON 自动紧凑压缩（去缩进与空描述），节省 40%～60% 字符数。
- **突破 16,000 字符限制（自动无损分片）**
  - 上游单次 `/prompt` 硬限 16,000 字符。内置 **`LONG_PROMPT_MODE=chunk`**（默认），超长请求在同一新建子会话与同一 WebSocket 连接内自动分段投喂并吞掉中间确认（默认 **24 段 ≈ 367k 字符**，最高可配 **48 段**）；也支持切换 `truncate`（极速截断）或 `reject`（前置快速报错）。
- **单账号自动 FIFO 排队与并发防撞车**
  - 默认开启 **`SERIALIZE_PER_ACCOUNT=true`** 与 **`QUEUE_WAIT_SECONDS=120`**，同一账号内的重叠请求自动按顺序排队，配合 `workspace_turn_busy` 自动退避重试和 `contextlib.aclosing()` 即时关闭 WebSocket，避免并发打爆报错；多账号仍可并发轮询。
- **后台模型映射（支持 `*` 兜底通配）**
  - 管理面板「接入 / 设置」中可配置任意模型别名（如 `gpt-6.1-sol → free`、`gpt-6.1-terra → free`、或 `* → free` 兜底未知模型），持久化到 `data/model_aliases.json` 并自动露出到 `/v1/models`。
- **多账号号池与免维护自愈**
  - 支持导入：自带浏览器扩展一键推送 / 原始 `Cookie` 头 / DevTools `Copy as cURL`（bash & cmd）/ **裸 `Value` token 值**（自动补全 `__Secure-freecode.session_token=`）/ Cookie-Editor JSON 数组
  - 并发校验导入与定时 `GET /api/auth/get-session` 滑动保活，自动吸收并持久化响应中的 `Set-Cookie`
  - 每账号自动复用 1 个常驻 `scratch` 项目并按请求重置子对话，避免撞 `DAILY_PROJECT_LIMIT` / `OWNER_PROJECT_LIMIT`
  - **自动存储清理与时长熔断**：`storage_fill >= AUTO_CLEAN_STORAGE_PERCENT`（默认 90%）或遇到 `UNSAVED_ACCOUNT_STORAGE` / `OWNER_PROJECT_LIMIT` 时，自动远程删除本服务创建的旧 `api-workspace` / `scratch` 临时项目（**不会碰用户自建的个人项目**）；云项目时长耗尽（`canStart: false`）时自动冷却到重置时间并切号
  - 账号级 HTTP / SOCKS5 代理隔离（规避 `vpn_blocked`），基于 `usedRatio` 与错误码自动轮询及失败切换
- **开箱即用 Web 管理面板**
  - **顶栏一键下载** Chrome / Edge Cookie 获取扩展（`GET /admin/extension.zip`）
  - **HTTP / HTTPS 全环境兼容复制按钮**（非 HTTPS `IP:端口` 部署自动回退 `textarea + execCommand`）
  - 账号池：搜索、状态筛选、单行一键启用/停用、测试结果弹窗、批量启用/禁用/保活/改并发/改代理/清冷却/**选中导出**/删除、**导出账号（JSON / TXT 与批量导入无缝互通）**、编辑弹窗内一键清理临时项目与重置项目
  - API Keys：创建/编辑名称与并发上限、默认脱敏显示防截图泄露、一键复制完整 Key
  - **在线对话**：免填 API Key（走管理面板登录态）、多轮气泡、流式/停止、思考过程折叠、`tool_calls` 可视化卡片、可选 System/Tools 抽屉
  - 调用日志：搜索/筛选/点击查看详情/一键清空，以及隐私安全的请求结构诊断日志（仅记录 `tool_count` / `tool_types` 等字段名，不打印提示词或密钥）；接入页内置 **模型映射** 与 Magpie / Codex CLI / cURL 一键复制片段

---

## 部署方式

### 方式 1：Docker Compose（推荐）

```bash
git clone https://github.com/c1660181647-hash/freecode2api.git
cd freecode2api
cp .env.example .env
# 务必修改 .env 中的 ADMIN_PASSWORD（建议同时配置 API_KEY / ADMIN_KEY）
docker compose up -d --build
```

默认仅绑定宿主机 **`127.0.0.1:18710`**（防止意外裸露到公网），浏览器打开 `http://127.0.0.1:18710/`。

常用运维命令：

```bash
# 查看日志
docker compose logs -f

# 更新版本
git pull && docker compose up -d --build

# 停止服务（./data 数据卷会保留）
docker compose down
```

### 方式 2：直接 `docker build` / `docker run`

```bash
docker build -t freecode2api .
docker run -d \
  --name freecode2api \
  --restart unless-stopped \
  -p 127.0.0.1:18710:8000 \
  --env-file .env \
  -v "$(pwd)/data:/app/data" \
  freecode2api
```

### 方式 3：本地 Python 直接运行

要求 **Python 3.12+**（推荐虚拟环境）：

**Linux / macOS (Bash)**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD / API_KEY
uvicorn app.main:app --host 127.0.0.1 --port 18710
```

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# 编辑 .env 设置 ADMIN_PASSWORD / API_KEY
python -m uvicorn app.main:app --host 127.0.0.1 --port 18710
```

### 方式 4：公网 / HTTPS 反向代理部署

建议保持 `BIND_HOST=127.0.0.1`，在前面挂 **Caddy** 或 **Nginx** 开启 HTTPS，并在 `.env` 中设置：

- `ADMIN_PASSWORD=<强随机密码>`
- `API_KEY=<强随机 Key>`（或在面板创建）
- `ADMIN_COOKIE_SECURE=true`

Caddy 示例（`Caddyfile`）：

```caddyfile
freecode.example.com {
    reverse_proxy 127.0.0.1:18710 {
        flush_interval -1
    }
}
```

Nginx 示例（注意关闭缓冲以保证 SSE 流式响应实时推送）：

```nginx
location / {
    proxy_pass http://127.0.0.1:18710;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_buffering off;
    proxy_read_timeout 300s;
}
```

*(若确实不使用反向代理而要局域网直连，可在 `.env` 中将 `BIND_HOST` 改为 `0.0.0.0`，并配合防火墙限制访问来源。)*

---

## 获取账号 Cookie

### 方式 A：自带 Chrome / Edge 扩展（最推荐 · 1 秒完成）

1. 登录 `freecode2api` 管理面板后，点击 **右上角 `⬇ Cookie 插件`**（或「+ 导入 Cookie」弹窗 /「接入 / 设置」页里的下载按钮，接口 `GET /admin/extension.zip`）并解压（也可直接加载仓库里的 `extension/` 目录）。
2. 打开 `chrome://extensions/`（或 `edge://extensions/`），开启右上角「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择解压出来的文件夹。
4. 浏览器登录 `freecode.sh` 后点击扩展图标：
   - 可点 **「一键复制 Cookie」** 贴进面板；
   - 或展开 **「一键推送到 freecode2api」**，填入服务地址 + **管理员用户名 / 面板登录密码**（或 `.env` 的 `ADMIN_KEY`；注意**不是**对话用的 `sk-freecode-...` API Key）→ 点推送，会自动缓存 7 天登录态，以后每个号只需点一下。

> 扩展采用 Manifest V3，无后台脚本、无埋点，权限仅限 `https://auth.freecode.sh/*` 与 `https://freecode.sh/*`（推送时才按需申请你填入的目标服务地址权限）。

### 方式 B：免装插件（任意选一种粘贴即可）

1. **DevTools Copy as cURL（最稳）**：按 `F12` → **Network** → 过滤 **`get-session`**（若无记录按 `F5` 刷新）→ 右键 **Copy → Copy as cURL** → 整段粘贴进「+ 导入 Cookie」。
2. **仅复制 Token 值（最简单）**：按 `F12` → **Application → Cookies → `https://freecode.sh`** → 找到 `__Secure-freecode.session_token` → **直接复制 `Value` 那一串粘贴即可**（后端自动补全前缀；不用管 `SID`/`NID`/`_ga` 等无关 Cookie）。
3. **Cookie-Editor JSON**：也支持直接粘贴导出的 JSON 数组。

命令行探针（快速验证单号）：

```bash
# Bash / macOS / Linux
export FREECODE_COOKIE="__Secure-freecode.session_token=..."
python probe_live.py --model free

# PowerShell (Windows)
$env:FREECODE_COOKIE="__Secure-freecode.session_token=..."
python probe_live.py --model free
```

---

## 客户端接入

### 1. DeepSeek Harness（`dsh`，最佳工具调用推荐）

打开 `dsh` Web UI → **Settings → Models → Add model provider** → 选择 **Custom model API**：

- **Provider ID**：`freecode2api`（小写字母开头）
- **Display Name**：`Freecode2API`
- **API Protocol**：`openai-completions`（也兼容 Responses）
- **Base URL**：`http://<host>:18710/v1`（必须带 `/v1`）
- **API Key**：管理面板创建的 `sk-freecode-...`
- **Models**：填 `free`、`gemini-neon`（开放时）或你在后台「模型映射」里自定义的别名

### 2. Magpie（喜鹊）

添加 **Custom Provider**（OpenAI 兼容）：
- **Base URL**：`http://<host>:18710/v1`
- **API Key**：管理面板创建的 `sk-freecode-...` 或 `.env` 中的 `API_KEY`
- **Models**：`free`（DeepSeek 4.1 Flash 12-14）、`muse-ember`（Muse Ember 1.1）

Magpie 会自动把本服务的 `/v1/chat/completions` 翻译为 Anthropic `/v1/messages`、OpenAI `/v1/responses` 等协议。

### 3. Codex CLI 直连（`~/.codex/config.toml`）

```toml
model = "free"
model_provider = "freecode2api"

[model_providers.freecode2api]
name = "freecode2api"
base_url = "http://<host>:18710/v1"
wire_api = "responses"
env_key = "FREECODE_API_KEY"
```

> 提醒：新版 Codex 对自定义模型 slug（如 `free`）可能需要在 `model_catalog_json`（`models.json`）中显式声明 `"supports_tools": true` 与 `"shell_type": "shell_command"`；若经过第三方中转面板，请确认转发到本服务时未剥离 `tools`（可在容器日志 `REQ /v1/...` 中查看 `raw_tools` 数量）。

### 4. OpenAI 兼容 cURL

```bash
curl http://127.0.0.1:18710/v1/chat/completions \
  -H "Authorization: Bearer $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"free","messages":[{"role":"user","content":"只回复 OK"}]}'
```

*(同时支持 `Authorization: Bearer <KEY>` 与 `x-api-key: <KEY>` 两种鉴权请求头。)*

---

## 环境变量说明

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BIND_HOST` | `127.0.0.1` | Docker Compose 宿主机监听地址（公网请配反代或防火墙） |
| `PORT` | `18710` | Docker Compose 宿主机映射端口 |
| `ADMIN_USERNAME` | `admin` | 管理面板登录用户名 |
| `ADMIN_PASSWORD` | `change-me-strong-password` | 管理面板登录密码（启动检测到弱默认值会告警） |
| `ADMIN_COOKIE_SECURE` | `false` | HTTPS 反代下务必设为 `true` |
| `API_KEY` | 空 | 可选回退 API Key（推荐在管理面板创建） |
| `ADMIN_KEY` | 空 | 可选无头管理 API Key（留空回退 `API_KEY`） |
| `SESSION_SECRET` | 空 | 留空自动生成强随机值并持久化到 `DATA_DIR/.session_secret` |
| `CORS_ORIGINS` | 空 | 可选逗号分隔的允许跨域来源（留空禁用） |
| `DATA_DIR` | `./data` | 持久化数据目录（Docker 挂载 `./data:/app/data`） |
| `FREECODE_ORIGIN` | `https://freecode.sh` | 上游 Origin / Referer |
| `FREECODE_AUTH_BASE` | `https://auth.freecode.sh` | 上游 REST / WebSocket 基地址 |
| `PLUGINS_MODE` | `empty` | `empty`（清空默认插件，失败自动回退）或 `default` |
| `USE_SCRATCH_PROJECT` | `true` | 常驻项目使用 `scratch: true`（被拒绝自动回退） |
| `RESET_CHAT_PER_REQUEST` | `true` | 每次请求在常驻项目下开/重置干净子对话（同号支持并发） |
| `KEEPALIVE_INTERVAL_SECONDS` | `21600` | 定时 `get-session` + 额度 + 自动存储检查间隔（秒，默认 6h） |
| `GENERATION_TIMEOUT_SECONDS` | `420` | 单轮推理最长等待时间（秒） |
| `MAX_ACCOUNT_RETRIES` | `2` | 失败时跨账号自动重试次数 |
| `DEFAULT_PROXY` | 空 | 新导入账号默认代理（`http://` 或 `socks5://`） |
| `SESSION_WARN_HOURS` | `72` | 距会话过期少于该小时数时在面板高亮告警 |
| `AUTO_CLEAN_STORAGE_PERCENT` | `90` | `storage_fill` 达到阈值时自动删除本服务创建的旧临时项目（`0` 关闭） |
| `LONG_PROMPT_MODE` | `chunk` | 超 16k 字符处理模式：`chunk`（无损分片）/ `truncate`（极速截断）/ `reject`（快速报错） |
| `MAX_PROMPT_CHARS` | `15500` | 单段请求字符安全上限（低于上游 16,000 硬限） |
| `MAX_PROMPT_CHUNKS` | `24` | `chunk` 模式最多分片数（1~48；默认 24 段 ≈ 367k 字符） |
| `SERIALIZE_PER_ACCOUNT` | `true` | 是否按账号 FIFO 串行排队（推荐开启，避免同号并发报 `workspace_turn_busy`） |
| `QUEUE_WAIT_SECONDS` | `120` | 账号并发槽位全满时的最长排队等待时间（秒） |

---

## 常见问题

- **Q：会话 30 天后会过期吗？能自动续期吗？**
  `freecode.sh` 使用 Better Auth Cookie 会话（默认 30 天）。本服务会定时调用 `GET /api/auth/get-session` 并自动吸收回写 `Set-Cookie`（若服务端开启滑动续期即可持续延期）。由于登录接口受 Cloudflare Turnstile 等保护，不支持纯 HTTP 静默重登；遇硬过期时用扩展点一下重新导入即可。
- **Q：需要手动点「重置项目」或回网页清理存储吗？**
  **不需要。** 系统会为每个账号自动创建并复用 1 个常驻 `scratch` 项目；达到 `AUTO_CLEAN_STORAGE_PERCENT` 阈值或撞存储/项目上限时会自动远程清理旧的 `api-workspace` / `scratch` 临时项目（不动用户个人项目）；云项目每日时长（480 分钟）耗尽也会自动冷却等待重置。
- **Q：并发默认多少？会不会打爆报错？**
  账号与 API Key 并发上限默认 `0`（不额外截断），且网关默认开启 **`SERIALIZE_PER_ACCOUNT=true`** 按单账号 FIFO 排队串行，配合 `QUEUE_WAIT_SECONDS=120` 等待和 `workspace_turn_busy` 自动退避重试，避免单号并发撞车；多账号会自动轮询并行。
- **Q：工具调用效果和耗时如何？**
  经 **`<<<RELAY>>>`** 纯文本协议桥接后，在 **DeepSeek Harness（`dsh`）** 中已实测 **35 个工具全量透传、单轮多工具并发、本地文件读写** 跑通。短对话约 4~7s；带长上下文分片的工具轮次约 15~45s（取决于模型和分片数，`free` 稳、`gemini-neon` 快）。适合公开测试仓库的小任务与脚本。
- **Q：能不能直接暴露公网？**
  Docker Compose 和示例命令默认只监听 `127.0.0.1`。如确需外网访问，请务必配合 HTTPS 反向代理、强 `ADMIN_PASSWORD`、`ADMIN_COOKIE_SECURE=true` 以及 API Key 鉴权。

---

## 路线图

- [ ] 可选 Anthropic `POST /v1/messages` 直连支持（当前经 Magpie 中转即可使用）
- [ ] 多账号并发压测与延迟/额度趋势图
- [ ] 可选 Webhook / Telegram 会话即将过期与异常告警
- [ ] Chrome Web Store / Edge 扩展打包发布流程

---

## 安全须知

`data/` 目录包含账号会话 Cookie、API 密钥、管理员认证哈希与调用日志，`.env` 包含部署密码，均已在 `.gitignore` 与 `.dockerignore` 中默认排除。部署与分享时请确认：

- **绝不提交或外发** `.env`、`data/`、`*.har` 或未打码的 Cookie / Key 截图；
- **不要**将 `data/` 放入公开网盘或自动同步备份目录；
- Linux 下 `accounts.json`、`api_keys.json`、`admin_auth.json`、`.session_secret` 会自动以 `0600` 权限落盘；
- 网关与控制台默认仅绑定 `127.0.0.1`，公网部署务必加 HTTPS 反代与强鉴权；
- 如发现安全问题，请按 [SECURITY.md](./SECURITY.md) 私密反馈，勿直接发公开 Issue。

---

## 免责声明

- 本项目仅供**个人学习与技术研究**使用，为非官方社区工具，与 `freecode.sh` / Freecode Inc. 没有任何隶属、赞助或授权关系。
- 使用前请自行确认是否符合 `freecode.sh` 服务条款、隐私政策及当地法律法规；**严禁将本项目用于恶意滥用、绕过风控/验证码、商业倒卖或任何违法违规用途**。
- `freecode.sh` 服务条款包含 *standing content license*，请勿将涉密、私有或受保密协议约束的代码及数据发送至上游。
- 本项目不伪造广告/赞助上报、不提供绕过 Turnstile / 验证码的功能。
- 因使用本项目产生的账号限制、封禁、数据泄露、费用或其他任何直接/间接后果，均由使用者自行承担。

---

## 贡献与开源规则

欢迎提交 Issue 或 Pull Request，参与前请阅读 [CONTRIBUTING.md](./CONTRIBUTING.md) 与 [SECURITY.md](./SECURITY.md)。

- 开源协议：[MIT License](./LICENSE)
- 第三方组件许可证清单：[NOTICE](./NOTICE)
- 社区交流：[LINUX DO](https://linux.do/)（感谢社区的分享与交流，欢迎前往讨论反馈）
- 协议致谢：Desktop 通道（OAuth Device Flow / RFC 9449 DPoP / `api.freecode.sh` 原生推理接口）的公开协议研究参考了 [`2951461586/FreeCode2API`](https://github.com/2951461586/FreeCode2API)（作者 `lizi`）的文档说明，本项目相关代码全部使用 Python 独立实现。
