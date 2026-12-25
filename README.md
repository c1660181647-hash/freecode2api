# freecode2api

轻量级、非官方的 `freecode.sh` 多账号 Cookie + WebSocket 代理网关，对外提供标准 OpenAI 兼容接口（同时支持 `/v1/chat/completions` 与 `/v1/responses`），可作为 Custom Provider 接入 **Magpie（喜鹊）**、**Codex CLI**、**OpenCode** 或任意 OpenAI SDK 客户端。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776ab.svg)](./requirements.txt)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688.svg)](https://fastapi.tiangolo.com)

> **重要提醒**：本项目仅供个人学习与技术研究使用，与 `freecode.sh` / Freecode Inc. 无关。`freecode.sh` 条款包含 *standing content license*（可能收集提示词、工具输出与源码上下文用于训练及广告匹配），**切勿将私有代码、公司仓库或密钥路由到本服务**。完整条款见下方[免责声明](#免责声明)。

---

## 核心特性

- **双协议 OpenAI 兼容**
  - `GET /v1/models`、`GET /v1/models/{model_id}`（动态同步上游 `funded-models`）
  - `POST /v1/chat/completions`（流式 SSE / 非流式、`reasoning_content`、真实 `usage` 含 `cached_tokens` / `reasoning_tokens`）
  - `POST /v1/responses`（兼容新版 Codex CLI 直连，支持流式 SSE 事件与 `function_call` / `function_call_output`）
- **Prompt 级 Tool Calling 桥接**
  - 上游为封装云端 Agent，不接收原生 `tools` 数组。内置 **`host_fn_*` 双向别名映射 + 防沙箱协议 + 低延迟流式 `<tool_call>` 解析器**，可在 `free`（DeepSeek 4.1 Flash）上完成多轮 `read_file` → `write_file` / `shell` 编码任务，避免误触云端 `/workspace`。
- **多账号号池与免维护自愈**
  - 支持导入：自带浏览器扩展一键推送 / 原始 `Cookie` 头 / DevTools `Copy as cURL`（bash & cmd）/ **裸 `Value` token 值**（自动补全 `__Secure-freecode.session_token=`）/ Cookie-Editor JSON 数组
  - 并发校验导入与定时 `GET /api/auth/get-session` 滑动保活，自动吸收并持久化响应中的 `Set-Cookie`
  - **账号与 API Key 并发上限均支持自定义，默认 `0`（无限并发 `∞`）**
  - 每账号自动复用 1 个常驻 `scratch` 项目并按请求重置子对话，避免撞 `DAILY_PROJECT_LIMIT` / `OWNER_PROJECT_LIMIT`
  - **自动存储清理与时长熔断**：`storage_fill >= AUTO_CLEAN_STORAGE_PERCENT`（默认 90%）或遇到 `UNSAVED_ACCOUNT_STORAGE` / `OWNER_PROJECT_LIMIT` 时，自动远程删除本服务创建的旧 `api-workspace` / `scratch` 临时项目（**不会碰用户自建的个人项目**）；云项目时长耗尽（`canStart: false`）时自动冷却到重置时间并切号
  - 账号级 HTTP / SOCKS5 代理隔离（规避 `vpn_blocked`），基于 `usedRatio` 与错误码自动轮询及失败切换
- **开箱即用 Web 管理面板**
  - **顶栏一键下载** Chrome / Edge Cookie 获取扩展（`GET /admin/extension.zip`）
  - 账号池：搜索、状态筛选、单行一键启用/停用、测试结果弹窗、批量启用/禁用/保活/改并发/改代理/清冷却/**选中导出**/删除、**导出账号（JSON / TXT 与批量导入无缝互通）**、编辑弹窗内一键清理临时项目与重置项目
  - API Keys：创建/编辑名称与并发上限、默认脱敏显示防截图泄露、一键复制完整 Key
  - **在线对话**：免填 API Key（走管理面板登录态）、多轮气泡、流式/停止、思考过程折叠、`tool_calls` 可视化卡片、可选 System/Tools 抽屉
  - 调用日志：搜索/筛选/点击查看详情/一键清空；接入页内置 Magpie / Codex CLI / cURL 一键复制片段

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

### 1. Magpie（喜鹊）

添加 **Custom Provider**（OpenAI 兼容）：
- **Base URL**：`http://<host>:18710/v1`
- **API Key**：管理面板创建的 `sk-freecode-...` 或 `.env` 中的 `API_KEY`
- **Models**：`free`（DeepSeek 4.1 Flash 12-14）、`muse-ember`（Muse Ember 1.1）

Magpie 会自动把本服务的 `/v1/chat/completions` 翻译为 Anthropic `/v1/messages`、OpenAI `/v1/responses` 等协议。

### 2. Codex CLI 直连（`~/.codex/config.toml`）

```toml
model = "free"
model_provider = "freecode2api"

[model_providers.freecode2api]
name = "freecode2api"
base_url = "http://<host>:18710/v1"
wire_api = "responses"
env_key = "FREECODE_API_KEY"
```

### 3. OpenAI 兼容 cURL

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
| `GENERATION_TIMEOUT_SECONDS` | `180` | 单轮推理最长等待时间（秒） |
| `MAX_ACCOUNT_RETRIES` | `2` | 失败时跨账号自动重试次数 |
| `DEFAULT_PROXY` | 空 | 新导入账号默认代理（`http://` 或 `socks5://`） |
| `SESSION_WARN_HOURS` | `72` | 距会话过期少于该小时数时在面板高亮告警 |
| `AUTO_CLEAN_STORAGE_PERCENT` | `90` | `storage_fill` 达到阈值时自动删除本服务创建的旧临时项目（`0` 关闭） |

---

## 常见问题

- **Q：会话 30 天后会过期吗？能自动续期吗？**
  `freecode.sh` 使用 Better Auth Cookie 会话（默认 30 天）。本服务会定时调用 `GET /api/auth/get-session` 并自动吸收回写 `Set-Cookie`（若服务端开启滑动续期即可持续延期）。由于登录接口受 Cloudflare Turnstile 等保护，不支持纯 HTTP 静默重登；遇硬过期时用扩展点一下重新导入即可。
- **Q：需要手动点「重置项目」或回网页清理存储吗？**
  **不需要。** 系统会为每个账号自动创建并复用 1 个常驻 `scratch` 项目；达到 `AUTO_CLEAN_STORAGE_PERCENT` 阈值或撞存储/项目上限时会自动远程清理旧的 `api-workspace` / `scratch` 临时项目（不动用户个人项目）；云项目每日时长（480 分钟）耗尽也会自动冷却等待重置。
- **Q：并发默认多少？**
  账号与 API Key 均默认 `0`（无限并发 `∞`），可随时在编辑弹窗或批量操作栏修改。注意上游若对单账号限并发，触发 `model_account_concurrency_limited` 时会自动冷却并切换其他账号。
- **Q：工具调用效果和耗时如何？**
  Prompt 级桥接不如官方原生 Function Calling 稳定，每轮工具调用约 20~30s，适合公开测试仓库的小任务与脚本；超大文件写入或复杂并发工具调用偶发格式误差属正常边界。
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
