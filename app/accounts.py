from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from .config import settings

DEFAULT_SESSION_COOKIE_NAME = "__Secure-freecode.session_token"
_BARE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~%+/\-]+={0,2}$")
_CURL_COOKIE_PATTERNS = (
    re.compile(r'(?:-b|--cookie)\s+\^?"([^"\^]+)\^?"'),
    re.compile(r"(?:-b|--cookie)\s+'([^']+)'"),
    re.compile(r'-H\s+\'([Cc]ookie:\s*[^\']+)\''),
    re.compile(r'-H\s+"([Cc]ookie:\s*[^"]+)"'),
    re.compile(r'-H\s+\^"([Cc]ookie:\s*[^\^"]+)\^"'),
)


def parse_cookie_input(raw: str) -> dict[str, str]:
    """Accept raw Cookie header, DevTools cURL snippet, or Cookie-Editor JSON array."""
    text = (raw or "").strip()
    if not text:
        return {}

    # 1. JSON array or object (Cookie-Editor / EditThisCookie / dict)
    if text[0] in "[{":
        try:
            obj = json.loads(text)
            if isinstance(obj, list):
                jar: dict[str, str] = {}
                for item in obj:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or "").strip()
                    val = str(item.get("value") or "").strip()
                    domain = str(item.get("domain") or "").lower()
                    if domain and "freecode.sh" not in domain:
                        continue
                    if name:
                        jar[name] = val
                if jar:
                    return jar
            elif isinstance(obj, dict):
                return {str(k).strip(): str(v).strip() for k, v in obj.items() if str(k).strip()}
        except Exception:
            pass

    # 2. DevTools cURL snippet (bash or cmd, -b or -H 'cookie: ...')
    if "curl " in text.lower() or text.lower().startswith("curl"):
        for pat in _CURL_COOKIE_PATTERNS:
            m = pat.search(text)
            if m:
                text = m.group(1).strip()
                break

    # 3. Strip leading "Cookie:" prefix if pasted directly from Headers tab
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    # Remove wrapping quotes if entire string quoted
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1].strip()

    # 4. Bare token value pasted directly from DevTools Application -> Cookies (no "name=" prefix)
    if (
        ";" not in text
        and "\n" not in text
        and " " not in text
        and len(text) >= 20
        and "=" not in text.rstrip("=")
        and _BARE_TOKEN_RE.match(text)
    ):
        return {DEFAULT_SESSION_COOKIE_NAME: text}

    jar = {}
    for part in text.replace("\r", " ").replace("\n", ";").split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, val = chunk.split("=", 1)
        name = name.strip()
        val = val.strip()
        if not name or name.lower() in {"path", "domain", "expires", "max-age", "samesite", "secure", "httponly"}:
            continue
        jar[name] = val
    return jar


def format_cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k)


def merge_set_cookie_headers(cookies: dict[str, str], set_cookie_headers: list[str]) -> bool:
    """Merge HTTP Set-Cookie headers into cookies dict. Returns True if changed."""
    changed = False
    for raw in set_cookie_headers:
        if not raw or "=" not in raw:
            continue
        parts = [p.strip() for p in raw.split(";")]
        first = parts[0]
        if "=" not in first:
            continue
        name, val = first.split("=", 1)
        name = name.strip()
        val = val.strip()
        if not name:
            continue
        expired = False
        for attr in parts[1:]:
            al = attr.lower()
            if al.startswith("max-age="):
                try:
                    if int(al.split("=", 1)[1].strip()) <= 0:
                        expired = True
                except ValueError:
                    pass
        if expired or val == "":
            if name in cookies:
                del cookies[name]
                changed = True
        else:
            if cookies.get(name) != val:
                cookies[name] = val
                changed = True
    return changed


def parse_iso_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts / 1000.0 if ts > 1e12 else ts
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None
    return None


