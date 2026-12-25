# freecode2api Cookie 助手（Chrome / Edge 扩展）

无需打开 F12、无需手动找 Cookie，一键读取 `auth.freecode.sh` 的 HttpOnly 登录态 Cookie（`__Secure-freecode.session_token`），支持**一键复制**或**一键推送到你的 `freecode2api` 账号池**。

## 安装方法（3 步）

1. 打开浏览器扩展管理页：
   - Chrome：`chrome://extensions/`
   - Edge：`edge://extensions/`
2. 打开右上角 **「开发者模式」**。
3. 点击 **「加载已解压的扩展程序」**，选择本目录（`freecode2api/extension/`）。

## 使用方法

1. 在浏览器里登录 [freecode.sh](https://freecode.sh)。
2. 点击浏览器工具栏里的 **freecode2api Cookie 助手** 图标。
3. 选择：
   - **一键复制 Cookie** → 粘贴到 `freecode2api` 面板的「+ 导入 Cookie」框；
   - 或展开 **一键推送到 freecode2api** → 填入服务地址（如 `http://127.0.0.1:18710`）和 **面板登录密码**（或 `.env` 里的 `ADMIN_KEY`，自动记住登录态 7 天，之后点一下就能推；注意**不要**填对话用的 `sk-freecode-...` API Key）。

## 隐私与权限说明

- `cookies` + `host_permissions` **仅限定在** `https://auth.freecode.sh/*` 与 `https://freecode.sh/*`。
- 推送到自建服务时才会通过 `optional_host_permissions` 按需向你申请目标地址的访问权限。
- 无任何后台脚本、无埋点、不会向任何第三方服务器发送数据。
