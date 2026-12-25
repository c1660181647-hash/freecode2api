"""Native Anthropic Messages passthrough endpoint (POST /v1/messages) for Desktop accounts."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..accounts import pool
from ..auth import require_api_key
from ..config import settings
from ..desktop_client import _normalize_anthropic_usage, _parse_anthropic_error, _stable_conversation_meta, desktop_client
from ..freecode_client import FreecodeError
from ..store import store
from .openai import resolve_model_id

logger = logging.getLogger("freecode2api.anthropic")
router = APIRouter(prefix="/v1", tags=["anthropic"])

_PASSTHROUGH_HEADERS = (
    "x-freecode-request-id",
    "x-freecode-model-tier",
    "x-freecode-trace-id",
)


def _anthropic_error_response(status: int, err_type: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"type": "error", "error": {"type": err_type, "message": message}},
    )


@router.post("/messages")
async def anthropic_messages(
    request: Request,
    api_key_id: str | None = Depends(require_api_key),
):
    try:
        body = await request.json()
    except Exception:
        return _anthropic_error_response(400, "invalid_request_error", "Invalid JSON body")
    if not isinstance(body, dict) or not body.get("messages"):
        return _anthropic_error_response(400, "invalid_request_error", "messages cannot be empty")

    if store.get_key_channel_mode(api_key_id) == "web":
        return _anthropic_error_response(
            403,
            "permission_error",
            "当前 API Key 限定仅使用 Web 通道，不支持原生 /v1/messages（请将 Key 改为「仅 Desktop」或「双通道」）。",
        )

    requested_model = str(body.get("model") or "free")
    upstream_model = resolve_model_id(requested_model)
    body["model"] = upstream_model
    if not body.get("max_tokens"):
        body["max_tokens"] = 8192
    is_stream = bool(body.get("stream", False))
    tools_count = len(body.get("tools") or []) if isinstance(body.get("tools"), list) else 0
    logger.info("REQ /v1/messages model=%s->%s stream=%s tools=%d", requested_model, upstream_model, is_stream, tools_count)

    started = time.monotonic()
    queue_deadline = time.monotonic() + float(settings.queue_wait_seconds)
    url = f"{settings.freecode_api_base}/api/workspace/inference/v1/messages"

    async with store.key_slot(api_key_id):
        tried: set[str] = set()
        last_err: FreecodeError | None = None
        for _ in range(1 + settings.max_account_retries):
            candidates = pool.pick_candidates(exclude_ids=tried, auth_type="desktop")
            while not candidates and settings.queue_wait_seconds > 0 and time.monotonic() < queue_deadline:
                if not pool.has_busy_eligible_account(exclude_ids=tried, auth_type="desktop"):
                    break
                await asyncio.sleep(0.25)
                candidates = pool.pick_candidates(exclude_ids=tried, auth_type="desktop")
            if not candidates:
                if last_err is None:
                    return _anthropic_error_response(
                        503,
                        "api_error",
                        "当前没有可用的 Desktop (DPoP) 账号；请在管理面板点击「+ 设备登录」授权接入。",
                    )
                break

            account = candidates[0]
            tried.add(account.id)
            conv_id, conv_ms = _stable_conversation_meta(account.id, body.get("messages") or [])

            if not is_stream:
                try:
                    did_refresh = False
                    did_register = False
                    async with pool.acquire_slot(account):
                        while True:
                            token = await desktop_client.ensure_access_token(account)
                            hdrs = await desktop_client._messages_headers(
                                account,
                                token=token,
                                url=url,
                                conv_id=conv_id,
                                conv_created_at=conv_ms,
                            )
                            async with httpx.AsyncClient(
                                proxy=(account.proxy or None),
                                timeout=float(settings.generation_timeout_seconds),
                            ) as client:
                                resp = await client.post(url, json=body, headers=hdrs)
                            if resp.status_code >= 400:
                                err = _parse_anthropic_error(resp.status_code, resp.text)
                                if err.status == 401 and not did_refresh:
                                    did_refresh = True
                                    await desktop_client.ensure_access_token(account, force_refresh=True)
                                    continue
                                if err.code == "device_verification_required" and not did_register:
                                    did_register = True
                                    await desktop_client.register_device_session(account)
                                    continue
                                raise err
                            data = resp.json()
                            u = _normalize_anthropic_usage(data.get("usage") or {})
                            tc_cnt = sum(1 for b in (data.get("content") or []) if isinstance(b, dict) and b.get("type") == "tool_use")
                            await pool.mark_success(account)
                            await store.record_usage(
                                model=requested_model,
                                upstream_model=upstream_model,
                                status="success",
                                stream=False,
                                duration_ms=int((time.monotonic() - started) * 1000),
                                prompt_tokens=u["prompt_tokens"],
                                completion_tokens=u["completion_tokens"],
                                cached_tokens=u["cached_tokens"],
                                api_key_id=api_key_id,
                                account_id=account.id,
                                has_tools=tools_count > 0,
                                tool_calls_count=tc_cnt,
                            )
                            out_hdrs = {k: v for k, v in resp.headers.items() if k.lower() in _PASSTHROUGH_HEADERS}
                            return JSONResponse(status_code=200, content=data, headers=out_hdrs)
                except FreecodeError as exc:
                    last_err = exc
                    await pool.mark_error(
                        account,
                        code=exc.code,
                        message=exc.message,
                        cooldown_seconds=exc.cooldown_seconds,
                        disable=exc.disable_account,
                    )
                    if not exc.retryable:
                        return _anthropic_error_response(exc.status or 400, exc.code, exc.message)
                    continue

            # Streaming passthrough
            token = await desktop_client.ensure_access_token(account)
            hdrs = await desktop_client._messages_headers(
                account,
                token=token,
                url=url,
                conv_id=conv_id,
                conv_created_at=conv_ms,
            )

            async def sse_proxy() -> AsyncIterator[bytes]:
                usage_acc = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
                tc_cnt = 0
                try:
                    async with pool.acquire_slot(account):
                        async with httpx.AsyncClient(
                            proxy=(account.proxy or None),
                            timeout=float(settings.generation_timeout_seconds),
                        ) as client:
                            async with client.stream("POST", url, json=body, headers=hdrs) as resp:
                                if resp.status_code >= 400:
                                    raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                                    err = _parse_anthropic_error(resp.status_code, raw_err)
                                    await pool.mark_error(
                                        account,
                                        code=err.code,
                                        message=err.message,
                                        cooldown_seconds=err.cooldown_seconds,
                                        disable=err.disable_account,
                                    )
                                    yield f"event: error\ndata: {json.dumps({'type':'error','error':{'type':err.code,'message':err.message}}, ensure_ascii=False)}\n\n".encode("utf-8")
                                    return
                                async for chunk in resp.aiter_bytes():
                                    txt = chunk.decode("utf-8", errors="ignore")
                                    if '"type":"tool_use"' in txt or '"type": "tool_use"' in txt:
                                        tc_cnt += 1
                                    for ln in txt.splitlines():
                                        if ln.startswith("data:"):
                                            try:
                                                ev = json.loads(ln[5:].strip())
                                                if isinstance(ev, dict):
                                                    u = ((ev.get("message") or {}).get("usage")) if ev.get("type") == "message_start" else ev.get("usage")
                                                    if isinstance(u, dict):
                                                        nu = _normalize_anthropic_usage(u)
                                                        if nu["prompt_tokens"]:
                                                            usage_acc["prompt_tokens"] = nu["prompt_tokens"]
                                                            usage_acc["cached_tokens"] = nu["cached_tokens"]
                                                        if nu["completion_tokens"]:
                                                            usage_acc["completion_tokens"] = nu["completion_tokens"]
                                            except Exception:
                                                pass
                                    yield chunk
                    await pool.mark_success(account)
                    await store.record_usage(
                        model=requested_model,
                        upstream_model=upstream_model,
                        status="success",
                        stream=True,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        prompt_tokens=usage_acc["prompt_tokens"],
                        completion_tokens=usage_acc["completion_tokens"],
                        cached_tokens=usage_acc["cached_tokens"],
                        api_key_id=api_key_id,
                        account_id=account.id,
                        has_tools=tools_count > 0,
                        tool_calls_count=tc_cnt,
                    )
                except Exception as exc:
                    err_msg = str(exc)
                    await store.record_usage(
                        model=requested_model,
                        upstream_model=upstream_model,
                        status="error",
                        stream=True,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        api_key_id=api_key_id,
                        account_id=account.id,
                        has_tools=tools_count > 0,
                        error=err_msg,
                    )
                    yield f"event: error\ndata: {json.dumps({'type':'error','error':{'type':'api_error','message':err_msg}}, ensure_ascii=False)}\n\n".encode("utf-8")

            return StreamingResponse(
                sse_proxy(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        status_code = last_err.status if last_err and last_err.status else 502
        return _anthropic_error_response(status_code, last_err.code if last_err else "api_error", last_err.message if last_err else "Upstream error")