@dataclass
class Account:
    id: str
    cookies: dict[str, str]
    label: str | None = None
    email: str | None = None
    user_id: str | None = None
    tier: str | None = None
    proxy: str | None = None
    enabled: bool = True
    max_concurrency: int = 0  # 0 = unlimited
    use_scratch_project: bool = True
    warm_project_id: str | None = None
    warm_chat_id: str | None = None
    session_expires_at: float | None = None
    session_updated_at: float | None = None
    last_seen_at: float | None = None
    last_keepalive_at: float | None = None
    daily_used_ratio: float | None = None
    daily_resets_at: float | None = None
    totals_messages: int | None = None
    totals_tokens: int | None = None
    cloud_used_ms: int | None = None
    cloud_limit_ms: int | None = None
    cloud_resets_at: float | None = None
    storage_fill: float | None = None
    cooldown_until: float = 0.0
    last_error: str | None = None
    last_error_code: str | None = None
    requests_count: int = 0
    updated_at: float = field(default_factory=time.time)
    # Dual-channel auth fields: "web" (Cookie + WS) or "desktop" (OAuth Device Flow + DPoP + Anthropic Messages)
    auth_type: str = "web"
    access_token: str | None = None
    refresh_token: str | None = None
    token_expires_at: float | None = None
    dpop_private_key_pem: str | None = None
    installation_id: str | None = None
    machine_identity_b64: str | None = None

    def has_valid_auth(self) -> bool:
        if self.auth_type == "desktop":
            return bool(self.dpop_private_key_pem and (self.refresh_token or self.access_token))
        return bool(self.cookies)

    def cookie_header(self) -> str:
        return format_cookie_header(self.cookies)

    def masked_cookies_summary(self) -> list[str]:
        return sorted(self.cookies.keys())

    def to_public_dict(self, active_concurrency: int = 0) -> dict[str, Any]:
        now = time.time()
        expires_in = (
            max(0, int(self.session_expires_at - now))
            if self.session_expires_at is not None
            else None
        )
        warn_threshold = settings.session_warn_hours * 3600
        expiring_soon = expires_in is not None and expires_in < warn_threshold
        daily_resets_in = (
            max(0, int(self.daily_resets_at - now))
            if self.daily_resets_at is not None
            else None
        )
        token_expires_in = (
            max(0, int(self.token_expires_at - now))
            if self.token_expires_at is not None
            else None
        )
        return {
            "id": self.id,
            "auth_type": self.auth_type,
            "has_dpop": bool(self.dpop_private_key_pem),
            "token_expires_in": token_expires_in,
            "label": self.label,
            "email": self.email,
            "user_id": self.user_id,
            "tier": self.tier,
            "cookie_keys": self.masked_cookies_summary(),
            "proxy": self.proxy,
            "enabled": self.enabled,
            "max_concurrency": self.max_concurrency,
            "active_concurrency": active_concurrency,
            "use_scratch_project": self.use_scratch_project,
            "warm_project_id": self.warm_project_id,
            "warm_chat_id": self.warm_chat_id,
            "session_expires_at": self.session_expires_at,
            "session_expires_in": expires_in,
            "session_updated_at": self.session_updated_at,
            "last_seen_at": self.last_seen_at,
            "last_keepalive_at": self.last_keepalive_at,
            "expiring_soon": expiring_soon,
            "daily_used_ratio": self.daily_used_ratio,
            "daily_resets_at": self.daily_resets_at,
            "daily_resets_in": daily_resets_in,
            "totals_messages": self.totals_messages,
            "totals_tokens": self.totals_tokens,
            "cloud_used_ms": self.cloud_used_ms,
            "cloud_limit_ms": self.cloud_limit_ms,
            "cloud_resets_at": self.cloud_resets_at,
            "storage_fill": self.storage_fill,
            "cooldown_seconds": max(0, int(self.cooldown_until - now)),
            "last_error": self.last_error,
            "last_error_code": self.last_error_code,
            "requests_count": self.requests_count,
            "updated_at": self.updated_at,
        }


