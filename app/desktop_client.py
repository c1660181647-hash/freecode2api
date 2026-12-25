"""Original Python client for Freecode Desktop's native Anthropic Messages upstream.

Translates OpenAI Chat/Responses payloads <-> Anthropic Messages format so desktop accounts
enjoy native tool calling, zero 16k prompt cap, low system overhead, and prefix caching.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from typing import Any, AsyncIterator

import httpx

from .accounts import Account, pool
from .config import settings
from .desktop_auth import (
    build_dpop_proof,
    desktop_client_headers,
    generate_synthetic_identity,
    refresh_desktop_token,
)
from .freecode_client import FreecodeError, classify_error, freecode_client


def _stable_conversation_meta(account_id: str, messages: list[dict[str, Any]]) -> tuple[str, int]:
    """Generate a deterministic UUID conversation id so repeated turns can hit prefix cache."""
    seed_parts: list[str] = [account_id]
    for m in messages[:2]:
        if isinstance(m, dict):
            c = m.get("content")
            if isinstance(c, str):
                seed_parts.append(c[:400])
            elif isinstance(c, list):
                seed_parts.append(json.dumps(c[:2], ensure_ascii=False)[:400])
    digest = hashlib.sha256("|".join(seed_parts).encode("utf-8")).hexdigest()
    cid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"freecode2api:{digest[:32]}"))
    created_ms = int(time.time() * 1000)
    return cid, created_ms


def _convert_content_to_anthropic(content: Any) -> list[dict[str, Any]]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: list[dict[str, Any]] = []
    if isinstance(content, list):
        for part in content:
            if isinstance(part, str):
                if part:
                    blocks.append({"type": "text", "text": part})
                continue
            if not isinstance(part, dict):
                continue
            ptype = part.get("type")
            if ptype in ("text", "input_text", "output_text"):
                txt = str(part.get("text") or "")
                if txt:
                    blocks.append({"type": "text", "text": txt})
            elif ptype == "image_url":
                img = part.get("image_url") or {}
                url = img.get("url") if isinstance(img, dict) else str(img)
                if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
                    meta, b64 = url.split(";base64,", 1)
                    media_type = meta[len("data:") :]
                    blocks.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": media_type, "data": b64},
                        }
                    )
                elif isinstance(url, str) and url:
                    blocks.append({"type": "text", "text": f"[Image: {url}]"})
    return blocks


def _append_anthropic_msg(out: list[dict[str, Any]], role: str, blocks: list[dict[str, Any]]) -> None:
    if not blocks:
        return
    if out and out[-1]["role"] == role:
        out[-1]["content"].extend(blocks)
    else:
        out.append({"role": role, "content": list(blocks)})


def openai_to_anthropic_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    stream: bool = True,
) -> dict[str, Any]:
    """Translate OpenAI Chat Completions fields into an Anthropic Messages request body."""
    system_texts: list[str] = []
    anth_msgs: list[dict[str, Any]] = []

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").lower()
        if role in ("system", "developer"):
            blocks = _convert_content_to_anthropic(msg.get("content"))
            for b in blocks:
                if b.get("type") == "text" and b.get("text"):
                    system_texts.append(b["text"])
            continue

        if role == "tool":
            call_id = str(msg.get("tool_call_id") or f"call_{secrets.token_hex(6)}")
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                tr_content: Any = raw_content
            else:
                tr_content = json.dumps(raw_content if raw_content is not None else "", ensure_ascii=False)
            _append_anthropic_msg(
                anth_msgs,
                "user",
                [{"type": "tool_result", "tool_use_id": call_id, "content": tr_content}],
            )
            continue

        if role == "assistant":
            blocks = _convert_content_to_anthropic(msg.get("content"))
            for tc in (msg.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                tname = str(fn.get("name") or "").strip()
                if not tname:
                    continue
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    arg_obj = raw_args
                elif isinstance(raw_args, str):
                    try:
                        parsed = json.loads(raw_args)
                        arg_obj = parsed if isinstance(parsed, dict) else {"value": parsed}
                    except json.JSONDecodeError:
                        arg_obj = {"raw": raw_args}
                else:
                    arg_obj = {}
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tc.get("id") or f"call_{secrets.token_hex(6)}"),
                        "name": tname,
                        "input": arg_obj,
                    }
                )
            _append_anthropic_msg(anth_msgs, "assistant", blocks)
            continue

        _append_anthropic_msg(anth_msgs, "user", _convert_content_to_anthropic(msg.get("content")))

    if not anth_msgs:
        anth_msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]

    clean_model = model.strip()
    if clean_model.lower().startswith("freecode/"):
        clean_model = clean_model[len("freecode/") :]

    payload: dict[str, Any] = {
        "model": clean_model or "free",
        "max_tokens": int(max_tokens or 8192),
        "messages": anth_msgs,
        "stream": stream,
    }
    if system_texts:
        payload["system"] = "\n\n".join(system_texts)
    if temperature is not None:
        payload["temperature"] = float(temperature)

    if tools and tool_choice != "none":
        anth_tools: list[dict[str, Any]] = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            if t.get("type") == "function" and isinstance(t.get("function"), dict):
                fn = t["function"]
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                schema = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {"type": "object", "properties": {}}
                item: dict[str, Any] = {"name": name, "input_schema": schema}
                if fn.get("description"):
                    item["description"] = str(fn["description"])
                anth_tools.append(item)
            elif t.get("name"):
                name = str(t["name"]).strip()
                schema = t.get("parameters") if isinstance(t.get("parameters"), dict) else {"type": "object", "properties": {}}
                item = {"name": name, "input_schema": schema}
                if t.get("description"):
                    item["description"] = str(t["description"])
                anth_tools.append(item)
        if anth_tools:
            payload["tools"] = anth_tools
            if tool_choice == "required":
                payload["tool_choice"] = {"type": "any"}
            elif isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
                tname = str((tool_choice.get("function") or {}).get("name") or "").strip()
                if tname:
                    payload["tool_choice"] = {"type": "tool", "name": tname}
            elif tool_choice == "auto":
                payload["tool_choice"] = {"type": "auto"}

    return payload


def _parse_anthropic_error(status: int, body_text: str) -> FreecodeError:
    code = f"http_{status}"
    msg = body_text.strip()[:400] or f"HTTP {status}"
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or err.get("type") or code)
                msg = str(err.get("message") or msg)
            else:
                code = str(parsed.get("code") or parsed.get("error") or code)
                msg = str(parsed.get("message") or msg)
    except json.JSONDecodeError:
        pass
    if code == "client_update_required":
        return FreecodeError(
            code,
            f"桌面端客户端版本号过旧，请调高 DESKTOP_CLIENT_VERSION: {msg}",
            status=status,
            retryable=False,
        )
    if code == "device_verification_required":
        return FreecodeError(code, f"设备未登记或指纹验证失败: {msg}", status=status, retryable=False)
    if status in (400, 404, 413, 422):
        return FreecodeError(code, msg, status=status, retryable=False)
    return classify_error(code, msg, status=status)


def _normalize_anthropic_usage(u: dict[str, Any]) -> dict[str, int]:
    inp = int(u.get("input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    cache_read = int(u.get("cache_read_input_tokens") or 0)
    cache_create = int(u.get("cache_creation_input_tokens") or 0)
    return {
        "input": inp,
        "output": out,
        "reasoning": 0,
        "cache_read": cache_read,
        "cache_write": cache_create,
        "prompt_tokens": inp + cache_read + cache_create,
        "completion_tokens": out,
        "reasoning_tokens": 0,
        "cached_tokens": cache_read,
    }


class DesktopClient:
    def _ensure_identity(self, account: Account) -> tuple[str, str]:
        if account.installation_id and account.machine_identity_b64:
            return account.installation_id, account.machine_identity_b64
        inst_id, mid_b64 = generate_synthetic_identity()
        account.installation_id = inst_id
        account.machine_identity_b64 = mid_b64
        return inst_id, mid_b64

    async def ensure_access_token(self, account: Account, *, force_refresh: bool = False) -> str:
        if not account.dpop_private_key_pem:
            raise FreecodeError("invalid_session", "缺少 Desktop DPoP 私钥，请重新设备登录", status=401, disable_account=True)
        now = time.time()
        needs_refresh = force_refresh or not account.access_token or (
            account.token_expires_at is not None and account.token_expires_at <= now + 120
        )
        if not needs_refresh and account.access_token:
            return account.access_token
        if not account.refresh_token:
            raise FreecodeError("invalid_session", "Desktop access_token 已过期且无 refresh_token", status=401, disable_account=True)
        async with pool.get_lock(f"refresh:{account.id}"):
            now = time.time()
            if not force_refresh and account.access_token and (
                account.token_expires_at is None or account.token_expires_at > now + 120
            ):
                return account.access_token
            try:
                tok = await refresh_desktop_token(
                    private_key_pem=account.dpop_private_key_pem,
                    refresh_token=account.refresh_token,
                    proxy=account.proxy,
                )
            except Exception as exc:
                raise FreecodeError("invalid_session", str(exc), status=401, retryable=True, cooldown_seconds=3600, disable_account=True) from exc
            account.access_token = str(tok["access_token"])
            if tok.get("refresh_token"):
                account.refresh_token = str(tok["refresh_token"])
            expires_in = int(tok.get("expires_in") or 3600)
            account.token_expires_at = time.time() + expires_in
            account.session_updated_at = time.time()
            account.updated_at = time.time()
            await pool.save()
            return account.access_token

    async def register_device_session(self, account: Account) -> dict[str, Any]:
        token = await self.ensure_access_token(account)
        inst_id, mid_b64 = self._ensure_identity(account)
        url = f"{settings.freecode_api_base}/api/auth/get-session"
        proof = build_dpop_proof(account.dpop_private_key_pem or "", "GET", url, access_token=token)
        headers = desktop_client_headers(
            installation_id=inst_id,
            machine_identity_b64=mid_b64,
            dpop_proof=proof,
            access_token=token,
        )
        async with httpx.AsyncClient(proxy=(account.proxy or None), timeout=20.0) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code == 401:
            token = await self.ensure_access_token(account, force_refresh=True)
            proof = build_dpop_proof(account.dpop_private_key_pem or "", "GET", url, access_token=token)
            headers["authorization"] = f"DPoP {token}"
            headers["dpop"] = proof
            async with httpx.AsyncClient(proxy=(account.proxy or None), timeout=20.0) as client:
                resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise _parse_anthropic_error(resp.status_code, resp.text)
        data = resp.json() if resp.text else {}
        if not isinstance(data, dict) or not data.get("user"):
            raise FreecodeError("invalid_session", "Desktop get-session 返回空会话", status=401, disable_account=True)
        user = data["user"]
        account.user_id = str(user.get("id") or account.user_id or "")
        account.email = str(user.get("email") or account.email or "") or None
        account.last_seen_at = time.time()
        account.last_keepalive_at = time.time()
        account.updated_at = time.time()
        await pool.save()
        return data

    async def get_funded_models(self, account: Account) -> dict[str, Any]:
        token = await self.ensure_access_token(account)
        inst_id, mid_b64 = self._ensure_identity(account)
        url = f"{settings.freecode_api_base}/api/workspace/funded-models"
        proof = build_dpop_proof(account.dpop_private_key_pem or "", "GET", url, access_token=token)
        headers = desktop_client_headers(
            installation_id=inst_id,
            machine_identity_b64=mid_b64,
            dpop_proof=proof,
            access_token=token,
            funded_catalog=True,
        )
        async with httpx.AsyncClient(proxy=(account.proxy or None), timeout=20.0) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code >= 400:
            raise _parse_anthropic_error(resp.status_code, resp.text)
        data = resp.json()
        if isinstance(data, dict) and data.get("models"):
            freecode_client._cached_models = data["models"]
            if data.get("defaultModel"):
                freecode_client._default_model = str(data["defaultModel"])
            freecode_client._models_fetched_at = time.time()
        return data if isinstance(data, dict) else {"models": []}

    async def sync_account(self, account: Account) -> dict[str, Any]:
        sess = await self.register_device_session(account)
        try:
            models = await self.get_funded_models(account)
        except FreecodeError:
            models = {"models": freecode_client.get_cached_models()}
        return {"session": sess, "models": models}

    async def _messages_headers(
        self,
        account: Account,
        *,
        token: str,
        url: str,
        conv_id: str,
        conv_created_at: int,
    ) -> dict[str, str]:
        inst_id, mid_b64 = self._ensure_identity(account)
        proof = build_dpop_proof(account.dpop_private_key_pem or "", "POST", url, access_token=token)
        hdrs = desktop_client_headers(
            installation_id=inst_id,
            machine_identity_b64=mid_b64,
            dpop_proof=proof,
            access_token=token,
            surface="desktop",
            conversation_id=conv_id,
            conversation_created_at=conv_created_at,
        )
        hdrs["content-type"] = "application/json"
        hdrs["anthropic-version"] = "2023-06-01"
        return hdrs

    async def stream_turn_events(
        self,
        account: Account,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_seconds: int | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream native Anthropic Messages response translated into execute_completion_events dicts."""
        url = f"{settings.freecode_api_base}/api/workspace/inference/v1/messages"
        payload = openai_to_anthropic_payload(
            model=model,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            max_tokens=max_tokens,
            temperature=temperature,
            stream=True,
        )
        conv_id, conv_created_ms = _stable_conversation_meta(account.id, messages)
        timeout = float(timeout_seconds or settings.generation_timeout_seconds)

        did_refresh = False
        did_register = False
        while True:
            token = await self.ensure_access_token(account)
            hdrs = await self._messages_headers(
                account,
                token=token,
                url=url,
                conv_id=conv_id,
                conv_created_at=conv_created_ms,
            )
            async with httpx.AsyncClient(proxy=(account.proxy or None), timeout=timeout) as client:
                async with client.stream("POST", url, json=payload, headers=hdrs) as resp:
                    if resp.status_code >= 400:
                        raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                        err = _parse_anthropic_error(resp.status_code, raw_err)
                        if err.status == 401 and not did_refresh:
                            did_refresh = True
                            await self.ensure_access_token(account, force_refresh=True)
                            continue
                        if err.code == "device_verification_required" and not did_register:
                            did_register = True
                            await self.register_device_session(account)
                            continue
                        raise err

                    usage_acc = {
                        "input": 0,
                        "output": 0,
                        "reasoning": 0,
                        "cache_read": 0,
                        "cache_write": 0,
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "reasoning_tokens": 0,
                        "cached_tokens": 0,
                    }
                    active_tools: dict[int, dict[str, Any]] = {}
                    stop_reason = "stop"
                    tool_idx = 0
                    cur_event: str | None = None

                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        if line.startswith("event:"):
                            cur_event = line[6:].strip()
                            continue
                        if not line.startswith("data:"):
                            continue
                        raw_data = line[5:].strip()
                        if not raw_data or raw_data == "[DONE]":
                            continue
                        try:
                            ev = json.loads(raw_data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        etype = str(ev.get("type") or cur_event or "")

                        if etype == "error":
                            err_obj = ev.get("error") if isinstance(ev.get("error"), dict) else ev
                            raise classify_error(
                                str(err_obj.get("type") or err_obj.get("code") or "upstream_error"),
                                str(err_obj.get("message") or raw_data),
                                status=502,
                            )

                        if etype == "message_start":
                            u = ((ev.get("message") or {}).get("usage")) if isinstance(ev.get("message"), dict) else None
                            if isinstance(u, dict):
                                usage_acc = _normalize_anthropic_usage(u)
                            continue

                        if etype == "content_block_start":
                            idx = int(ev.get("index") or 0)
                            cb = ev.get("content_block") or {}
                            if isinstance(cb, dict) and cb.get("type") == "tool_use":
                                active_tools[idx] = {
                                    "id": str(cb.get("id") or f"call_{secrets.token_hex(6)}"),
                                    "name": str(cb.get("name") or ""),
                                    "json_parts": [],
                                    "initial_input": cb.get("input"),
                                }
                            continue

                        if etype == "content_block_delta":
                            idx = int(ev.get("index") or 0)
                            delta = ev.get("delta") or {}
                            if not isinstance(delta, dict):
                                continue
                            dtype = delta.get("type")
                            if dtype == "text_delta" and delta.get("text"):
                                yield {"type": "text", "text": str(delta["text"])}
                            elif dtype == "thinking_delta" and delta.get("thinking"):
                                yield {"type": "reasoning", "text": str(delta["thinking"])}
                            elif dtype == "input_json_delta" and idx in active_tools:
                                active_tools[idx]["json_parts"].append(str(delta.get("partial_json") or ""))
                            continue

                        if etype == "content_block_stop":
                            idx = int(ev.get("index") or 0)
                            tb = active_tools.pop(idx, None)
                            if tb:
                                raw_json = "".join(tb["json_parts"]).strip()
                                if not raw_json and isinstance(tb.get("initial_input"), dict) and tb["initial_input"]:
                                    raw_json = json.dumps(tb["initial_input"], ensure_ascii=False)
                                if not raw_json:
                                    raw_json = "{}"
                                yield {
                                    "type": "tool_call",
                                    "index": tool_idx,
                                    "tool_call": {
                                        "id": tb["id"],
                                        "type": "function",
                                        "function": {"name": tb["name"], "arguments": raw_json},
                                    },
                                }
                                tool_idx += 1
                            continue

                        if etype == "message_delta":
                            delta = ev.get("delta") or {}
                            if isinstance(delta, dict) and delta.get("stop_reason"):
                                sr = str(delta["stop_reason"])
                                stop_reason = "tool_calls" if sr == "tool_use" else ("length" if sr == "max_tokens" else "stop")
                            u = ev.get("usage")
                            if isinstance(u, dict):
                                nu = _normalize_anthropic_usage(u)
                                # message_delta often carries only output_tokens; preserve message_start input counts
                                if nu["input"] or nu["cache_read"] or nu["cache_write"]:
                                    usage_acc["input"] = nu["input"]
                                    usage_acc["cache_read"] = nu["cache_read"]
                                    usage_acc["cache_write"] = nu["cache_write"]
                                    usage_acc["cached_tokens"] = nu["cached_tokens"]
                                    usage_acc["prompt_tokens"] = nu["prompt_tokens"]
                                if nu["output"]:
                                    usage_acc["output"] = nu["output"]
                                    usage_acc["completion_tokens"] = nu["completion_tokens"]
                            continue

                    if tool_idx > 0:
                        stop_reason = "tool_calls"
                    if usage_acc["prompt_tokens"] or usage_acc["completion_tokens"]:
                        yield {"type": "usage", "usage": usage_acc}
                    yield {"type": "done", "finish_reason": stop_reason}
                    return


desktop_client = DesktopClient()
