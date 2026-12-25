from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from ..auth import require_api_key
from .openai import execute_completion_events

logger = logging.getLogger("freecode2api.responses")
router = APIRouter(prefix="/v1", tags=["responses"])


class ResponsesRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "free"
    input: Any = ""
    instructions: str | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    stream: bool = False


def _normalize_tools(raw_tools: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]] | None, dict[str, str]]:
    """Normalize Chat & Responses API tool schemas (including Codex custom/local_shell/shell).

    Returns (openai_function_tools, tool_kind_by_name).
    """
    if not raw_tools:
        return None, {}
    out: list[dict[str, Any]] = []
    kind_map: dict[str, str] = {}
    for t in raw_tools:
        if not isinstance(t, dict):
            continue
        ttype = str(t.get("type") or "").strip().lower()
        if ttype == "function" and isinstance(t.get("function"), dict):
            name = str(t["function"].get("name") or "").strip()
            if name:
                kind_map[name] = "function"
            out.append(t)
        elif ttype == "function" and t.get("name"):
            name = str(t["name"]).strip()
            kind_map[name] = "function"
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": t.get("description") or "",
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
        elif ttype == "custom" and t.get("name"):
            name = str(t["name"]).strip()
            kind_map[name] = "custom"
            desc = str(t.get("description") or f"Custom tool '{name}'. Pass raw text in the 'input' string field.")
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "input": {
                                    "type": "string",
                                    "description": "Raw text input payload for this tool.",
                                }
                            },
                            "required": ["input"],
                        },
                    },
                }
            )
        elif ttype == "local_shell":
            name = str(t.get("name") or "local_shell").strip()
            kind_map[name] = "local_shell"
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(t.get("description") or "Execute a command on the user's local shell."),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "command": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Command argv array, e.g. ['bash','-lc','cat file'].",
                                },
                                "working_directory": {"type": "string"},
                                "timeout_ms": {"type": "integer"},
                            },
                            "required": ["command"],
                        },
                    },
                }
            )
        elif ttype == "shell":
            name = str(t.get("name") or "shell").strip()
            kind_map[name] = "shell"
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(t.get("description") or "Run shell commands on the user's local computer."),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "commands": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "List of shell command strings to execute.",
                                },
                                "timeout_ms": {"type": "integer"},
                                "max_output_length": {"type": "integer"},
                            },
                            "required": ["commands"],
                        },
                    },
                }
            )
        elif t.get("name") and ttype not in ("web_search", "web_search_preview", "file_search", "code_interpreter"):
            name = str(t["name"]).strip()
            kind_map[name] = "function"
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": t.get("description") or "",
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                }
            )
    return (out or None), kind_map


def _normalize_tool_choice(raw_choice: Any) -> Any:
    if isinstance(raw_choice, dict) and raw_choice.get("type") in ("function", "custom") and "name" in raw_choice and "function" not in raw_choice:
        return {"type": "function", "function": {"name": raw_choice["name"]}}
    return raw_choice


