const SESSION_COOKIE_NAME = "__Secure-freecode.session_token";
const AUTH_URL = "https://auth.freecode.sh/";
const LOGIN_URL = "https://freecode.sh/";

let currentCookieHeader = "";
let currentTokenValue = "";
let cachedAdminToken = "";

const $ = (id) => document.getElementById(id);

function formatExpiry(expSec) {
  if (!expSec) return "";
  const diff = Math.floor(expSec - Date.now() / 1000);
  if (diff <= 0) return "已过期";
  const d = Math.floor(diff / 86400);
  const h = Math.floor((diff % 86400) / 3600);
  return d > 0 ? `剩余 ${d}天 ${h}h` : `剩余 ${h}h`;
}

function showMsg(text, kind = "ok") {
  const el = $("pushMsg");
  el.textContent = text;
  el.className = "msg " + kind;
  el.classList.remove("hidden");
}

async function loadCookies() {
  $("statusBadge").textContent = "检测中...";
  $("statusBadge").className = "badge";
  $("statusDot").className = "dot";

  try {
    const cookies = await chrome.cookies.getAll({ url: AUTH_URL });
    const session = cookies.find((c) => c.name === SESSION_COOKIE_NAME && c.value);

    if (!session) {
      currentCookieHeader = "";
      currentTokenValue = "";
      $("statusDot").className = "dot err";
      $("statusBadge").textContent = "未检测到登录态";
      $("statusBadge").className = "badge err";
      $("expiryText").textContent = "";
      $("tokenInfo").textContent = `未在 auth.freecode.sh 找到 ${SESSION_COOKIE_NAME}，请先登录。`;
      $("actionsFound").classList.add("hidden");
      $("pushCard").classList.add("hidden");
      $("actionsMissing").classList.remove("hidden");
      return;
    }

    currentTokenValue = session.value;
    currentCookieHeader = `${session.name}=${session.value}`;
    const masked =
      session.value.length > 16
        ? `${session.value.slice(0, 8)}••••••${session.value.slice(-6)}`
        : "••••••";

    $("statusDot").className = "dot ok";
    $("statusBadge").textContent = "已找到登录态";
    $("statusBadge").className = "badge ok";
    $("expiryText").textContent = formatExpiry(session.expirationDate);
    $("tokenInfo").textContent = `${session.name} = ${masked}`;
    $("previewBox").value = currentCookieHeader;
    $("actionsMissing").classList.add("hidden");
    $("actionsFound").classList.remove("hidden");
    $("pushCard").classList.remove("hidden");
  } catch (err) {
    $("statusDot").className = "dot err";
    $("statusBadge").textContent = "读取失败";
    $("statusBadge").className = "badge err";
    $("tokenInfo").textContent = String(err?.message || err);
  }
}

async function copyString(str, btn, okLabel) {
  const prev = btn.textContent;
  try {
    await navigator.clipboard.writeText(str);
    btn.textContent = okLabel;
    setTimeout(() => (btn.textContent = prev), 1400);
  } catch {
    const box = $("previewBox");
    box.value = str;
    box.closest("details").open = true;
    box.select();
    document.execCommand("copy");
    btn.textContent = okLabel;
    setTimeout(() => (btn.textContent = prev), 1400);
  }
}

async function loadSavedConfig() {
  const data = await chrome.storage.local.get({
    serverUrl: "http://127.0.0.1:18710",
    adminUser: "admin",
    adminSecret: "",
    adminSessionToken: "",
    accProxy: "",
  });
  $("serverUrl").value = data.serverUrl || "http://127.0.0.1:18710";
  $("adminUser").value = data.adminUser || "admin";
  $("adminSecret").value = data.adminSecret || "";
  cachedAdminToken = data.adminSessionToken || "";
  $("accProxy").value = data.accProxy || "";
}

async function saveConfig(extra = {}) {
  await chrome.storage.local.set({
    serverUrl: $("serverUrl").value.trim().replace(/\/+$/, ""),
    adminUser: $("adminUser").value.trim() || "admin",
    adminSecret: $("adminSecret").value.trim(),
    accProxy: $("accProxy").value.trim(),
    ...extra,
  });
}

