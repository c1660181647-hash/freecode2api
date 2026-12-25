from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from ..accounts import Account, pool
from ..auth import require_api_key
from ..config import settings
from ..freecode_client import FreecodeError, freecode_client
from ..prompt_bridge import ToolCallStreamParser, build_prompt_payload
from ..store import store

logger = logging.getLogger("freecode2api.openai")
router = APIRouter(prefix="/v1", tags=["openai"])

_MODEL_ALIASES: dict[str, str] = {
    "deepseek-4.1-flash": "free",
    "deepseek-4.1-flash-12-14": "free",
    "deepseek": "free",
    "deepseek-flash": "free",
    "muse-ember-1.1": "muse-ember",
    "muse": "muse-ember",
}


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "free"
    messages: list[dict[str, Any]]
    stream: bool = False
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    functions: list[dict[str, Any]] | None = None
    function_call: Any = None
    temperature: float | None = None
    max_tokens: int | None = None
    stream_options: dict[str, Any] | None = None


def resolve_model_id(requested: str) -> str:
    req = (requested or "").strip()
    if not req or req.lower() == "auto":
        return freecode_client.get_default_model_id()
    low = req.lower()
    if low.startswith("freecode/"):
        low = low[len("freecode/") :]
        req = req[len("freecode/") :]
    custom_aliases = store.get_model_aliases()
    if low in custom_aliases:
        return custom_aliases[low]
    if low in _MODEL_ALIASES:
        return _MODEL_ALIASES[low]
    for m in freecode_client.get_cached_models():
        mid = str(m.get("id") or "")
        mlabel = str(m.get("label") or "")
        if low == mid.lower() or low == mlabel.lower():
            return mid
    if "*" in custom_aliases:
        return custom_aliases["*"]
    return req


def build_usage_dict(raw: dict[str, int]) -> dict[str, Any]:
    prompt_t = int(raw.get("prompt_tokens") or 0)
    comp_t = int(raw.get("completion_tokens") or 0)
    reason_t = int(raw.get("reasoning_tokens") or 0)
    cached_t = int(raw.get("cached_tokens") or 0)
    out: dict[str, Any] = {
        "prompt_tokens": prompt_t,
        "completion_tokens": comp_t,
        "total_tokens": prompt_t + comp_t,
    }
    if cached_t:
        out["prompt_tokens_details"] = {"cached_tokens": cached_t}
    if reason_t:
        out["completion_tokens_details"] = {"reasoning_tokens": reason_t}
    return out


