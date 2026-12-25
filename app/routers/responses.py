from __future__ import annotations

import json
import secrets
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from ..auth import require_api_key
from .openai import execute_completion_events

router = APIRouter(prefix="/v1", tags=["responses"])


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "free"
    input: Any = ""
    instructions: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    stream: bool = False


def _normalize_tools(raw_tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not raw_tools:
        return None
    out: list[dict[str, Any]] = []
    for t in raw_tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            out.append(t)
        elif t.get("type") == "function" and t.get("name"):
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description") or "",
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
    return out or None


def _normalize_tool_choice(raw_choice: Any) -> Any:
    if isinstance(raw_choice, dict) and raw_choice.get("type") == "function" and "name" in raw_choice and "function" not in raw_choice:
        return {"type": "function", "function": {"name": raw_choice["name"]}}
    return raw_choice


def _convert_content_parts(content: Any) -> str | list[dict[str, Any]]:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or "")
    out: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, str):
            out.append({"type": "text", "text": part})
        elif isinstance(part, dict):
            ptype = part.get("type")
            if ptype in ("input_text", "output_text", "text"):
                out.append({"type": "text", "text": str(part.get("text") or "")})
            elif ptype == "input_image":
                img_url = part.get("image_url")
                if isinstance(img_url, str) and img_url:
                    out.append({"type": "image_url", "image_url": {"url": img_url}})
                elif isinstance(img_url, dict) and img_url.get("url"):
                    out.append({"type": "image_url", "image_url": img_url})
    if len(out) == 1 and out[0]["type"] == "text":
        return out[0]["text"]
    return out


def convert_responses_input_to_messages(raw_input: Any, instructions: str | None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if instructions and instructions.strip():
        messages.append({"role": "system", "content": instructions.strip()})

    if isinstance(raw_input, str):
        if raw_input:
            messages.append({"role": "user", "content": raw_input})
        return messages

    if not isinstance(raw_input, list):
        return messages

    for item in raw_input:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "function_call":
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": str(item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}"),
                            "type": "function",
                            "function": {
                                "name": str(item.get("name") or ""),
                                "arguments": str(item.get("arguments") or "{}"),
                            },
                        }
                    ],
                }
            )
            continue
        if itype == "function_call_output":
            output_val = item.get("output")
            out_str = output_val if isinstance(output_val, str) else json.dumps(output_val, ensure_ascii=False)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(item.get("call_id") or ""),
                    "name": str(item.get("name") or ""),
                    "content": out_str,
                }
            )
            continue
        if itype == "reasoning":
            continue
        role = str(item.get("role") or "user").lower()
        content = _convert_content_parts(item.get("content"))
        messages.append({"role": role, "content": content})
    return messages


def _responses_usage(raw: dict[str, int]) -> dict[str, Any]:
    inp = int(raw.get("prompt_tokens") or 0)
    out = int(raw.get("completion_tokens") or 0)
    cached = int(raw.get("cached_tokens") or 0)
    reasoning = int(raw.get("reasoning_tokens") or 0)
    return {
        "input_tokens": inp,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": out,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": inp + out,
    }


