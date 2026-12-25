from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import httpx

from .accounts import (
    Account,
    merge_set_cookie_headers,
    parse_iso_timestamp,
    pool,
)
from .config import settings

DEFAULT_PLUGINS_JSON = json.dumps(
    {"enabled": ["chrome", "debugging", "react"], "custom": []},
    separators=(",", ":"),
)
EMPTY_PLUGINS_JSON = json.dumps({"enabled": [], "custom": []}, separators=(",", ":"))
NEON_SUMMARY_PREFIX = "[freecode:neon-summary]"

# Known error categories derived from freecode.sh client api-BURDme48.js
_AUTH_FATAL_CODES = {
    "SIGN_IN_REQUIRED",
    "authentication_required",
    "registered_account_required",
    "invalid_session",
    "unauthenticated",
    "device_revoked",
    "account_blocked",
    "session_not_fresh",
}
_DAILY_BUDGET_CODES = {
    "model_user_daily_budget_exhausted",
    "model_promo_credit_exhausted",
    "provider_usage_limit_reached",
    "provider_third_party_quota",
    "model_budget_exhausted",
    "model_token_budget_exhausted",
    "model_spend_budget_exhausted",
}
_RATE_LIMIT_CODES = {
    "model_rate_limited",
    "model_device_rate_limited",
    "rate_limited",
    "too_many_requests",
    "model_risk_throttled",
}
_BUSY_CODES = {
    "model_account_concurrency_limited",
    "workspace_turn_busy",
    "local_chat_busy",
    "turn_running_in_other_chat",
}
_PROJECT_LIMIT_CODES = {
    "OWNER_PROJECT_LIMIT",
    "DAILY_PROJECT_LIMIT",
    "IP_PROJECT_LIMIT",
    "UNSAVED_ACCOUNT_STORAGE",
}
_TRANSIENT_CODES = {
    "model_gateway_unavailable",
    "model_gateway_timeout",
    "model_capacity_unavailable",
    "model_admission_unavailable",
    "TURN_TIMEOUT",
    "TURN_FAILED",
    "TURN_NO_REPLY",
    "network_unavailable",
    "auth_network_unavailable",
    "connection_timeout",
    "internal_error",
}


class FreecodeError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        cooldown_seconds: float = 0.0,
        disable_account: bool = False,
        recreate_project: bool = False,
        resets_at: float | None = None,
        raw: Any = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
        self.cooldown_seconds = cooldown_seconds
        self.disable_account = disable_account
        self.recreate_project = recreate_project
        self.resets_at = resets_at
        self.raw = raw


def classify_error(
    code: str | None,
    message: str | None,
    *,
    status: int | None = None,
    retry_after_s: float | None = None,
    resets_at_raw: Any = None,
    raw: Any = None,
) -> FreecodeError:
    c = (code or "unexpected_response").strip() or "unexpected_response"
    msg = (message or c).strip()
    resets_at = parse_iso_timestamp(resets_at_raw)
    now = time.time()

    if c in _AUTH_FATAL_CODES or status == 401:
        return FreecodeError(
            c,
            f"账号登录态失效或被限制 ({c}): {msg}",
            status=status or 401,
            retryable=True,
            cooldown_seconds=3600,
            disable_account=True,
            raw=raw,
        )
    if c == "vpn_blocked":
        return FreecodeError(
            c,
            f"IP/VPN 被拦截 ({c})，请为该账号配置住宅/可用代理: {msg}",
            status=status or 403,
            retryable=True,
            cooldown_seconds=600,
            raw=raw,
        )
    if c == "monetization_turn_limit":
        return FreecodeError(
            c,
            f"触发上游赞助/回合限制 ({c}): {msg}",
            status=status or 429,
            retryable=True,
            cooldown_seconds=900,
            raw=raw,
        )
    if c in _DAILY_BUDGET_CODES:
        cd = max(300.0, (resets_at - now)) if resets_at and resets_at > now else 3600.0
        return FreecodeError(
            c,
            f"账号日额度耗尽 ({c}): {msg}",
            status=status or 429,
            retryable=True,
            cooldown_seconds=cd,
            resets_at=resets_at,
            raw=raw,
        )
    if c in _RATE_LIMIT_CODES or status == 429:
        cd = max(15.0, float(retry_after_s or 60.0))
        return FreecodeError(
            c,
            f"触发限流 ({c}): {msg}",
            status=status or 429,
            retryable=True,
            cooldown_seconds=cd,
            raw=raw,
        )
    if c in _BUSY_CODES:
        return FreecodeError(
            c,
            f"账号会话繁忙 ({c}): {msg}",
            status=status or 409,
            retryable=True,
            cooldown_seconds=10.0,
            raw=raw,
        )
    if c in _PROJECT_LIMIT_CODES:
        return FreecodeError(
            c,
            f"项目数量或存储受限 ({c}): {msg}",
            status=status or 429,
            retryable=True,
            cooldown_seconds=1800.0,
            resets_at=resets_at,
            raw=raw,
        )
    if status == 404 or "project not found" in msg.lower():
        return FreecodeError(
            c,
            msg,
            status=404,
            retryable=True,
            recreate_project=True,
            raw=raw,
        )
    if c == "prompt_too_long" or "16,000 characters" in msg.lower():
        return FreecodeError(
            "prompt_too_long",
            f"单次请求超过上游 16,000 字符限制: {msg}",
            status=400,
            retryable=False,
            raw=raw,
        )
    if c in _TRANSIENT_CODES or (status is not None and (status == 408 or status >= 500)):
        return FreecodeError(
            c,
            f"上游临时异常 ({c}): {msg}",
            status=status or 502,
            retryable=True,
            cooldown_seconds=30.0,
            raw=raw,
        )
    return FreecodeError(c, msg, status=status or 400, retryable=False, raw=raw)


