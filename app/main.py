from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from .accounts import pool
from .config import settings
from .desktop_client import desktop_client
from .freecode_client import FreecodeError, freecode_client
from .routers import admin, anthropic, openai, responses

logger = logging.getLogger("freecode2api")
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s:%(name)s: %(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


async def _run_keepalive_pass() -> None:
    for acc in pool.list_accounts():
        if not acc.enabled or not acc.has_valid_auth():
            continue
        try:
            if acc.auth_type == "desktop":
                await desktop_client.sync_account(acc)
            else:
                async with freecode_client._make_client(acc, timeout=25.0) as client:
                    await freecode_client.get_session(acc, client=client)
                    await asyncio.gather(
                        freecode_client.sync_usage(acc, client=client),
                        freecode_client.sync_cloud_and_storage(acc, client=client),
                        return_exceptions=True,
                    )
                await freecode_client.maybe_auto_clean_storage(acc)
        except FreecodeError as exc:
            await pool.mark_error(
                acc,
                code=exc.code,
                message=exc.message,
                cooldown_seconds=exc.cooldown_seconds,
                disable=exc.disable_account,
            )
        except Exception:
            pass
        await asyncio.sleep(1.0)


async def _keepalive_loop() -> None:
    # Delay initial check so startup returns instantly
    await asyncio.sleep(30)
    while True:
        await _run_keepalive_pass()
        await asyncio.sleep(settings.keepalive_interval_seconds)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.admin_password in ("admin123", "change-me-strong-password"):
        logger.warning("SECURITY: ADMIN_PASSWORD is using a weak default value. Change it before exposing publicly!")
    if settings.api_key == "sk-freecode-local":
        logger.warning("SECURITY: API_KEY is using the local default 'sk-freecode-local'. Change it before exposing publicly!")
    keeper = asyncio.create_task(_keepalive_loop())
    try:
        yield
    finally:
        keeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await keeper


app = FastAPI(
    title="freecode2api",
    version="0.1.0",
    description="OpenAI-compatible multi-account Cookie/WebSocket gateway for freecode.sh",
    lifespan=lifespan,
)

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.include_router(admin.router)
app.include_router(openai.router)
app.include_router(responses.router)
app.include_router(anthropic.router)


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/health")
async def health() -> dict[str, object]:
    now = time.time()
    accounts = pool.list_accounts()
    enabled = [a for a in accounts if a.enabled]
    ready = [
        a
        for a in enabled
        if a.has_valid_auth()
        and a.cooldown_until <= now
        and (a.auth_type == "desktop" or a.session_expires_at is None or a.session_expires_at > now)
    ]
    return {
        "status": "ok",
        "accounts_total": len(accounts),
        "accounts_enabled": len(enabled),
        "accounts_ready": len(ready),
        "models": [m.get("id") for m in freecode_client.get_cached_models()],
    }