def _build_responses_tool_item(tc: dict[str, Any], kind_map: dict[str, str], *, completed: bool) -> dict[str, Any]:
    name = str(tc["function"]["name"])
    raw_args = str(tc["function"]["arguments"] or "{}")
    call_id = str(tc["id"])
    kind = kind_map.get(name, "function")
    status = "completed" if completed else "in_progress"

    if kind == "custom":
        raw_input = raw_args
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict) and "input" in parsed:
                val = parsed["input"]
                raw_input = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
        return {
            "id": f"ct_{secrets.token_hex(8)}",
            "type": "custom_tool_call",
            "status": status,
            "call_id": call_id,
            "name": name,
            "input": raw_input if completed else "",
            "_full_input": raw_input,
        }

    if kind == "local_shell":
        cmd: list[str] = []
        action: dict[str, Any] = {"type": "exec", "command": cmd}
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                raw_cmd = parsed.get("command") or parsed.get("cmd")
                if isinstance(raw_cmd, list):
                    cmd = [str(x) for x in raw_cmd]
                elif isinstance(raw_cmd, str) and raw_cmd.strip():
                    cmd = ["bash", "-lc", raw_cmd]
                action["command"] = cmd
                if parsed.get("working_directory"):
                    action["working_directory"] = str(parsed["working_directory"])
                if parsed.get("timeout_ms") is not None:
                    action["timeout_ms"] = int(parsed["timeout_ms"])
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        return {
            "id": f"lsh_{secrets.token_hex(8)}",
            "type": "local_shell_call",
            "status": status,
            "call_id": call_id,
            "action": action,
        }

    if kind == "shell":
        cmds: list[str] = []
        action = {"commands": cmds}
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                raw_cmds = parsed.get("commands") or parsed.get("command") or parsed.get("cmd")
                if isinstance(raw_cmds, list):
                    cmds = [str(x) for x in raw_cmds]
                elif isinstance(raw_cmds, str) and raw_cmds.strip():
                    cmds = [raw_cmds]
                action["commands"] = cmds
                if parsed.get("timeout_ms") is not None:
                    action["timeout_ms"] = int(parsed["timeout_ms"])
                if parsed.get("max_output_length") is not None:
                    action["max_output_length"] = int(parsed["max_output_length"])
        except (json.JSONDecodeError, ValueError, TypeError):
            pass
        return {
            "id": f"sh_{secrets.token_hex(8)}",
            "type": "shell_call",
            "status": status,
            "call_id": call_id,
            "action": action,
        }

    return {
        "id": f"fc_{secrets.token_hex(8)}",
        "type": "function_call",
        "status": status,
        "call_id": call_id,
        "name": name,
        "arguments": raw_args if completed else "",
        "_full_arguments": raw_args,
    }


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
        if itype == "custom_tool_call":
            raw_in = item.get("input")
            in_str = raw_in if isinstance(raw_in, str) else json.dumps(raw_in or "", ensure_ascii=False)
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
                                "arguments": json.dumps({"input": in_str}, ensure_ascii=False),
                            },
                        }
                    ],
                }
            )
            continue
        if itype in ("local_shell_call", "shell_call"):
            act = item.get("action") if isinstance(item.get("action"), dict) else {}
            tname = str(item.get("name") or ("local_shell" if itype == "local_shell_call" else "shell"))
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": str(item.get("call_id") or item.get("id") or f"call_{secrets.token_hex(6)}"),
                            "type": "function",
                            "function": {
                                "name": tname,
                                "arguments": json.dumps(act, ensure_ascii=False),
                            },
                        }
                    ],
                }
            )
            continue
        if itype in ("function_call_output", "custom_tool_call_output", "local_shell_call_output", "shell_call_output"):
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
    tools, kind_map = _normalize_tools(req.tools)
    tool_choice = _normalize_tool_choice(req.tool_choice)
    raw_tool_types = [str(t.get("type") or "?") for t in (req.tools or []) if isinstance(t, dict)]
    logger.info(
        "REQ /v1/responses model=%s stream=%s input_items=%s raw_tools=%d norm_tools=%d tool_types=%s extra_keys=%s",
        req.model,
        req.stream,
        len(req.input) if isinstance(req.input, list) else (1 if req.input else 0),
        len(req.tools or []),
        len(tools or []),
        raw_tool_types[:12],
        sorted((req.model_extra or {}).keys())[:12],
    )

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
                item_done = _build_responses_tool_item(tc, kind_map, completed=True)
                item_done.pop("_full_arguments", None)
                item_done.pop("_full_input", None)
                output_items.append(item_done)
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
                out_idx = len(completed_items)
                item_added = _build_responses_tool_item(tc, kind_map, completed=False)
                item_done = _build_responses_tool_item(tc, kind_map, completed=True)
                full_args = item_done.pop("_full_arguments", None)
                full_in = item_done.pop("_full_input", None)
                item_added.pop("_full_arguments", None)
                item_added.pop("_full_input", None)
                item_id = item_done["id"]
                yield _sse_event(
                    "response.output_item.added",
                    {"type": "response.output_item.added", "sequence_number": next_seq(), "output_index": out_idx, "item": item_added},
                )
                if item_done["type"] == "function_call" and full_args is not None:
                    yield _sse_event(
                        "response.function_call_arguments.delta",
                        {"type": "response.function_call_arguments.delta", "sequence_number": next_seq(), "item_id": item_id, "output_index": out_idx, "delta": full_args},
                    )
                    yield _sse_event(
                        "response.function_call_arguments.done",
                        {"type": "response.function_call_arguments.done", "sequence_number": next_seq(), "item_id": item_id, "output_index": out_idx, "arguments": full_args},
                    )
                elif item_done["type"] == "custom_tool_call" and full_in is not None:
                    yield _sse_event(
                        "response.custom_tool_call_input.delta",
                        {"type": "response.custom_tool_call_input.delta", "sequence_number": next_seq(), "item_id": item_id, "output_index": out_idx, "delta": full_in},
                    )
                    yield _sse_event(
                        "response.custom_tool_call_input.done",
                        {"type": "response.custom_tool_call_input.done", "sequence_number": next_seq(), "item_id": item_id, "output_index": out_idx, "input": full_in},
                    )
                yield _sse_event(
                    "response.output_item.done",
                    {"type": "response.output_item.done", "sequence_number": next_seq(), "output_index": out_idx, "item": item_done},
                )
                completed_items.append(item_done)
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