def _sse_event(event_name: str, payload: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/responses")
async def create_response(
    req: ResponsesRequest,
    api_key_id: str | None = Depends(require_api_key),
):
    messages = convert_responses_input_to_messages(req.input, req.instructions)
    if not messages:
        raise HTTPException(status_code=400, detail="input cannot be empty")
    tools = _normalize_tools(req.tools)
    tool_choice = _normalize_tool_choice(req.tool_choice)

    resp_id = f"resp_{secrets.token_hex(12)}"
    created_at = int(time.time())

    if not req.stream:
        text_parts: list[str] = []
        reason_parts: list[str] = []
        output_items: list[dict[str, Any]] = []
        usage_raw: dict[str, int] = {}

        async for ev in execute_completion_events(
            model=req.model,
            messages=messages,
            stream=False,
            tools=tools,
            tool_choice=tool_choice,
            api_key_id=api_key_id,
        ):
            et = ev["type"]
            if et == "error":
                raise HTTPException(status_code=ev.get("status") or 502, detail=ev["message"])
            if et == "text":
                text_parts.append(ev["text"])
            elif et == "reasoning":
                reason_parts.append(ev["text"])
            elif et == "tool_call":
                tc = ev["tool_call"]
                output_items.append(
                    {
                        "id": f"fc_{secrets.token_hex(8)}",
                        "type": "function_call",
                        "status": "completed",
                        "call_id": tc["id"],
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"],
                    }
                )
            elif et == "usage":
                usage_raw = ev["usage"]

        full_text = "".join(text_parts)
        items: list[dict[str, Any]] = []
        if reason_parts:
            items.append(
                {
                    "id": f"rs_{secrets.token_hex(8)}",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "".join(reason_parts)}],
                }
            )
        if full_text:
            items.append(
                {
                    "id": f"msg_{secrets.token_hex(8)}",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": full_text, "annotations": []}],
                }
            )
        items.extend(output_items)
        return {
            "id": resp_id,
            "object": "response",
            "created_at": created_at,
            "status": "completed",
            "model": req.model,
            "output": items,
            "output_text": full_text,
            "usage": _responses_usage(usage_raw),
        }

    async def event_stream() -> AsyncIterator[str]:
        seq = 0

        def next_seq() -> int:
            nonlocal seq
            seq += 1
            return seq

        base_resp = {
            "id": resp_id,
            "object": "response",
            "created_at": created_at,
            "status": "in_progress",
            "model": req.model,
            "output": [],
        }
        yield _sse_event("response.created", {"type": "response.created", "sequence_number": next_seq(), "response": base_resp})
        yield _sse_event("response.in_progress", {"type": "response.in_progress", "sequence_number": next_seq(), "response": base_resp})

        msg_item_id: str | None = None
        msg_output_idx: int | None = None
        text_buf: list[str] = []
        completed_items: list[dict[str, Any]] = []
        usage_raw: dict[str, int] = {}

        async for ev in execute_completion_events(
            model=req.model,
            messages=messages,
            stream=True,
            tools=tools,
            tool_choice=tool_choice,
            api_key_id=api_key_id,
        ):
            et = ev["type"]
            if et == "error":
                failed = {**base_resp, "status": "failed", "error": {"code": ev["code"], "message": ev["message"]}}
                yield _sse_event("response.failed", {"type": "response.failed", "sequence_number": next_seq(), "response": failed})
                return
            if et == "usage":
                usage_raw = ev["usage"]
                continue
            if et == "text":
                if msg_item_id is None:
                    msg_item_id = f"msg_{secrets.token_hex(8)}"
                    msg_output_idx = len(completed_items)
                    msg_item = {
                        "id": msg_item_id,
                        "type": "message",
                        "status": "in_progress",
                        "role": "assistant",
                        "content": [],
                    }
                    yield _sse_event(
                        "response.output_item.added",
                        {"type": "response.output_item.added", "sequence_number": next_seq(), "output_index": msg_output_idx, "item": msg_item},
                    )
                    yield _sse_event(
                        "response.content_part.added",
                        {
                            "type": "response.content_part.added",
                            "sequence_number": next_seq(),
                            "item_id": msg_item_id,
                            "output_index": msg_output_idx,
                            "content_index": 0,
                            "part": {"type": "output_text", "text": "", "annotations": []},
                        },
                    )
                text_buf.append(ev["text"])
                yield _sse_event(
                    "response.output_text.delta",
                    {
                        "type": "response.output_text.delta",
                        "sequence_number": next_seq(),
                        "item_id": msg_item_id,
                        "output_index": msg_output_idx,
                        "content_index": 0,
                        "delta": ev["text"],
                    },
                )
            elif et == "tool_call":
                # Close message item first if open
                if msg_item_id is not None and msg_output_idx is not None:
                    full_txt = "".join(text_buf)
                    done_msg = {
                        "id": msg_item_id,
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": full_txt, "annotations": []}],
                    }
                    yield _sse_event(
                        "response.output_text.done",
                        {"type": "response.output_text.done", "sequence_number": next_seq(), "item_id": msg_item_id, "output_index": msg_output_idx, "content_index": 0, "text": full_txt},
                    )
                    yield _sse_event(
                        "response.output_item.done",
                        {"type": "response.output_item.done", "sequence_number": next_seq(), "output_index": msg_output_idx, "item": done_msg},
                    )
                    completed_items.append(done_msg)
                    msg_item_id = None
                    msg_output_idx = None

                tc = ev["tool_call"]
                fc_id = f"fc_{secrets.token_hex(8)}"
                out_idx = len(completed_items)
                fc_added = {
                    "id": fc_id,
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "arguments": "",
                }
                fc_done = {**fc_added, "status": "completed", "arguments": tc["function"]["arguments"]}
                yield _sse_event(
                    "response.output_item.added",
                    {"type": "response.output_item.added", "sequence_number": next_seq(), "output_index": out_idx, "item": fc_added},
                )
                yield _sse_event(
                    "response.function_call_arguments.delta",
                    {"type": "response.function_call_arguments.delta", "sequence_number": next_seq(), "item_id": fc_id, "output_index": out_idx, "delta": tc["function"]["arguments"]},
                )
                yield _sse_event(
                    "response.function_call_arguments.done",
                    {"type": "response.function_call_arguments.done", "sequence_number": next_seq(), "item_id": fc_id, "output_index": out_idx, "arguments": tc["function"]["arguments"]},
                )
                yield _sse_event(
                    "response.output_item.done",
                    {"type": "response.output_item.done", "sequence_number": next_seq(), "output_index": out_idx, "item": fc_done},
                )
                completed_items.append(fc_done)
            elif et == "done":
                if msg_item_id is not None and msg_output_idx is not None:
                    full_txt = "".join(text_buf)
                    done_msg = {
                        "id": msg_item_id,
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": full_txt, "annotations": []}],
                    }
                    yield _sse_event(
                        "response.output_text.done",
                        {"type": "response.output_text.done", "sequence_number": next_seq(), "item_id": msg_item_id, "output_index": msg_output_idx, "content_index": 0, "text": full_txt},
                    )
                    yield _sse_event(
                        "response.output_item.done",
                        {"type": "response.output_item.done", "sequence_number": next_seq(), "output_index": msg_output_idx, "item": done_msg},
                    )
                    completed_items.append(done_msg)
                final_resp = {
                    **base_resp,
                    "status": "completed",
                    "output": completed_items,
                    "output_text": "".join(text_buf),
                    "usage": _responses_usage(usage_raw),
                }
                yield _sse_event(
                    "response.completed",
                    {"type": "response.completed", "sequence_number": next_seq(), "response": final_resp},
                )
                return

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