def _extract_error_payload(body: Any, status: int) -> tuple[str, str, Any]:
    if isinstance(body, dict):
        code = body.get("code") or body.get("error") or body.get("errorCode") or f"http_{status}"
        msg = body.get("message") or body.get("error_description") or body.get("error") or str(code)
        resets = body.get("resetsAt") or body.get("resets_at")
        return str(code), str(msg), resets
    if isinstance(body, str) and body.strip():
        return f"http_{status}", body.strip()[:300], None
    return f"http_{status}", f"HTTP {status}", None


@dataclass
class StreamEvent:
    kind: str  # "text" | "reasoning" | "usage" | "fallback" | "done"
    text: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    fallback_from: str | None = None
    finish_reason: str | None = None
    message_id: str | None = None


class ConversationReducer:
    """Python port of Freecode WebSocket `im()` reducer for /projects/:id/events?history=page&v=2."""

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.ready = False
        self.epoch: str | None = None
        self.seq: int | None = None
        self.status: dict[str, Any] = {}
        self.messages: list[dict[str, Any]] = []
        self.positions: dict[str, int] = {}
        self._pending_status: dict[str, Any] | None = None
        self._pending_messages: list[dict[str, Any]] = []
        self._pending_positions: dict[str, int] = {}
        self._pending_epoch: str | None = None
        self._pending_seq: int | None = None

    def apply(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype == "snapshot":
            st = frame.get("status") or {}
            if st.get("id") and st["id"] != self.project_id:
                raise FreecodeError("unexpected_response", "收到其他项目的 snapshot")
            self.ready = False
            self._pending_status = dict(st)
            self._pending_messages = []
            self._pending_positions = {}
            self._pending_epoch = frame.get("epoch")
            self._pending_seq = frame.get("seq")
            return

        if ftype == "ready":
            if self._pending_status is not None:
                self.status = self._pending_status
                self.messages = self._pending_messages
                self.positions = self._pending_positions
                self.epoch = frame.get("epoch") if frame.get("epoch") is not None else self._pending_epoch
                self.seq = frame.get("seq") if frame.get("seq") is not None else self._pending_seq
                self._pending_status = None
                self._pending_messages = []
                self._pending_positions = {}
            else:
                if frame.get("epoch") is not None:
                    self.epoch = frame.get("epoch")
                if frame.get("seq") is not None:
                    self.seq = frame.get("seq")
            self.ready = True
            return

        target_status = self.status if self.ready else (self._pending_status if self._pending_status is not None else self.status)
        target_msgs = self.messages if self.ready else (self._pending_messages if self._pending_status is not None else self.messages)
        target_pos = self.positions if self.ready else (self._pending_positions if self._pending_status is not None else self.positions)

        if ftype == "status":
            st = frame.get("status") or {}
            target_status.clear()
            target_status.update(st)
            if frame.get("epoch") is not None:
                if self.ready:
                    self.epoch = frame["epoch"]
                else:
                    self._pending_epoch = frame["epoch"]
            if frame.get("seq") is not None:
                if self.ready:
                    self.seq = frame["seq"]
                else:
                    self._pending_seq = frame["seq"]
            return

        if ftype == "messages":
            for msg in frame.get("messages") or []:
                mid = msg.get("id")
                if not mid:
                    continue
                if mid in target_pos:
                    target_msgs[target_pos[mid]] = self._merge_msg(target_msgs[target_pos[mid]], msg)
                else:
                    target_pos[mid] = len(target_msgs)
                    target_msgs.append(dict(msg))
            if frame.get("epoch") is not None and self.ready:
                self.epoch = frame["epoch"]
            if frame.get("seq") is not None and self.ready:
                self.seq = frame["seq"]
            return

        if ftype == "delta":
            mid = frame.get("messageId")
            part_type = frame.get("part") or "text"
            text = frame.get("text") or ""
            ordinal = frame.get("ordinal")
            if not mid:
                return
            if mid in target_pos:
                msg = target_msgs[target_pos[mid]]
            else:
                msg = {"id": mid, "type": "assistant", "content": []}
                target_pos[mid] = len(target_msgs)
                target_msgs.append(msg)
            content = list(msg.get("content") or [])
            delta_id = f"delta:{part_type}:{ordinal}" if ordinal is not None else None
            match_idx = -1
            if delta_id:
                for i, c in enumerate(content):
                    if c.get("id") == delta_id:
                        match_idx = i
                        break
            elif content and content[-1].get("type") == part_type:
                match_idx = len(content) - 1
            if match_idx >= 0:
                cur = dict(content[match_idx])
                cur["text"] = f"{cur.get('text') or ''}{text}"
                content[match_idx] = cur
            else:
                entry: dict[str, Any] = {"type": part_type, "text": text}
                if delta_id:
                    entry["id"] = delta_id
                content.append(entry)
            msg["content"] = content

    @staticmethod
    def _merge_msg(prev: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
        prev_content = prev.get("content") or []
        delta_parts = [c for c in prev_content if str(c.get("id") or "").startswith("delta:")]
        if not delta_parts:
            return dict(incoming)
        inc_content = list(incoming.get("content") or [])
        text_cnt = sum(1 for c in inc_content if c.get("type") == "text")
        reason_cnt = sum(1 for c in inc_content if c.get("type") == "reasoning")
        for dp in delta_parts:
            did = str(dp.get("id") or "")
            m = re.match(r"^delta:(text|reasoning):(\d+)$", did)
            ordinal = int(m.group(2)) if m else 0
            ptype = dp.get("type")
            if (text_cnt if ptype == "text" else reason_cnt) <= ordinal:
                inc_content.append(dp)
        out = dict(incoming)
        out["content"] = inc_content
        return out

    @staticmethod
    def extract_text_parts(msg: dict[str, Any]) -> tuple[str, str]:
        """Return (assistant_text, reasoning_text) for a single message dict."""
        content = msg.get("content") or []
        text_chunks: list[str] = []
        reason_chunks: list[str] = []
        for part in content:
            ptype = part.get("type")
            ptext = part.get("text") or ""
            if ptype == "text":
                text_chunks.append(ptext)
            elif ptype == "reasoning":
                if ptext.startswith(NEON_SUMMARY_PREFIX):
                    ptext = ptext[len(NEON_SUMMARY_PREFIX) :]
                reason_chunks.append(ptext)
        joined_text = "".join(text_chunks) if text_chunks else (msg.get("text") or "")
        joined_reason = "".join(reason_chunks)
        return joined_text, joined_reason


def _extract_usage(usage_raw: Any) -> dict[str, int]:
    if not isinstance(usage_raw, dict):
        return {}
    inp = int(usage_raw.get("input") or 0)
    out = int(usage_raw.get("output") or 0)
    reasoning = int(usage_raw.get("reasoning") or 0)
    cache_read = int(usage_raw.get("cacheRead") or 0)
    cache_write = int(usage_raw.get("cacheWrite") or 0)
    return {
        "input": inp,
        "output": out,
        "reasoning": reasoning,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "prompt_tokens": inp + cache_read + cache_write,
        "completion_tokens": out,
        "reasoning_tokens": reasoning,
        "cached_tokens": cache_read,
    }


def _parse_ws_payload(raw_data: str | bytes, buf: list[str]) -> list[dict[str, Any]]:
    if isinstance(raw_data, bytes):
        chunk = raw_data.decode("utf-8", errors="replace")
    else:
        chunk = raw_data
    if not chunk:
        return []
    combined = "".join(buf) + chunk
    # Handle single JSON object frames as well as NDJSON lines
    stripped = combined.strip()
    if not stripped:
        buf.clear()
        return []
    if "\n" not in stripped:
        try:
            obj = json.loads(stripped)
            buf.clear()
            return [obj] if isinstance(obj, dict) else []
        except json.JSONDecodeError:
            buf.append(chunk)
            return []
    lines = combined.split("\n")
    out: list[dict[str, Any]] = []
    # Keep trailing partial line if not newline-terminated
    if not chunk.endswith("\n"):
        tail = lines.pop()
        buf.clear()
        if tail:
            buf.append(tail)
    else:
        buf.clear()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            # Wait for continuation if malformed fragment slipped in
            buf.append(line + "\n")
    return out


class FreecodeClient:
    def __init__(self) -> None:
        self._models_cache: dict[str, Any] | None = None
        self._models_cache_at: float = 0.0

    def _headers(self, account: Account, *, json_body: bool = False, accept: str = "*/*") -> dict[str, str]:
        hdrs = {
            "Accept": accept,
            "Origin": settings.freecode_origin,
            "Referer": f"{settings.freecode_origin}/",
            "User-Agent": settings.user_agent,
            "Cookie": account.cookie_header(),
        }
        if json_body:
            hdrs["Content-Type"] = "application/json"
        return hdrs

    def _make_client(self, account: Account, timeout: float = 30.0) -> httpx.AsyncClient:
        proxy = (account.proxy or "").strip() or None
        if proxy and proxy.startswith(("socks4://", "socks5://", "socks5h://")):
            try:
                import socksio  # noqa: F401
            except ImportError as exc:
                raise FreecodeError(
                    "missing_socks_dependency",
                    "配置了 SOCKS 代理但未安装 socksio，请安装 httpx[socks]",
                    retryable=False,
                ) from exc
        return httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(timeout, connect=15.0),
            follow_redirects=False,
        )

    async def _request(
        self,
        account: Account,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_data: Any = None,
        accept: str = "application/json",
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> tuple[int, Any]:
        url = f"{settings.freecode_auth_base}{path}"
        hdrs = self._headers(account, json_body=json_data is not None, accept=accept)
        try:
            if client is not None:
                resp = await client.request(method, url, params=params, json=json_data, headers=hdrs)
            else:
                async with self._make_client(account, timeout=timeout) as owned:
                    resp = await owned.request(method, url, params=params, json=json_data, headers=hdrs)
        except httpx.TimeoutException as exc:
            raise FreecodeError("connection_timeout", f"请求上游超时: {exc}", retryable=True, cooldown_seconds=15.0) from exc
        except httpx.RequestError as exc:
            raise FreecodeError("network_unavailable", f"请求上游网络错误: {exc}", retryable=True, cooldown_seconds=20.0) from exc

        set_cookies = resp.headers.get_list("set-cookie")
        if set_cookies and merge_set_cookie_headers(account.cookies, set_cookies):
            account.updated_at = time.time()
            await pool.save()

        raw_body: Any = None
        if resp.status_code != 204 and resp.content:
            try:
                raw_body = resp.json()
            except Exception:
                raw_body = resp.text

        if resp.status_code >= 400:
            code, msg, resets_at = _extract_error_payload(raw_body, resp.status_code)
            retry_after: float | None = None
            ra = resp.headers.get("retry-after")
            if ra and ra.strip().isdigit():
                retry_after = float(ra.strip())
            raise classify_error(
                code,
                msg,
                status=resp.status_code,
                retry_after_s=retry_after,
                resets_at_raw=resets_at,
                raw=raw_body,
            )
        return resp.status_code, raw_body

    async def get_session(self, account: Account, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        _, data = await self._request(account, "GET", "/api/auth/get-session", client=client)
        if not isinstance(data, dict) or not data.get("session") or not data.get("user"):
            raise classify_error("invalid_session", "get-session 返回空会话，Cookie 可能已失效", status=401)
        sess = data["session"]
        user = data["user"]
        account.user_id = user.get("id") or account.user_id
        account.email = user.get("email") or account.email
        account.session_expires_at = parse_iso_timestamp(sess.get("expiresAt"))
        account.session_updated_at = parse_iso_timestamp(sess.get("updatedAt"))
        account.last_seen_at = parse_iso_timestamp(sess.get("lastSeenAt"))
        account.last_keepalive_at = time.time()
        account.last_error = None
        account.last_error_code = None
        account.updated_at = time.time()
        await pool.save()
        return data

    async def get_funded_models(
        self,
        account: Account,
        *,
        force: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        if not force and self._models_cache and (time.time() - self._models_cache_at) < 600:
            return self._models_cache
        _, data = await self._request(
            account,
            "GET",
            "/api/workspace/funded-models",
            params={"launches": "1"},
            client=client,
        )
        if isinstance(data, dict) and data.get("models"):
            self._models_cache = data
            self._models_cache_at = time.time()
            return data
        return data if isinstance(data, dict) else {"models": []}

    def update_models_cache(self, data: dict[str, Any]) -> None:
        if isinstance(data, dict) and isinstance(data.get("models"), list) and data["models"]:
            self._models_cache = data
            self._models_cache_at = time.time()

    def get_cached_models(self) -> list[dict[str, Any]]:
        if self._models_cache and isinstance(self._models_cache.get("models"), list):
            return list(self._models_cache["models"])
        return [
            {"id": "free", "label": "DeepSeek 4.1 Flash 12-14"},
            {"id": "muse-ember", "label": "Muse Ember 1.1"},
        ]

    def get_default_model_id(self) -> str:
        if self._models_cache and self._models_cache.get("defaultModel"):
            return str(self._models_cache["defaultModel"])
        return "muse-ember"

    async def sync_usage(self, account: Account, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        _, data = await self._request(
            account,
            "GET",
            "/api/workspace/usage",
            params={"view": "today"},
            client=client,
        )
        usage = (data or {}).get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict):
            today = usage.get("today") or {}
            if isinstance(today, dict):
                if today.get("usedRatio") is not None:
                    account.daily_used_ratio = float(today["usedRatio"])
                if today.get("resetsAt"):
                    account.daily_resets_at = parse_iso_timestamp(today["resetsAt"])
            totals = usage.get("totals") or {}
            if isinstance(totals, dict):
                if totals.get("messages") is not None:
                    account.totals_messages = int(totals["messages"])
                if totals.get("tokens") is not None:
                    account.totals_tokens = int(totals["tokens"])
        account.updated_at = time.time()
        await pool.save()
        return data if isinstance(data, dict) else {}

    async def sync_cloud_and_storage(self, account: Account, *, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {}

        async def _fetch_ct():
            _, ct = await self._request(account, "GET", "/api/workspace/cloud-time", client=client)
            return ct

        async def _fetch_st():
            _, st = await self._request(account, "GET", "/api/workspace/storage", client=client)
            return st

        ct_res, st_res = await asyncio.gather(_fetch_ct(), _fetch_st(), return_exceptions=True)
        if isinstance(ct_res, dict):
            account.cloud_used_ms = ct_res.get("usedMs")
            account.cloud_limit_ms = ct_res.get("limitMs")
            account.cloud_resets_at = parse_iso_timestamp(ct_res.get("resetsAt"))
            # Automatically cool down until daily reset if upstream marks cloud time exhausted
            if ct_res.get("canStart") is False and account.cloud_resets_at and account.cloud_resets_at > time.time():
                account.cooldown_until = max(account.cooldown_until, account.cloud_resets_at)
                account.last_error_code = "cloud_time_exhausted"
                account.last_error = "云项目每日时长已耗尽，将自动等待重置"
            result["cloud_time"] = ct_res
        if isinstance(st_res, dict) and st_res.get("fill") is not None:
            account.storage_fill = float(st_res["fill"])
            result["storage"] = st_res
        account.updated_at = time.time()
        await pool.save()
        return result

    async def list_projects(self, account: Account, *, client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
        _, data = await self._request(account, "GET", "/api/workspace/projects", client=client)
        return data if isinstance(data, list) else []

    async def cleanup_api_projects(
        self,
        account: Account,
        *,
        include_warm: bool = False,
    ) -> dict[str, Any]:
        """Remotely delete stale API-owned (scratch / api-workspace) projects without touching user projects."""
        deleted: list[str] = []
        errors: list[str] = []
        async with self._make_client(account, timeout=25.0) as client:
            projects = await self.list_projects(account, client=client)
            targets: list[str] = []
            for p in projects:
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id") or "")
                if not pid:
                    continue
                is_api_owned = (p.get("name") == "api-workspace") or (p.get("scratch") is True)
                if not is_api_owned:
                    continue
                if pid == account.warm_project_id and not include_warm:
                    continue
                targets.append(pid)

            for pid in targets:
                try:
                    await self._request(account, "DELETE", f"/api/workspace/projects/{pid}", client=client)
                    deleted.append(pid)
                    if account.warm_project_id == pid:
                        account.warm_project_id = None
                        account.warm_chat_id = None
                except FreecodeError as exc:
                    errors.append(f"{pid}: {exc.code}")
                    if exc.code == "project_delete_rate_limited":
                        break
                await asyncio.sleep(0.25)

            if deleted:
                await pool.save()
                await self.sync_cloud_and_storage(account, client=client)
        return {
            "scanned": len(projects),
            "deleted_count": len(deleted),
            "deleted_ids": deleted,
            "errors": errors,
            "storage_fill": account.storage_fill,
        }

    async def maybe_auto_clean_storage(self, account: Account) -> dict[str, Any] | None:
        threshold = settings.auto_clean_storage_percent
        if threshold <= 0 or account.storage_fill is None or account.storage_fill < threshold:
            return None
        try:
            return await self.cleanup_api_projects(account, include_warm=False)
        except FreecodeError:
            return None

    async def sync_account_full(self, account: Account) -> dict[str, Any]:
        async with self._make_client(account, timeout=25.0) as client:
            session_data = await self.get_session(account, client=client)
            models_res, usage_res, extra_res = await asyncio.gather(
                self.get_funded_models(account, force=True, client=client),
                self.sync_usage(account, client=client),
                self.sync_cloud_and_storage(account, client=client),
                return_exceptions=True,
            )
        cleaned = await self.maybe_auto_clean_storage(account)
        return {
            "session": session_data,
            "models": models_res if isinstance(models_res, dict) else {"models": self.get_cached_models()},
            "usage": usage_res if isinstance(usage_res, dict) else {},
            **(extra_res if isinstance(extra_res, dict) else {}),
            **({"auto_cleanup": cleaned} if cleaned else {}),
        }

    async def create_project(self, account: Account, *, name: str = "api-workspace") -> str:
        project_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "readablePreviewHost": True,
            "id": project_id,
            "name": name[:80],
        }
        if settings.use_scratch_project and account.use_scratch_project:
            payload["scratch"] = True
        try:
            _, data = await self._request(account, "POST", "/api/workspace/projects", json_data=payload)
        except FreecodeError as exc:
            # Fallback if upstream rejects scratch=true for web accounts
            if payload.get("scratch") and exc.status in (400, 422):
                payload.pop("scratch", None)
                _, data = await self._request(account, "POST", "/api/workspace/projects", json_data=payload)
            else:
                raise
        pid = (data or {}).get("id") if isinstance(data, dict) else project_id
        account.warm_project_id = str(pid or project_id)
        account.warm_chat_id = None
        account.updated_at = time.time()
        await pool.save()
        return account.warm_project_id

    async def delete_project(self, account: Account, project_id: str) -> None:
        try:
            await self._request(account, "DELETE", f"/api/workspace/projects/{project_id}")
        finally:
            if account.warm_project_id == project_id:
                account.warm_project_id = None
                account.warm_chat_id = None
                account.updated_at = time.time()
                await pool.save()

    async def ensure_warm_project(self, account: Account) -> str:
        if account.warm_project_id:
            return account.warm_project_id
        # Serialize only warm-project creation so concurrent requests share one project
        async with pool.get_lock(f"proj:{account.id}"):
            if account.warm_project_id:
                return account.warm_project_id
            try:
                return await self.create_project(account)
            except FreecodeError as exc:
                if exc.code in ("UNSAVED_ACCOUNT_STORAGE", "OWNER_PROJECT_LIMIT"):
                    # Self-heal by deleting stale API-owned scratch projects before retrying once
                    await self.cleanup_api_projects(account, include_warm=True)
                    return await self.create_project(account)
                raise

    async def create_or_reset_chat(self, account: Account, project_id: str, *, reset: bool = True) -> str:
        chat_id = str(uuid.uuid4())
        payload: dict[str, Any] = {"id": chat_id}
        if reset:
            payload["reset"] = True
        _, data = await self._request(
            account,
            "POST",
            f"/api/workspace/projects/{project_id}/chats",
            json_data=payload,
        )
        cid = str((data or {}).get("id") or chat_id) if isinstance(data, dict) else chat_id
        account.warm_chat_id = cid
        account.updated_at = time.time()
        await pool.save()
        return cid

    async def send_prompt(
        self,
        account: Account,
        *,
        project_id: str,
        chat_id: str | None,
        text: str,
        funded_model: str,
        view_id: str,
        files: list[dict[str, str]] | None = None,
        plugins_mode: str | None = None,
    ) -> dict[str, Any]:
        operation_id = str(uuid.uuid4())
        mode = plugins_mode or settings.plugins_mode
        plugins_json = EMPTY_PLUGINS_JSON if mode == "empty" else DEFAULT_PLUGINS_JSON
        payload: dict[str, Any] = {
            "plugins": plugins_json,
            "text": text,
            "operationId": operation_id,
            "fundedModel": funded_model,
        }
        if files:
            payload["files"] = files[:4]
        if chat_id and chat_id != project_id:
            path = f"/api/workspace/projects/{project_id}/chats/{chat_id}/prompt"
        else:
            path = f"/api/workspace/projects/{project_id}/prompt"
        params = {"view": view_id}
        try:
            _, data = await self._request(account, "POST", path, params=params, json_data=payload, timeout=45.0)
            return data if isinstance(data, dict) else {"operationId": operation_id}
        except FreecodeError as exc:
            err_blob = f"{exc.code} {exc.message}".lower()
            if mode == "empty" and exc.status in (400, 422) and "plugin" in err_blob:
                payload["plugins"] = DEFAULT_PLUGINS_JSON
                _, data = await self._request(account, "POST", path, params=params, json_data=payload, timeout=45.0)
                return data if isinstance(data, dict) else {"operationId": operation_id}
            if exc.status in (400, 422) and "invalid request body" in err_blob:
                valid = ", ".join(str(m.get("id") or "") for m in self.get_cached_models() if m.get("id"))
                if valid:
                    raise FreecodeError(
                        exc.code,
                        f'上游拒绝请求 (可能是不支持的模型 "{funded_model}"，当前可用模型: {valid}): {exc.message}',
                        status=exc.status,
                        retryable=False,
                        raw=exc.raw,
                    ) from exc
            raise

    async def cancel_turn(self, account: Account, project_id: str, chat_id: str | None) -> None:
        if chat_id and chat_id != project_id:
            path = f"/api/workspace/projects/{project_id}/chats/{chat_id}/cancel"
        else:
            path = f"/api/workspace/projects/{project_id}/cancel"
        try:
            await self._request(account, "POST", path, json_data={}, timeout=10.0)
        except Exception:
            pass

    async def get_snapshot(self, account: Account, project_id: str, chat_id: str | None) -> dict[str, Any]:
        if chat_id and chat_id != project_id:
            path = f"/api/workspace/projects/{project_id}/chats/{chat_id}"
        else:
            path = f"/api/workspace/projects/{project_id}"
        _, data = await self._request(account, "GET", path, params={"history": "page"}, timeout=20.0)
        return data if isinstance(data, dict) else {}

    def _events_ws_url(
        self,
        project_id: str,
        chat_id: str | None,
        *,
        epoch: str | None = None,
        after_seq: int | None = None,
    ) -> str:
        target = f"{project_id}/chats/{urllib.parse.quote(chat_id, safe='')}" if (chat_id and chat_id != project_id) else project_id
        params: dict[str, str] = {"history": "page", "v": "2"}
        if epoch and after_seq is not None:
            params["epoch"] = epoch
            params["afterSeq"] = str(after_seq)
        return f"{settings.ws_auth_base}/api/workspace/projects/{target}/events?{urllib.parse.urlencode(params)}"

    async def _prepare_conversation(self, account: Account) -> tuple[str, str | None]:
        project_id = await self.ensure_warm_project(account)
        chat_id: str | None = None
        if settings.reset_chat_per_request:
            try:
                chat_id = await self.create_or_reset_chat(account, project_id, reset=True)
            except FreecodeError as exc:
                if exc.recreate_project:
                    project_id = await self.create_project(account)
                    try:
                        chat_id = await self.create_or_reset_chat(account, project_id, reset=True)
                    except FreecodeError:
                        chat_id = None
                else:
                    # Fallback to main chat if sub-chat creation isn't supported
                    chat_id = None
        return project_id, chat_id

    async def stream_turn(
        self,
        account: Account,
        *,
        text: str,
        funded_model: str,
        files: list[dict[str, str]] | None = None,
        timeout_seconds: int | None = None,
        plugins_mode: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        from websockets.asyncio.client import connect as ws_connect
        from websockets.exceptions import ConnectionClosed
        from .prompt_bridge import split_prompt_chunks, truncate_prompt

        # Pre-flight handle upstream's 16,000-character limit BEFORE opening chat/WS
        max_chars = settings.max_prompt_chars
        chunks: list[str]
        if len(text) <= max_chars:
            chunks = [text]
        elif settings.long_prompt_mode == "truncate":
            chunks = [truncate_prompt(text, max_chars=max_chars)]
        elif settings.long_prompt_mode == "reject":
            raise FreecodeError(
                "prompt_too_long",
                f"请求长度为 {len(text)} 字符，超过上游限制 ({max_chars} 字符)。请缩短上下文或将 LONG_PROMPT_MODE 设为 chunk / truncate。",
                status=400,
                retryable=False,
            )
        else:
            try:
                chunks = split_prompt_chunks(text, max_chars=max_chars, max_chunks=settings.max_prompt_chunks)
            except ValueError as exc:
                raise FreecodeError(
                    "prompt_too_long",
                    f"请求长度为 {len(text)} 字符，超过自动分片上限（{settings.max_prompt_chunks} 段，约 {(max_chars - 180) * settings.max_prompt_chunks} 字符）。请精简系统提示词或历史记录。",
                    status=400,
                    retryable=False,
                ) from exc

        deadline = time.monotonic() + float(timeout_seconds or settings.generation_timeout_seconds)
        view_id = str(uuid.uuid4())
        project_id, chat_id = await self._prepare_conversation(account)

        reducer = ConversationReducer(project_id)
        ws_url = self._events_ws_url(project_id, chat_id)
        ws_headers = {
            "Cookie": account.cookie_header(),
            "User-Agent": settings.user_agent,
        }
        proxy = (account.proxy or "").strip() or None
        if proxy and proxy.startswith(("socks4://", "socks5://", "socks5h://")):
            try:
                import python_socks  # noqa: F401
            except ImportError as exc:
                raise FreecodeError(
                    "missing_socks_dependency",
                    "WebSocket SOCKS 代理需要 python-socks[asyncio]",
                    retryable=False,
                ) from exc

        submitted_prompt_id: str | None = None
        operation_id: str | None = None
        pre_existing_ids: set[str] = set()
        emitted_text: dict[str, int] = {}
        emitted_reason: dict[str, int] = {}
        reported_fallback: str | None = None
        turn_started = False
        completed = False
        ws_buf: list[str] = []

        def _flush_new_content() -> list[StreamEvent]:
            events: list[StreamEvent] = []
            # Only consider messages strictly after submitted_prompt_id when known,
            # otherwise exclude IDs that existed before prompt submission.
            start_idx = 0
            if submitted_prompt_id:
                found = -1
                for idx, m in enumerate(reducer.messages):
                    if m.get("id") == submitted_prompt_id:
                        found = idx
                        break
                if found >= 0:
                    start_idx = found + 1
                else:
                    # Wait until our user message appears (or emit new assistant IDs not pre-existing)
                    start_idx = 0

            for m in reducer.messages[start_idx:]:
                mid = str(m.get("id") or "")
                if not mid or mid in pre_existing_ids:
                    continue
                mtype = m.get("type")
                if mtype == "assistant":
                    txt, rsn = reducer.extract_text_parts(m)
                    prev_r = emitted_reason.get(mid, 0)
                    if len(rsn) > prev_r:
                        events.append(StreamEvent(kind="reasoning", text=rsn[prev_r:], message_id=mid))
                        emitted_reason[mid] = len(rsn)
                    prev_t = emitted_text.get(mid, 0)
                    if len(txt) > prev_t:
                        events.append(StreamEvent(kind="text", text=txt[prev_t:], message_id=mid))
                        emitted_text[mid] = len(txt)
                    err = m.get("error")
                    if isinstance(err, dict) and (err.get("code") or err.get("message")):
                        raise classify_error(
                            err.get("code"),
                            err.get("message"),
                            status=err.get("status"),
                            resets_at_raw=err.get("resetsAt"),
                            raw=err,
                        )
            return events

        def _collect_usage_and_finish() -> tuple[dict[str, int], str]:
            usage_agg = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "reasoning_tokens": 0,
                "cached_tokens": 0,
                "input": 0,
                "output": 0,
                "reasoning": 0,
                "cache_read": 0,
                "cache_write": 0,
            }
            seen_usage = False
            start_idx = 0
            if submitted_prompt_id:
                for idx, m in enumerate(reducer.messages):
                    if m.get("id") == submitted_prompt_id:
                        start_idx = idx + 1
                        break
            for m in reducer.messages[start_idx:]:
                mid = str(m.get("id") or "")
                if mid in pre_existing_ids:
                    continue
                if m.get("type") == "assistant" and isinstance(m.get("usage"), dict):
                    u = _extract_usage(m["usage"])
                    seen_usage = True
                    for k in usage_agg:
                        usage_agg[k] += u.get(k, 0)
            return (usage_agg if seen_usage else {}), "stop"

        try:
            async with ws_connect(
                ws_url,
                additional_headers=ws_headers,
                origin=settings.freecode_origin,
                proxy=proxy,
                open_timeout=20,
                ping_interval=20,
                ping_timeout=20,
                max_size=4 * 1024 * 1024,
            ) as ws:
                # 1. Wait briefly for initial snapshot + ready so we don't miss early deltas
                ready_deadline = min(deadline, time.monotonic() + 12.0)
                while not reducer.ready and time.monotonic() < ready_deadline:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.5, ready_deadline - time.monotonic()))
                    except asyncio.TimeoutError:
                        break
                    for frame in _parse_ws_payload(raw, ws_buf):
                        reducer.apply(frame)

                pre_existing_ids = {str(m.get("id")) for m in reducer.messages if m.get("id")}
                total_usage_agg = {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "reasoning_tokens": 0,
                    "cached_tokens": 0,
                    "input": 0,
                    "output": 0,
                    "reasoning": 0,
                    "cache_read": 0,
                    "cache_write": 0,
                }
                seen_any_usage = False
                finish_reason = "stop"

                for chunk_idx, chunk_text in enumerate(chunks):
                    is_final = chunk_idx == len(chunks) - 1
                    submitted_prompt_id = None
                    turn_started = False
                    completed = False
                    if not is_final:
                        # Isolate ACK messages from the next chunk and final output
                        pre_existing_ids = {str(m.get("id")) for m in reducer.messages if m.get("id")}

                    # 2. Submit prompt chunk over REST
                    try:
                        ack = await self.send_prompt(
                            account,
                            project_id=project_id,
                            chat_id=chat_id,
                            text=chunk_text,
                            funded_model=funded_model,
                            view_id=view_id,
                            files=files if is_final else None,
                            plugins_mode=plugins_mode,
                        )
                    except FreecodeError as exc:
                        if exc.recreate_project:
                            account.warm_project_id = None
                            account.warm_chat_id = None
                            await pool.save()
                        raise

                    operation_id = str(ack.get("operationId") or "") or None
                    sp = ack.get("submittedPrompt")
                    if isinstance(sp, dict) and sp.get("id"):
                        submitted_prompt_id = str(sp["id"])
                    if reducer.status.get("busy"):
                        turn_started = True

                    # 3. Consume streaming frames until this turn finishes
                    chunk_deadline = deadline if is_final else min(deadline, time.monotonic() + 45.0)
                    while time.monotonic() < chunk_deadline:
                        remaining = max(0.5, chunk_deadline - time.monotonic())
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=min(remaining, 15.0))
                        except asyncio.TimeoutError:
                            if turn_started and not reducer.status.get("busy"):
                                completed = True
                                break
                            snap = await self.get_snapshot(account, project_id, chat_id)
                            if snap:
                                if snap.get("messages"):
                                    reducer.apply({"type": "messages", "messages": snap["messages"]})
                                reducer.apply({"type": "status", "status": snap})
                                for ev in _flush_new_content():
                                    if is_final:
                                        yield ev
                                if (emitted_text or emitted_reason or turn_started) and not snap.get("busy"):
                                    completed = True
                                    break
                            continue
                        except ConnectionClosed:
                            break

                        for frame in _parse_ws_payload(raw, ws_buf):
                            reducer.apply(frame)

                            st = reducer.status
                            fb = st.get("modelFallback")
                            if is_final and isinstance(fb, dict) and fb.get("requested") and not reported_fallback:
                                reported_fallback = str(fb["requested"])
                                yield StreamEvent(
                                    kind="fallback",
                                    fallback_from=reported_fallback,
                                )

                            if st.get("busy"):
                                turn_started = True

                            for ev in _flush_new_content():
                                if is_final:
                                    yield ev

                            has_new_output = any(
                                str(m.get("id") or "") not in pre_existing_ids and m.get("type") == "assistant"
                                for m in reducer.messages
                            )
                            idle_msgs = [
                                m for m in reducer.messages
                                if str(m.get("id") or "") not in pre_existing_ids
                                and m.get("type") == "idle"
                                and m.get("outcome")
                            ]
                            for im in idle_msgs:
                                err = im.get("error")
                                if isinstance(err, dict) and (err.get("code") or err.get("message")):
                                    raise classify_error(
                                        err.get("code"),
                                        err.get("message"),
                                        status=err.get("status"),
                                        resets_at_raw=err.get("resetsAt"),
                                        raw=err,
                                    )
                            idle_msg_done = bool(idle_msgs)
                            if idle_msg_done or ((turn_started or has_new_output) and not st.get("busy") and frame.get("type") == "status"):
                                tt = st.get("taskTurn")
                                if isinstance(tt, dict) and tt.get("outcome") in ("failed", "error"):
                                    raise classify_error("TURN_FAILED", f"上游回合失败: {tt}")
                                completed = True
                                break
                        if completed:
                            break

                    # Final poll if WS closed before completion
                    if not completed and time.monotonic() < chunk_deadline:
                        while time.monotonic() < chunk_deadline:
                            snap = await self.get_snapshot(account, project_id, chat_id)
                            if snap:
                                if snap.get("messages"):
                                    reducer.apply({"type": "messages", "messages": snap["messages"]})
                                reducer.apply({"type": "status", "status": snap})
                                for ev in _flush_new_content():
                                    if is_final:
                                        yield ev
                                if not snap.get("busy") and (emitted_text or emitted_reason or turn_started):
                                    completed = True
                                    break
                            await asyncio.sleep(1.5)

                    if not completed and (not is_final or not emitted_text):
                        raise FreecodeError(
                            "TURN_TIMEOUT",
                            "等待上游回复超时" if is_final else f"上下文分片 {chunk_idx + 1}/{len(chunks)} 等待确认超时",
                            status=504,
                            retryable=True,
                            cooldown_seconds=15.0,
                        )

                    part_usage, finish_reason = _collect_usage_and_finish()
                    if part_usage:
                        seen_any_usage = True
                        for k in total_usage_agg:
                            total_usage_agg[k] += part_usage.get(k, 0)

                    # Record ACK IDs before next chunk so they are never emitted
                    if not is_final:
                        pre_existing_ids.update(str(m.get("id")) for m in reducer.messages if m.get("id"))
                        emitted_text.clear()
                        emitted_reason.clear()

                if seen_any_usage:
                    yield StreamEvent(kind="usage", usage=total_usage_agg)
                yield StreamEvent(kind="done", finish_reason=finish_reason)
        except asyncio.CancelledError:
            if not completed and operation_id is not None:
                await self.cancel_turn(account, project_id, chat_id)
            raise
        except FreecodeError:
            raise
        except Exception as exc:
            raise FreecodeError(
                "network_unavailable",
                f"WebSocket 连接异常: {exc}",
                status=502,
                retryable=True,
                cooldown_seconds=20.0,
            ) from exc


freecode_client = FreecodeClient()
