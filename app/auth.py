from __future__ import annotations

import hashlib
import hmac
import time
from typing import Optional

from fastapi import Cookie, Header, HTTPException

from .config import settings
from .store import store

SESSION_COOKIE_NAME = "freecode2api_session"


def create_session_token(username: str) -> str:
    exp = int(time.time()) + 7 * 86400
    payload = f"{username}:{exp}"
    sig = hmac.new(
        settings.session_secret.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str | None) -> str | None:
    if not token:
        return None
    parts = token.split(":")
    if len(parts) != 3:
        return None
    username, exp_str, sig = parts
    try:
        if int(exp_str) < int(time.time()):
            return None
    except ValueError:
        return None
    expected = hmac.new(
        settings.session_secret.encode("utf-8"),
        f"{username}:{exp_str}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return username


def _extract_token(authorization: str | None, x_api_key: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    if x_api_key:
        return x_api_key.strip()
    return ""


async def require_api_key(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
) -> Optional[str]:
    token = _extract_token(authorization, x_api_key)
    if token:
        rec = store.find_valid_key(token)
        if rec:
            return rec.id
        if settings.api_key and hmac.compare_digest(token, settings.api_key):
            return None
    elif not settings.api_key and not store.list_keys():
        return None
    raise HTTPException(status_code=401, detail="Invalid API key")


async def require_admin_auth(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    freecode2api_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> str:
    admin_user = store.get_admin_username()
    sess_user = verify_session_token(freecode2api_session)
    if sess_user and sess_user == admin_user:
        return sess_user
    token = _extract_token(authorization, x_api_key)
    if token:
        bearer_user = verify_session_token(token)
        if bearer_user and bearer_user == admin_user:
            return bearer_user
        if settings.admin_key and hmac.compare_digest(token, settings.admin_key):
            return admin_user
    raise HTTPException(status_code=401, detail="Unauthorized")