def sse_line(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _prompt_preview(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if isinstance(m, dict) and str(m.get("role") or "") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c.strip()[:200]
            if isinstance(c, list):
                parts = [str(p.get("text") or "") for p in c if isinstance(p, dict) and p.get("type") in ("text", "input_text")]
                return " ".join(parts).strip()[:200]
    return ""


async def _bg_refresh_usage(account: Account) -> None:
    try:
        await freecode_client.sync_usage(account)
    except Exception:
        pass


def _is_usage_requested(stream_options: dict[str, Any] | None) -> bool:
    return isinstance(stream_options, dict) and bool(stream_options.get("include_usage"))


async def execute_completion_events(
    *,
    model: str,
    messages: list[dict[str, Any]],
    stream: bool,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    api_key_id: str | None = None,
    preferred_account_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Unified streaming execution engine shared by /v1/chat/completions, /v1/responses, and /admin/playground/chat."""
    upstream_model = resolve_model_id(model)
    tools_enabled = bool(tools) and tool_choice != "none"
    web_payload_cache: tuple[str, list[dict[str, str]], bool, dict[str, str]] | None = None

    preview = _prompt_preview(messages)
    started = time.monotonic()

    async with store.key_slot(api_key_id):
        tried: set[str] = set()
        max_attempts = 1 if preferred_account_id else (1 + settings.max_account_retries)
        last_err: Exception | None = None
        emitted_any = False
        usage_raw: dict[str, int] = {}
        fallback_from: str | None = None
        total_tool_calls = 0

        queue_deadline = time.monotonic() + float(settings.queue_wait_seconds)
        busy_codes = {
            "workspace_turn_busy",
            "model_account_concurrency_limited",
            "local_chat_busy",
            "turn_running_in_other_chat",
        }
        for _ in range(max_attempts):
            if preferred_account_id:
                acc = pool.get_account(preferred_account_id)
                if not acc:
                    last_err = FreecodeError("account_not_found", f"指定账号不存在: {preferred_account_id}", status=404)
                    break
                if acc.id in tried:
                    break
                account = acc
            else:
                key_mode = store.get_key_channel_mode(api_key_id)
                if key_mode == "desktop" and upstream_model.lower() == "muse-ember":
                    last_err = FreecodeError(
                        "model_not_supported_on_channel",
                        "当前 API Key 限定仅使用 Desktop 通道，不支持 muse-ember（请将 Key 改为「仅 Web」或「双通道」，或改用 free / gemini-neon）",
                        status=403,
                        retryable=False,
                    )
                    break
                if key_mode == "desktop":
                    req_auth_type: str | None = "desktop"
                elif key_mode == "web":
                    req_auth_type = "web"
                else:
                    req_auth_type = "web" if upstream_model.lower() == "muse-ember" else None
                candidates = pool.pick_candidates(exclude_ids=tried, auth_type=req_auth_type)
                while not candidates and settings.queue_wait_seconds > 0 and time.monotonic() < queue_deadline:
                    if not pool.has_busy_eligible_account(exclude_ids=tried, auth_type=req_auth_type):
                        break
                    await asyncio.sleep(0.25)
                    candidates = pool.pick_candidates(exclude_ids=tried, auth_type=req_auth_type)
                if not candidates:
                    if last_err is None:
                        if key_mode == "desktop":
                            hint = "（当前 Key 仅限 Desktop 账号）"
                        elif key_mode == "web":
                            hint = "（当前 Key 仅限 Web Cookie 账号）"
                        elif req_auth_type == "web":
                            hint = "（muse-ember 仅支持 Web Cookie 账号）"
                        else:
                            hint = ""
                        last_err = FreecodeError(
                            "no_available_account",
                            f"当前没有可用的 Freecode 账号{hint}（未导入、已禁用、额度耗尽或冷却中）",
                            status=503,
                        )
                    break
                account = candidates[0]

            tried.add(account.id)
            finish_reason = "stop"
            busy_retry_done = False

            try:
                async with contextlib.AsyncExitStack() as stack:
                    await stack.enter_async_context(pool.acquire_slot(account))
                    if account.auth_type == "desktop":
                        from ..desktop_client import desktop_client

                        async with contextlib.aclosing(
                            desktop_client.stream_turn_events(
                                account,
                                model=upstream_model,
                                messages=messages,
                                tools=tools,
                                tool_choice=tool_choice,
                            )
                        ) as d_iter:
                            async for ev in d_iter:
                                et = ev["type"]
                                if et == "usage":
                                    usage_raw = ev["usage"]
                                elif et == "done":
                                    finish_reason = ev.get("finish_reason") or "stop"
                                    break
                                elif et == "tool_call":
                                    emitted_any = True
                                    total_tool_calls += 1
                                    yield ev
                                else:
                                    emitted_any = True
                                    yield ev
                        busy_retry_done = True
                    else:
                        if web_payload_cache is None:
                            web_payload_cache = build_prompt_payload(
                                messages,
                                tools=tools,
                                tool_choice=tool_choice,
                            )
                        prompt_text, files, tools_enabled, alias_to_orig = web_payload_cache
                        if not prompt_text.strip() and not files:
                            yield {"type": "error", "code": "invalid_request", "message": "prompt text cannot be empty", "status": 400}
                            return
                        # Serialize turns per account by default so overlapping requests queue cleanly
                        # instead of triggering upstream 409 workspace_turn_busy on the warm project.
                        if settings.serialize_per_account or account.max_concurrency == 1 or not settings.reset_chat_per_request:
                            await stack.enter_async_context(pool.get_lock(account.id))
                        for busy_attempt in range(4):
                            parser = ToolCallStreamParser(enabled=tools_enabled, alias_to_orig=alias_to_orig)
                            tool_idx = 0
                            finish_reason = "stop"
                            try:
                                async with contextlib.aclosing(
                                    freecode_client.stream_turn(
                                        account,
                                        text=prompt_text,
                                        funded_model=upstream_model,
                                        files=files,
                                    )
                                ) as stream_iter:
                                    async for ev in stream_iter:
                                        if ev.kind == "fallback":
                                            fallback_from = ev.fallback_from
                                            continue
                                        if ev.kind == "usage":
                                            usage_raw = ev.usage
                                            continue
                                        if ev.kind == "reasoning" and ev.text:
                                            emitted_any = True
                                            yield {"type": "reasoning", "text": ev.text}
                                            continue
                                        if ev.kind == "text" and ev.text:
                                            out_text, tool_calls = parser.feed(ev.text)
                                            if out_text:
                                                emitted_any = True
                                                yield {"type": "text", "text": out_text}
                                            for tc in tool_calls:
                                                emitted_any = True
                                                total_tool_calls += 1
                                                yield {"type": "tool_call", "index": tool_idx, "tool_call": tc}
                                                tool_idx += 1
                                            continue
                                        if ev.kind == "done":
                                            finish_reason = ev.finish_reason or "stop"
                                            break
                                busy_retry_done = True
                                break
                            except FreecodeError as exc:
                                if exc.code in busy_codes and not emitted_any and busy_attempt < 3:
                                    await asyncio.sleep(2.5 * (busy_attempt + 1))
                                    continue
                                raise

                if not busy_retry_done:
                    continue

                if account.auth_type != "desktop":
                    tail_text, tail_calls = parser.finalize()
                    if tail_text:
                        yield {"type": "text", "text": tail_text}
                    for tc in tail_calls:
                        total_tool_calls += 1
                        yield {"type": "tool_call", "index": tool_idx, "tool_call": tc}
                        tool_idx += 1

                if total_tool_calls > 0:
                    finish_reason = "tool_calls"

                duration_ms = int((time.monotonic() - started) * 1000)
                await pool.mark_success(account)
                if account.auth_type != "desktop":
                    asyncio.create_task(_bg_refresh_usage(account))
                await store.record_usage(
                    model=model,
                    upstream_model=upstream_model,
                    status="success",
                    stream=stream,
                    duration_ms=duration_ms,
                    prompt_tokens=usage_raw.get("prompt_tokens", 0),
                    completion_tokens=usage_raw.get("completion_tokens", 0),
                    reasoning_tokens=usage_raw.get("reasoning_tokens", 0),
                    cached_tokens=usage_raw.get("cached_tokens", 0),
                    api_key_id=api_key_id,
                    account_id=account.id,
                    has_tools=tools_enabled,
                    tool_calls_count=total_tool_calls,
                    prompt_preview=preview,
                    fallback_from=fallback_from,
                )
                if usage_raw:
                    yield {"type": "usage", "usage": usage_raw}
                yield {
                    "type": "done",
                    "finish_reason": finish_reason,
                    "account_id": account.id,
                    "duration_ms": duration_ms,
                    "upstream_model": upstream_model,
                    "fallback_from": fallback_from,
                }
                return

            except FreecodeError as exc:
                last_err = exc
                await pool.mark_error(
                    account,
                    code=exc.code,
                    message=exc.message,
                    cooldown_seconds=exc.cooldown_seconds,
                    disable=exc.disable_account,
                )
                if emitted_any or not exc.retryable:
                    break

        status_code = last_err.status if isinstance(last_err, FreecodeError) and last_err.status else 502
        err_msg = last_err.message if isinstance(last_err, FreecodeError) else str(last_err or "Upstream error")
        err_code = last_err.code if isinstance(last_err, FreecodeError) else "upstream_error"
        await store.record_usage(
            model=model,
            upstream_model=upstream_model,
            status="error",
            stream=stream,
            duration_ms=int((time.monotonic() - started) * 1000),
            api_key_id=api_key_id,
            account_id=(next(iter(tried)) if len(tried) == 1 else None),
            has_tools=tools_enabled,
            prompt_preview=preview,
            error=err_msg,
        )
        yield {"type": "error", "code": err_code, "message": err_msg, "status": status_code}


def make_chat_sse_response(
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    stream_options: dict[str, Any] | None = None,
    api_key_id: str | None = None,
    preferred_account_id: str | None = None,
    include_meta: bool = False,
) -> StreamingResponse:
    completion_id = f"chatcmpl-{secrets.token_hex(12)}"
    created = int(time.time())
    want_usage = _is_usage_requested(stream_options) or include_meta

    async def event_stream() -> AsyncIterator[str]:
        sent_role = False
        usage_raw: dict[str, int] = {}
        async for ev in execute_completion_events(
            model=model,
            messages=messages,
            stream=True,
            tools=tools,
            tool_choice=tool_choice,
            api_key_id=api_key_id,
            preferred_account_id=preferred_account_id,
        ):
            etype = ev["type"]
            if etype == "error":
                yield sse_line({"error": {"message": ev["message"], "type": "upstream_error", "code": ev["code"]}})
                yield "data: [DONE]\n\n"
                return
            if etype == "usage":
                usage_raw = ev["usage"]
                continue
            if etype == "reasoning":
                if not sent_role:
                    sent_role = True
                    yield sse_line(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                        }
                    )
                yield sse_line(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {"reasoning_content": ev["text"]}, "finish_reason": None}],
                    }
                )
            elif etype == "text":
                if not sent_role:
                    sent_role = True
                    yield sse_line(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                        }
                    )
                yield sse_line(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": ev["text"]}, "finish_reason": None}],
                    }
                )
            elif etype == "tool_call":
                if not sent_role:
                    sent_role = True
                    yield sse_line(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                        }
                    )
                tc = ev["tool_call"]
                yield sse_line(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": ev["index"],
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": tc["function"],
                                        }
                                    ]
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            elif etype == "done":
                if not sent_role:
                    yield sse_line(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
                        }
                    )
                yield sse_line(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": ev["finish_reason"]}],
                    }
                )
                if want_usage and (usage_raw or include_meta):
                    tail: dict[str, Any] = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [],
                    }
                    if usage_raw:
                        tail["usage"] = build_usage_dict(usage_raw)
                    if include_meta:
                        tail["meta"] = {
                            "account_id": ev.get("account_id"),
                            "duration_ms": ev.get("duration_ms"),
                            "upstream_model": ev.get("upstream_model"),
                        }
                    yield sse_line(tail)
                yield "data: [DONE]\n\n"
                return

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def collect_chat_completion(
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    api_key_id: str | None = None,
    preferred_account_id: str | None = None,
    include_meta: bool = False,
) -> dict[str, Any]:
    completion_id = f"chatcmpl-{secrets.token_hex(12)}"
    created = int(time.time())
    text_parts: list[str] = []
    reason_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    usage_raw: dict[str, int] = {}
    finish_reason = "stop"
    done_meta: dict[str, Any] = {}

    async for ev in execute_completion_events(
        model=model,
        messages=messages,
        stream=False,
        tools=tools,
        tool_choice=tool_choice,
        api_key_id=api_key_id,
        preferred_account_id=preferred_account_id,
    ):
        etype = ev["type"]
        if etype == "error":
            raise HTTPException(status_code=ev.get("status") or 502, detail=ev["message"])
        if etype == "text":
            text_parts.append(ev["text"])
        elif etype == "reasoning":
            reason_parts.append(ev["text"])
        elif etype == "tool_call":
            tool_calls.append(ev["tool_call"])
        elif etype == "usage":
            usage_raw = ev["usage"]
        elif etype == "done":
            finish_reason = ev["finish_reason"]
            done_meta = {
                "account_id": ev.get("account_id"),
                "duration_ms": ev.get("duration_ms"),
                "upstream_model": ev.get("upstream_model"),
            }

    content_str = "".join(text_parts)
    reason_str = "".join(reason_parts)
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content_str if (content_str or not tool_calls) else None,
    }
    if reason_str:
        message["reasoning_content"] = reason_str
    if tool_calls:
        message["tool_calls"] = tool_calls

    resp: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
        "usage": build_usage_dict(usage_raw),
    }
    if include_meta:
        resp["meta"] = done_meta
    return resp


@router.get("/models")
async def list_models(_: str | None = Depends(require_api_key)) -> dict[str, Any]:
    models = freecode_client.get_cached_models()
    default_id = freecode_client.get_default_model_id()
    now = int(time.time())
    data: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for m in models:
        mid = str(m.get("id") or "")
        if not mid:
            continue
        seen_ids.add(mid.lower())
        data.append(
            {
                "id": mid,
                "object": "model",
                "created": now,
                "owned_by": "freecode",
                "label": m.get("label") or mid,
                "default": mid == default_id,
            }
        )
    for src, tgt in store.get_model_aliases().items():
        if src == "*" or src in seen_ids:
            continue
        seen_ids.add(src)
        data.append(
            {
                "id": src,
                "object": "model",
                "created": now,
                "owned_by": "freecode-alias",
                "label": f"{src} → {tgt}",
                "default": False,
                "mapped_to": tgt,
            }
        )
    return {"object": "list", "data": data}


@router.get("/models/{model_id:path}")
async def get_model(model_id: str, _: str | None = Depends(require_api_key)) -> dict[str, Any]:
    resolved = resolve_model_id(model_id)
    default_id = freecode_client.get_default_model_id()
    now = int(time.time())
    aliases = store.get_model_aliases()
    low = model_id.strip().lower()
    if low.startswith("freecode/"):
        low = low[len("freecode/") :]
    if low in aliases and low != "*":
        return {
            "id": low,
            "object": "model",
            "created": now,
            "owned_by": "freecode-alias",
            "label": f"{low} → {aliases[low]}",
            "default": False,
            "mapped_to": aliases[low],
        }
    for m in freecode_client.get_cached_models():
        mid = str(m.get("id") or "")
        if mid and mid.lower() in (model_id.lower(), resolved.lower()):
            return {
                "id": mid,
                "object": "model",
                "created": now,
                "owned_by": "freecode",
                "label": m.get("label") or mid,
                "default": mid == default_id,
            }
    raise HTTPException(status_code=404, detail=f"Model '{model_id}' not found")


@router.post("/chat/completions")
async def chat_completions(
    req: ChatCompletionRequest,
    api_key_id: str | None = Depends(require_api_key),
):
    if not req.messages:
        raise HTTPException(status_code=400, detail="messages cannot be empty")
    tools = req.tools
    tool_choice = req.tool_choice
    if not tools and req.functions:
        tools = [
            {"type": "function", "function": fn}
            for fn in req.functions
            if isinstance(fn, dict) and fn.get("name")
        ] or None
        if isinstance(req.function_call, dict) and req.function_call.get("name"):
            tool_choice = {"type": "function", "function": {"name": req.function_call["name"]}}
        elif req.function_call in ("none", "auto"):
            tool_choice = req.function_call
    tool_types = [str(t.get("type") or "?") for t in (tools or []) if isinstance(t, dict)]
    logger.info(
        "REQ /v1/chat/completions model=%s stream=%s msg_count=%d tool_count=%d legacy_functions=%d tool_types=%s extra_keys=%s",
        req.model,
        req.stream,
        len(req.messages),
        len(tools or []),
        len(req.functions or []),
        tool_types[:12],
        sorted((req.model_extra or {}).keys())[:12],
    )
    if req.stream:
        return make_chat_sse_response(
            model=req.model,
            messages=req.messages,
            tools=tools,
            tool_choice=tool_choice,
            stream_options=req.stream_options,
            api_key_id=api_key_id,
        )
    return await collect_chat_completion(
        model=req.model,
        messages=req.messages,
        tools=tools,
        tool_choice=tool_choice,
        api_key_id=api_key_id,
    )