class AccountPool:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.accounts_path = os.path.join(data_dir, "accounts.json")
        self._accounts: dict[str, Account] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._active_slots: dict[str, int] = defaultdict(int)
        self._save_lock = asyncio.Lock()
        self._rr_index = 0
        os.makedirs(self.data_dir, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.accounts_path):
            return
        with open(self.accounts_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for item in raw:
            if not isinstance(item, dict):
                continue
            acc = Account(**item)
            self._accounts[acc.id] = acc
            self._locks[acc.id] = asyncio.Lock()

    def _atomic_write(self, path: str, data: Any) -> None:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        if os.name != "nt":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)

    async def save(self) -> None:
        async with self._save_lock:
            self._atomic_write(
                self.accounts_path,
                [asdict(acc) for acc in self._accounts.values()],
            )

    def get_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    def list_accounts(self) -> list[Account]:
        return sorted(self._accounts.values(), key=lambda a: a.updated_at, reverse=True)

    def get_account(self, account_id: str) -> Account | None:
        return self._accounts.get(account_id)

    def get_active_concurrency(self, account_id: str) -> int:
        return self._active_slots.get(account_id, 0)

    def find_by_user_id(self, user_id: str) -> Account | None:
        for acc in self._accounts.values():
            if acc.user_id and acc.user_id == user_id:
                return acc
        return None

    async def add_or_update(
        self,
        *,
        cookies: dict[str, str],
        label: str | None = None,
        proxy: str | None = None,
        max_concurrency: int = 0,
        enabled: bool = True,
        use_scratch_project: bool = True,
        user_id: str | None = None,
    ) -> Account:
        if not cookies:
            raise ValueError("未解析出有效的 Cookie")
        existing = self.find_by_user_id(user_id) if user_id else None
        if existing:
            existing.cookies = dict(cookies)
            if label is not None:
                existing.label = label.strip() or existing.label
            if proxy is not None:
                existing.proxy = proxy.strip() or None
            existing.max_concurrency = max(0, int(max_concurrency))
            existing.enabled = enabled
            existing.use_scratch_project = use_scratch_project
            existing.cooldown_until = 0.0
            existing.last_error = None
            existing.last_error_code = None
            existing.updated_at = time.time()
            await self.save()
            return existing

        acc_id = f"fc_{secrets.token_hex(5)}"
        effective_proxy = (proxy.strip() if proxy is not None else settings.default_proxy) or None
        acc = Account(
            id=acc_id,
            cookies=dict(cookies),
            label=(label.strip() if label else None),
            proxy=effective_proxy,
            enabled=enabled,
            max_concurrency=max(0, int(max_concurrency)),
            use_scratch_project=use_scratch_project,
            user_id=user_id,
        )
        self._accounts[acc.id] = acc
        self._locks[acc.id] = asyncio.Lock()
        await self.save()
        return acc

    async def add_or_update_desktop(
        self,
        *,
        access_token: str,
        refresh_token: str | None,
        token_expires_at: float | None,
        dpop_private_key_pem: str,
        installation_id: str,
        machine_identity_b64: str,
        label: str | None = None,
        email: str | None = None,
        user_id: str | None = None,
        proxy: str | None = None,
        max_concurrency: int = 0,
        enabled: bool = True,
    ) -> Account:
        now = time.time()
        existing = None
        if user_id:
            for a in self._accounts.values():
                if a.auth_type == "desktop" and a.user_id == user_id:
                    existing = a
                    break
        if existing:
            existing.access_token = access_token
            if refresh_token:
                existing.refresh_token = refresh_token
            existing.token_expires_at = token_expires_at
            existing.dpop_private_key_pem = dpop_private_key_pem
            existing.installation_id = installation_id
            existing.machine_identity_b64 = machine_identity_b64
            if label is not None:
                existing.label = label.strip() or existing.label
            if email:
                existing.email = email
            if proxy is not None:
                existing.proxy = proxy.strip() or None
            existing.max_concurrency = max(0, int(max_concurrency))
            existing.enabled = enabled
            existing.cooldown_until = 0.0
            existing.last_error = None
            existing.last_error_code = None
            existing.last_seen_at = now
            existing.updated_at = now
            await self.save()
            return existing

        acc_id = f"fcd_{secrets.token_hex(5)}"
        effective_proxy = (proxy.strip() if proxy is not None else settings.default_proxy) or None
        acc = Account(
            id=acc_id,
            cookies={},
            auth_type="desktop",
            access_token=access_token,
            refresh_token=refresh_token,
            token_expires_at=token_expires_at,
            dpop_private_key_pem=dpop_private_key_pem,
            installation_id=installation_id,
            machine_identity_b64=machine_identity_b64,
            label=(label.strip() if label else (email or acc_id)),
            email=email,
            user_id=user_id,
            proxy=effective_proxy,
            enabled=enabled,
            max_concurrency=max(0, int(max_concurrency)),
            last_seen_at=now,
            updated_at=now,
        )
        self._accounts[acc.id] = acc
        self._locks[acc.id] = asyncio.Lock()
        await self.save()
        return acc

    async def delete(self, account_id: str) -> bool:
        if account_id not in self._accounts:
            return False
        self._accounts.pop(account_id, None)
        self._locks.pop(account_id, None)
        self._active_slots.pop(account_id, None)
        await self.save()
        return True

    def pick_candidates(
        self,
        exclude_ids: set[str] | None = None,
        *,
        auth_type: str | None = None,
    ) -> list[Account]:
        now = time.time()
        excluded = exclude_ids or set()
        eligible: list[Account] = []
        for acc in self._accounts.values():
            if not acc.enabled or acc.id in excluded or not acc.has_valid_auth():
                continue
            if auth_type and acc.auth_type != auth_type:
                continue
            if acc.cooldown_until > now:
                continue
            if acc.auth_type == "web" and acc.session_expires_at is not None and acc.session_expires_at <= now:
                continue
            if acc.max_concurrency > 0 and self._active_slots.get(acc.id, 0) >= acc.max_concurrency:
                continue
            if acc.daily_resets_at is not None and acc.daily_resets_at <= now:
                acc.daily_used_ratio = 0.0
            elif acc.daily_used_ratio is not None and acc.daily_used_ratio >= 0.999:
                continue
            eligible.append(acc)

        if not eligible:
            return []

        n = len(eligible)
        start = self._rr_index % n
        self._rr_index = (self._rr_index + 1) % max(1, n)
        rotated = eligible[start:] + eligible[:start]
        rotated.sort(
            key=lambda a: (
                0 if a.auth_type == "desktop" else 1,
                self._active_slots.get(a.id, 0),
                a.daily_used_ratio if a.daily_used_ratio is not None else 0.0,
            )
        )
        return rotated

    def has_busy_eligible_account(
        self,
        exclude_ids: set[str] | None = None,
        *,
        auth_type: str | None = None,
    ) -> bool:
        """True if at least one healthy account exists and is only waiting on concurrency slots."""
        now = time.time()
        excluded = exclude_ids or set()
        for acc in self._accounts.values():
            if not acc.enabled or acc.id in excluded or not acc.has_valid_auth():
                continue
            if auth_type and acc.auth_type != auth_type:
                continue
            if acc.cooldown_until > now:
                continue
            if acc.auth_type == "web" and acc.session_expires_at is not None and acc.session_expires_at <= now:
                continue
            if acc.daily_resets_at is not None and acc.daily_resets_at <= now:
                acc.daily_used_ratio = 0.0
            elif acc.daily_used_ratio is not None and acc.daily_used_ratio >= 0.999:
                continue
            if acc.max_concurrency > 0 and self._active_slots.get(acc.id, 0) >= acc.max_concurrency:
                return True
        return False

    @asynccontextmanager
    async def acquire_slot(self, account: Account):
        self._active_slots[account.id] += 1
        try:
            yield
        finally:
            self._active_slots[account.id] = max(0, self._active_slots.get(account.id, 1) - 1)

    async def mark_error(
        self,
        account: Account,
        *,
        code: str,
        message: str,
        cooldown_seconds: float = 0.0,
        disable: bool = False,
    ) -> None:
        now = time.time()
        account.last_error_code = code
        account.last_error = message[:400]
        if cooldown_seconds > 0:
            account.cooldown_until = max(account.cooldown_until, now + cooldown_seconds)
        if disable:
            account.enabled = False
        account.updated_at = now
        await self.save()

    async def mark_success(self, account: Account) -> None:
        account.requests_count += 1
        account.last_error = None
        account.last_error_code = None
        account.updated_at = time.time()
        await self.save()


pool = AccountPool(settings.data_dir)
