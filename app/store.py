from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

from fastapi import HTTPException

from .config import settings


VALID_CHANNEL_MODES = ("both", "desktop", "web")


def normalize_channel_mode(value: str | None) -> str:
    mode = (value or "both").strip().lower()
    if mode not in VALID_CHANNEL_MODES:
        raise ValueError(f"channel_mode 必须是 {' / '.join(VALID_CHANNEL_MODES)}")
    return mode


@dataclass
class ApiKeyRecord:
    id: str
    name: str
    key: str
    enabled: bool = True
    max_concurrency: int = 0
    channel_mode: str = "both"  # "both" | "desktop" | "web"
    requests_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    created_at: float = field(default_factory=time.time)
    last_used_at: float | None = None

    def to_dict(self, active_concurrency: int = 0) -> dict[str, Any]:
        d = asdict(self)
        d["active_concurrency"] = active_concurrency
        return d


@dataclass
class UsageEvent:
    ts: float
    model: str
    upstream_model: str
    status: str  # success | error
    stream: bool
    duration_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    api_key_id: str | None = None
    account_id: str | None = None
    has_tools: bool = False
    tool_calls_count: int = 0
    prompt_preview: str | None = None
    error: str | None = None
    fallback_from: str | None = None


class PlatformStore:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.keys_path = os.path.join(data_dir, "api_keys.json")
        self.logs_path = os.path.join(data_dir, "usage_logs.json")
        self.admin_auth_path = os.path.join(data_dir, "admin_auth.json")
        self.aliases_path = os.path.join(data_dir, "model_aliases.json")
        self._keys: dict[str, ApiKeyRecord] = {}
        self._logs: list[UsageEvent] = []
        self._admin_auth: dict[str, str] | None = None
        self._model_aliases: dict[str, str] = {}
        self._active_key_slots: dict[str, int] = defaultdict(int)
        self._lock = asyncio.Lock()
        os.makedirs(self.data_dir, exist_ok=True)
        self._load()

    def _load(self) -> None:
        if os.path.exists(self.keys_path):
            with open(self.keys_path, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    rec = ApiKeyRecord(**item)
                    self._keys[rec.id] = rec
        if os.path.exists(self.logs_path):
            with open(self.logs_path, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    self._logs.append(UsageEvent(**item))
        if os.path.exists(self.admin_auth_path):
            with open(self.admin_auth_path, "r", encoding="utf-8") as f:
                self._admin_auth = json.load(f)
        if os.path.exists(self.aliases_path):
            with open(self.aliases_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
                if isinstance(raw, dict):
                    self._model_aliases = {
                        str(k).strip().lower(): str(v).strip()
                        for k, v in raw.items()
                        if str(k).strip() and str(v).strip()
                    }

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

    def get_admin_username(self) -> str:
        if self._admin_auth and self._admin_auth.get("username"):
            return self._admin_auth["username"]
        return settings.admin_username

    def verify_admin_credentials(self, username: str, password: str) -> bool:
        if self._admin_auth:
            if username != self._admin_auth.get("username"):
                return False
            salt = self._admin_auth.get("salt", "")
            expected = self._admin_auth.get("password_hash", "")
            digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
            return secrets.compare_digest(digest, expected)
        return (
            secrets.compare_digest(username, settings.admin_username)
            and secrets.compare_digest(password, settings.admin_password)
        )

    async def update_admin_credentials(self, new_username: str, new_password: str) -> str:
        uname = new_username.strip()
        if not uname:
            raise ValueError("用户名不能为空")
        if len(new_password) < 4:
            raise ValueError("密码长度至少 4 位")
        salt = secrets.token_hex(16)
        pw_hash = hashlib.sha256(f"{salt}:{new_password}".encode("utf-8")).hexdigest()
        self._admin_auth = {"username": uname, "salt": salt, "password_hash": pw_hash}
        async with self._lock:
            self._atomic_write(self.admin_auth_path, self._admin_auth)
        return uname

    async def _save_keys(self) -> None:
        async with self._lock:
            self._atomic_write(self.keys_path, [asdict(k) for k in self._keys.values()])

    async def _save_logs(self) -> None:
        async with self._lock:
            self._atomic_write(self.logs_path, [asdict(e) for e in self._logs[-3000:]])

    def list_keys(self) -> list[ApiKeyRecord]:
        return sorted(self._keys.values(), key=lambda x: x.created_at, reverse=True)

    def get_key_active_concurrency(self, key_id: str) -> int:
        return self._active_key_slots.get(key_id, 0)

    @asynccontextmanager
    async def key_slot(self, key_id: str | None):
        if not key_id or key_id not in self._keys:
            yield
            return
        rec = self._keys[key_id]
        cur = self._active_key_slots.get(key_id, 0)
        if rec.max_concurrency > 0 and cur >= rec.max_concurrency:
            raise HTTPException(
                status_code=429,
                detail=f"API Key '{rec.name}' reached concurrency limit ({rec.max_concurrency})",
            )
        self._active_key_slots[key_id] = cur + 1
        try:
            yield
        finally:
            self._active_key_slots[key_id] = max(0, self._active_key_slots.get(key_id, 1) - 1)

    def find_valid_key(self, raw_key: str) -> ApiKeyRecord | None:
        for rec in self._keys.values():
            if rec.enabled and secrets.compare_digest(rec.key, raw_key):
                return rec
        return None

    def get_key_channel_mode(self, key_id: str | None) -> str:
        if not key_id or key_id not in self._keys:
            return "both"
        mode = (self._keys[key_id].channel_mode or "both").lower()
        return mode if mode in VALID_CHANNEL_MODES else "both"

    async def create_key(self, name: str, max_concurrency: int = 0, channel_mode: str = "both") -> ApiKeyRecord:
        mode = normalize_channel_mode(channel_mode)
        rec = ApiKeyRecord(
            id=f"key_{secrets.token_hex(6)}",
            name=name.strip() or "Default Key",
            key=f"sk-freecode-{secrets.token_urlsafe(24)}",
            max_concurrency=max(0, int(max_concurrency)),
            channel_mode=mode,
        )
        self._keys[rec.id] = rec
        await self._save_keys()
        return rec

    async def update_key(
        self,
        key_id: str,
        enabled: bool | None = None,
        max_concurrency: int | None = None,
        name: str | None = None,
        channel_mode: str | None = None,
    ) -> ApiKeyRecord | None:
        rec = self._keys.get(key_id)
        if not rec:
            return None
        if enabled is not None:
            rec.enabled = enabled
        if max_concurrency is not None:
            rec.max_concurrency = max(0, int(max_concurrency))
        if name is not None and name.strip():
            rec.name = name.strip()
        if channel_mode is not None:
            rec.channel_mode = normalize_channel_mode(channel_mode)
        await self._save_keys()
        return rec

    async def delete_key(self, key_id: str) -> bool:
        if key_id not in self._keys:
            return False
        self._keys.pop(key_id, None)
        await self._save_keys()
        return True

    async def clear_logs(self) -> int:
        cleared = len(self._logs)
        self._logs.clear()
        await self._save_logs()
        return cleared

    def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        key_names = {k.id: k.name for k in self._keys.values()}
        rows: list[dict[str, Any]] = []
        for e in reversed(self._logs[-max(1, min(limit, 500)) :]):
            rows.append(
                {
                    **asdict(e),
                    "api_key_name": key_names.get(e.api_key_id or "", e.api_key_id or "-"),
                }
            )
        return rows

    def total_stats(self) -> dict[str, int]:
        total = len(self._logs)
        ok = sum(1 for e in self._logs if e.status == "success")
        prompt_t = sum(e.prompt_tokens for e in self._logs)
        comp_t = sum(e.completion_tokens for e in self._logs)
        reason_t = sum(e.reasoning_tokens for e in self._logs)
        return {
            "requests_total": total,
            "requests_success": ok,
            "prompt_tokens": prompt_t,
            "completion_tokens": comp_t,
            "reasoning_tokens": reason_t,
        }

    async def record_usage(
        self,
        *,
        model: str,
        upstream_model: str,
        status: str,
        stream: bool,
        duration_ms: int,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        reasoning_tokens: int = 0,
        cached_tokens: int = 0,
        api_key_id: str | None = None,
        account_id: str | None = None,
        has_tools: bool = False,
        tool_calls_count: int = 0,
        prompt_preview: str | None = None,
        error: str | None = None,
        fallback_from: str | None = None,
    ) -> None:
        now = time.time()
        self._logs.append(
            UsageEvent(
                ts=now,
                model=model,
                upstream_model=upstream_model,
                status=status,
                stream=stream,
                duration_ms=duration_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                reasoning_tokens=reasoning_tokens,
                cached_tokens=cached_tokens,
                api_key_id=api_key_id,
                account_id=account_id,
                has_tools=has_tools,
                tool_calls_count=tool_calls_count,
                prompt_preview=(prompt_preview[:300] if prompt_preview else None),
                error=(error[:500] if error else None),
                fallback_from=fallback_from,
            )
        )
        if len(self._logs) > 3500:
            self._logs = self._logs[-3000:]
        if api_key_id and api_key_id in self._keys:
            rec = self._keys[api_key_id]
            rec.requests_count += 1
            rec.prompt_tokens += prompt_tokens
            rec.completion_tokens += completion_tokens
            rec.reasoning_tokens += reasoning_tokens
            rec.last_used_at = now
            await self._save_keys()
        await self._save_logs()


    def get_model_aliases(self) -> dict[str, str]:
        return dict(self._model_aliases)

    async def set_model_aliases(self, aliases: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for k, v in aliases.items():
            src = str(k).strip().lower()
            if src.startswith("freecode/"):
                src = src[len("freecode/") :].strip()
            tgt = str(v).strip()
            if tgt.lower().startswith("freecode/"):
                tgt = tgt[len("freecode/") :].strip()
            if not src or not tgt:
                continue
            if len(src) > 128 or len(tgt) > 128:
                raise ValueError("模型名长度不能超过 128 字符")
            cleaned[src] = tgt
        if len(cleaned) > 200:
            raise ValueError("最多支持 200 条模型映射")
        async with self._lock:
            self._model_aliases = cleaned
            self._atomic_write(self.aliases_path, self._model_aliases)
        return dict(self._model_aliases)


store = PlatformStore(settings.data_dir)