async function ensureOriginPermission(baseUrl) {
  let u;
  try {
    u = new URL(baseUrl);
  } catch {
    throw new Error("服务地址格式无效，例如 http://127.0.0.1:18710");
  }
  const pattern = `${u.origin}/*`;
  const has = await chrome.permissions.contains({ origins: [pattern] });
  if (has) return;
  const granted = await chrome.permissions.request({ origins: [pattern] });
  if (!granted) throw new Error("未授予访问该服务地址的权限");
}

async function doImportRequest(baseUrl, authToken, payload) {
  const headers = { "Content-Type": "application/json" };
  if (authToken) headers["Authorization"] = `Bearer ${authToken}`;
  return fetch(`${baseUrl}/admin/accounts/import`, {
    method: "POST",
    credentials: "include",
    headers,
    body: JSON.stringify(payload),
  });
}

async function tryAdminLogin(baseUrl, username, password) {
  const res = await fetch(`${baseUrl}/admin/login`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!res.ok) return "";
  try {
    const d = await res.json();
    return d?.session_token || "";
  } catch {
    return "";
  }
}

async function pushToServer() {
  if (!currentCookieHeader) return;
  const baseUrl = $("serverUrl").value.trim().replace(/\/+$/, "");
  const adminUser = $("adminUser").value.trim() || "admin";
  const adminSecret = $("adminSecret").value.trim();
  const label = $("accLabel").value.trim() || null;
  const proxy = $("accProxy").value.trim() || null;
  if (!baseUrl) {
    showMsg("请填写 freecode2api 服务地址", "err");
    return;
  }

  const btn = $("pushBtn");
  btn.disabled = true;
  btn.textContent = "推送校验中...";
  $("pushMsg").classList.add("hidden");

  const payload = {
    cookie: currentCookieHeader,
    label,
    proxy,
    max_concurrency: 0,
    verify: true,
    use_scratch_project: true,
  };

  try {
    await saveConfig();
    await ensureOriginPermission(baseUrl);

    // 1. Try cached session token or provided ADMIN_KEY (or existing browser cookie if blank)
    let res = await doImportRequest(baseUrl, cachedAdminToken || adminSecret, payload);

    // 2. If 401 and secret looks like a panel password, auto-login via /admin/login and retry once
    if (res.status === 401 && adminSecret) {
      let directRes = await doImportRequest(baseUrl, adminSecret, payload);
      if (directRes.status === 401) {
        const newTok = await tryAdminLogin(baseUrl, adminUser, adminSecret);
        if (newTok) {
          cachedAdminToken = newTok;
          await saveConfig({ adminSessionToken: newTok });
          res = await doImportRequest(baseUrl, newTok, payload);
        } else {
          res = directRes;
        }
      } else {
        res = directRes;
      }
    }

    let data = null;
    try {
      data = await res.json();
    } catch {}
    if (res.status === 401) {
      cachedAdminToken = "";
      await saveConfig({ adminSessionToken: "" });
      throw new Error("鉴权失败：请填面板登录密码（或 .env 的 ADMIN_KEY，注意不是对话用的 API Key）");
    }
    if (!res.ok) {
      throw new Error((data && (data.detail || data.message)) || `HTTP ${res.status}`);
    }
    const email = data?.account?.email || data?.account?.label || data?.account?.id || "";
    const warn = data?.sync_warning ? `（提示: ${data.sync_warning}）` : "";
    showMsg(`导入成功：${email}${warn}`, data?.sync_warning ? "warn" : "ok");
  } catch (err) {
    showMsg(String(err?.message || err), "err");
  } finally {
    btn.disabled = false;
    btn.textContent = "推送并导入账号池";
  }
}

$("refreshBtn").addEventListener("click", loadCookies);
$("copyBtn").addEventListener("click", () => copyString(currentCookieHeader, $("copyBtn"), "已复制 ✓"));
$("copyTokenOnlyBtn").addEventListener("click", () => copyString(currentTokenValue, $("copyTokenOnlyBtn"), "已复制 ✓"));
$("openLoginBtn").addEventListener("click", () => chrome.tabs.create({ url: LOGIN_URL }));
$("pushBtn").addEventListener("click", pushToServer);

loadSavedConfig();
loadCookies();
