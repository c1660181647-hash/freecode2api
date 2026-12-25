from __future__ import annotations

import asyncio
import io
import os
import time
import zipfile
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from ..accounts import Account, parse_cookie_input, pool
from ..auth import SESSION_COOKIE_NAME, create_session_token, require_admin_auth
from ..config import settings
from ..desktop_auth import device_flows, exchange_device_code, start_device_flow
from ..desktop_client import desktop_client
from ..freecode_client import FreecodeError, freecode_client
from ..store import store
from .openai import collect_chat_completion, make_chat_sse_response

router = APIRouter(prefix="/admin", tags=["admin"])


class LoginRequest(BaseModel):
    username: str
    password: str


class UpdateAdminAccountRequest(BaseModel):
    current_password: str
    new_username: str
    new_password: str


class ImportAccountRequest(BaseModel):
    cookie: str
    label: str | None = None
    proxy: str | None = None
    max_concurrency: int = 0
    enabled: bool = True
    use_scratch_project: bool = True
    verify: bool = True


class BatchImportRequest(BaseModel):
    items: list[ImportAccountRequest]


class UpdateAccountRequest(BaseModel):
    label: str | None = None
    cookie: str | None = None
    proxy: str | None = None
    update_proxy: bool = False
    enabled: bool | None = None
    max_concurrency: int | None = None
    use_scratch_project: bool | None = None
    clear_cooldown: bool = False


class BatchIdsRequest(BaseModel):
    ids: list[str]


class BatchUpdateAccountsRequest(BaseModel):
    ids: list[str]
    proxy: str | None = None
    update_proxy: bool = False
    enabled: bool | None = None
    max_concurrency: int | None = None
    clear_cooldown: bool = False


class ExportAccountsRequest(BaseModel):
    ids: list[str] = []
    format: str = "json"  # json | txt


class TestAccountRequest(BaseModel):
    mode: str = "chat"  # session | chat
    model: str = "free"
    prompt: str = "只回复 OK"


class CreateKeyRequest(BaseModel):
    name: str = "Default Key"
    max_concurrency: int = 0
    channel_mode: str = "both"


class UpdateKeyRequest(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    max_concurrency: int | None = None
    channel_mode: str | None = None


class PlaygroundChatRequest(BaseModel):
    model: str = "free"
    messages: list[dict[str, Any]]
    stream: bool = True
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None
    account_id: str | None = None


@router.post("/login")
async def login(req: LoginRequest, response: Response) -> dict[str, Any]:
    if not store.verify_admin_credentials(req.username, req.password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = create_session_token(req.username)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.admin_cookie_secure,
        samesite="lax",
        max_age=7 * 86400,
    )
    return {"ok": True, "username": req.username, "session_token": token}


@router.post("/logout")
async def logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"ok": True}


@router.get("/me")
async def me(username: str = Depends(require_admin_auth)) -> dict[str, Any]:
    return {"username": username}


@router.post("/account")
async def update_admin_account(
    req: UpdateAdminAccountRequest,
    response: Response,
    username: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    if not store.verify_admin_credentials(username, req.current_password):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    try:
        new_u = await store.update_admin_credentials(req.new_username, req.new_password)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    token = create_session_token(new_u)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=settings.admin_cookie_secure,
        samesite="lax",
        max_age=7 * 86400,
    )
    return {"ok": True, "username": new_u}


@router.get("/extension.zip")
async def download_extension_zip(_: str = Depends(require_admin_auth)) -> Response:
    """Dynamically bundle the Chrome/Edge Cookie helper extension as a downloadable zip."""
    ext_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "extension")
    )
    if not os.path.isdir(ext_dir):
        raise HTTPException(status_code=404, detail="Extension directory not found")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(ext_dir):
            for fn in sorted(files):
                if fn.startswith(".") or fn.endswith((".tmp", ".pyc")):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, ext_dir).replace("\\", "/")
                zf.write(full, arcname=f"freecode2api-extension/{rel}")

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="freecode2api-extension.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/overview")
async def overview(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    accounts = pool.list_accounts()
    pub = [a.to_public_dict(pool.get_active_concurrency(a.id)) for a in accounts]
    now = time.time()
    enabled_cnt = sum(1 for a in accounts if a.enabled)
    cooling_cnt = sum(1 for a in accounts if a.cooldown_until > now)
    expiring_cnt = sum(1 for d in pub if d["expiring_soon"])
    ratios = [a.daily_used_ratio for a in accounts if a.daily_used_ratio is not None]
    avg_ratio = (sum(ratios) / len(ratios)) if ratios else None
    return {
        "accounts_total": len(accounts),
        "accounts_enabled": enabled_cnt,
        "accounts_cooling": cooling_cnt,
        "accounts_expiring_soon": expiring_cnt,
        "avg_daily_used_ratio": avg_ratio,
        "models": freecode_client.get_cached_models(),
        "default_model": freecode_client.get_default_model_id(),
        "settings": {
            "plugins_mode": settings.plugins_mode,
            "use_scratch_project": settings.use_scratch_project,
            "reset_chat_per_request": settings.reset_chat_per_request,
            "keepalive_interval_seconds": settings.keepalive_interval_seconds,
            "session_warn_hours": settings.session_warn_hours,
            "auto_clean_storage_percent": settings.auto_clean_storage_percent,
        },
        "stats": store.total_stats(),
    }


@router.get("/accounts")
async def list_accounts(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    accounts = pool.list_accounts()
    return {
        "items": [a.to_public_dict(pool.get_active_concurrency(a.id)) for a in accounts]
    }


async def _import_one(item: ImportAccountRequest) -> dict[str, Any]:
    cookies = parse_cookie_input(item.cookie)
    if not cookies:
        raise HTTPException(status_code=400, detail="未能从输入中解析出有效 Cookie")
    temp = Account(
        id="temp",
        cookies=dict(cookies),
        label=item.label,
        proxy=(item.proxy.strip() if item.proxy else settings.default_proxy) or None,
        enabled=item.enabled,
        max_concurrency=max(0, item.max_concurrency),
        use_scratch_project=item.use_scratch_project,
    )
    user_id: str | None = None
    sync_err: str | None = None
    if item.verify:
        try:
            sess = await freecode_client.get_session(temp)
            user_id = (sess.get("user") or {}).get("id")
        except FreecodeError as exc:
            raise HTTPException(status_code=exc.status or 400, detail=exc.message) from exc

    acc = await pool.add_or_update(
        cookies=temp.cookies,
        label=item.label or temp.email,
        proxy=item.proxy,
        max_concurrency=item.max_concurrency,
        enabled=item.enabled,
        use_scratch_project=item.use_scratch_project,
        user_id=user_id,
    )
    if item.verify:
        acc.email = temp.email or acc.email
        acc.session_expires_at = temp.session_expires_at
        acc.session_updated_at = temp.session_updated_at
        acc.last_seen_at = temp.last_seen_at
        acc.last_keepalive_at = temp.last_keepalive_at
        await pool.save()
        try:
            async with freecode_client._make_client(acc, timeout=20.0) as client:
                results = await asyncio.gather(
                    freecode_client.get_funded_models(acc, force=True, client=client),
                    freecode_client.sync_usage(acc, client=client),
                    freecode_client.sync_cloud_and_storage(acc, client=client),
                    return_exceptions=True,
                )
            for res in results:
                if isinstance(res, FreecodeError):
                    sync_err = res.message
                    break
        except FreecodeError as exc:
            sync_err = exc.message
    return {
        "account": acc.to_public_dict(pool.get_active_concurrency(acc.id)),
        "sync_warning": sync_err,
    }


@router.post("/accounts/import")
async def import_account(req: ImportAccountRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    return await _import_one(req)


@router.post("/accounts/batch-import")
async def batch_import(req: BatchImportRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    ok = 0
    for idx, item in enumerate(req.items):
        try:
            r = await _import_one(item)
            ok += 1
            results.append({"index": idx, "ok": True, **r})
        except HTTPException as exc:
            results.append({"index": idx, "ok": False, "error": str(exc.detail)})
        except Exception as exc:
            results.append({"index": idx, "ok": False, "error": str(exc)})
    return {"ok_count": ok, "total": len(req.items), "results": results}


@router.patch("/accounts/{account_id}")
async def update_account(
    account_id: str,
    req: UpdateAccountRequest,
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    acc = pool.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    if req.label is not None:
        acc.label = req.label.strip() or None
    if req.cookie is not None and req.cookie.strip():
        parsed = parse_cookie_input(req.cookie)
        if not parsed:
            raise HTTPException(status_code=400, detail="Cookie 格式无效")
        acc.cookies = parsed
    if req.update_proxy or req.proxy is not None:
        acc.proxy = (req.proxy or "").strip() or None
    if req.enabled is not None:
        acc.enabled = req.enabled
    if req.max_concurrency is not None:
        acc.max_concurrency = max(0, int(req.max_concurrency))
    if req.use_scratch_project is not None:
        acc.use_scratch_project = req.use_scratch_project
    if req.clear_cooldown:
        acc.cooldown_until = 0.0
        acc.last_error = None
        acc.last_error_code = None
    acc.updated_at = time.time()
    await pool.save()
    return {"account": acc.to_public_dict(pool.get_active_concurrency(acc.id))}


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    ok = await pool.delete(account_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Account not found")
    return {"ok": True}


@router.post("/accounts/batch-delete")
async def batch_delete_accounts(req: BatchIdsRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    deleted = 0
    for aid in req.ids:
        if await pool.delete(aid):
            deleted += 1
    return {"deleted": deleted}


@router.post("/accounts/export")
async def export_accounts(req: ExportAccountsRequest, _: str = Depends(require_admin_auth)) -> Response:
    """Export selected (or all) accounts as JSON or batch-import-compatible TXT."""
    import json

    all_accs = pool.list_accounts()
    if req.ids:
        wanted = set(req.ids)
        targets = [a for a in all_accs if a.id in wanted]
    else:
        targets = all_accs

    fmt = (req.format or "json").strip().lower()
    if fmt == "txt":
        lines = [
            f"{a.cookie_header()}|||{a.label or a.email or ''}|||{a.proxy or ''}|||{a.max_concurrency}"
            for a in targets
        ]
        content = "\n".join(lines) + ("\n" if lines else "")
        return Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="freecode2api-accounts.txt"',
                "Cache-Control": "no-store",
            },
        )

    payload = [
        {
            "label": a.label or a.email or "",
            "email": a.email,
            "user_id": a.user_id,
            "cookie": a.cookie_header(),
            "cookies": a.cookies,
            "proxy": a.proxy or "",
            "max_concurrency": a.max_concurrency,
            "enabled": a.enabled,
            "use_scratch_project": a.use_scratch_project,
        }
        for a in targets
    ]
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="freecode2api-accounts.json"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/accounts/batch-update")
async def batch_update_accounts(req: BatchUpdateAccountsRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    updated = 0
    for aid in req.ids:
        acc = pool.get_account(aid)
        if not acc:
            continue
        if req.update_proxy or req.proxy is not None:
            acc.proxy = (req.proxy or "").strip() or None
        if req.enabled is not None:
            acc.enabled = req.enabled
        if req.max_concurrency is not None:
            acc.max_concurrency = max(0, int(req.max_concurrency))
        if req.clear_cooldown:
            acc.cooldown_until = 0.0
            acc.last_error = None
            acc.last_error_code = None
        acc.updated_at = time.time()
        updated += 1
    if updated:
        await pool.save()
    return {"updated": updated}


class DesktopDeviceStartRequest(BaseModel):
    proxy: str | None = None


class DesktopDevicePollRequest(BaseModel):
    flow_id: str
    label: str | None = None
    proxy: str | None = None
    max_concurrency: int = 0


@router.post("/desktop/device/start")
async def desktop_device_start(
    req: DesktopDeviceStartRequest,
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    try:
        flow = await start_device_flow(proxy=req.proxy or settings.default_proxy or None)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "flow_id": flow.flow_id,
        "user_code": flow.user_code,
        "verification_uri": flow.verification_uri,
        "verification_uri_complete": flow.verification_uri_complete,
        "expires_in": max(0, int(flow.expires_at - time.time())),
        "interval": flow.interval,
    }


@router.post("/desktop/device/poll")
async def desktop_device_poll(
    req: DesktopDevicePollRequest,
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    flow = device_flows.get(req.flow_id)
    if not flow:
        return {"status": "expired", "message": "设备码会话不存在或已过期，请重新发起"}
    try:
        status, data = await exchange_device_code(flow)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if status in ("pending", "slow_down"):
        return {"status": status, "interval": flow.interval}
    if status in ("expired", "denied"):
        device_flows.remove(flow.flow_id)
        return {"status": status, "message": "授权已过期" if status == "expired" else "用户拒绝授权"}

    access_token = str(data["access_token"])
    refresh_token = str(data.get("refresh_token") or "") or None
    expires_at = time.time() + int(data.get("expires_in") or 3600)
    acc = await pool.add_or_update_desktop(
        access_token=access_token,
        refresh_token=refresh_token,
        token_expires_at=expires_at,
        dpop_private_key_pem=flow.dpop_private_key_pem,
        installation_id=flow.installation_id,
        machine_identity_b64=flow.machine_identity_b64,
        label=req.label,
        proxy=(req.proxy if req.proxy is not None else flow.proxy),
        max_concurrency=req.max_concurrency,
    )
    device_flows.remove(flow.flow_id)
    sync_warning = None
    try:
        await desktop_client.sync_account(acc)
    except FreecodeError as exc:
        sync_warning = exc.message
    return {
        "status": "ok",
        "account": acc.to_public_dict(pool.get_active_concurrency(acc.id)),
        "warning": sync_warning,
    }


@router.post("/accounts/{account_id}/refresh")
async def refresh_account(account_id: str, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    acc = pool.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        data = await (desktop_client.sync_account(acc) if acc.auth_type == "desktop" else freecode_client.sync_account_full(acc))
        return {
            "ok": True,
            "account": acc.to_public_dict(pool.get_active_concurrency(acc.id)),
            "models": data.get("models"),
        }
    except FreecodeError as exc:
        await pool.mark_error(
            acc,
            code=exc.code,
            message=exc.message,
            cooldown_seconds=exc.cooldown_seconds,
            disable=exc.disable_account,
        )
        raise HTTPException(status_code=exc.status or 502, detail=exc.message) from exc


@router.post("/accounts/batch-refresh")
async def batch_refresh_accounts(req: BatchIdsRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    sem = asyncio.Semaphore(5)
    targets = [acc for aid in req.ids if (acc := pool.get_account(aid)) is not None]

    async def _one(acc: Account) -> dict[str, Any]:
        async with sem:
            try:
                if acc.auth_type == "desktop":
                    await desktop_client.sync_account(acc)
                else:
                    await freecode_client.sync_account_full(acc)
                return {"id": acc.id, "ok": True}
            except FreecodeError as exc:
                await pool.mark_error(
                    acc,
                    code=exc.code,
                    message=exc.message,
                    cooldown_seconds=exc.cooldown_seconds,
                    disable=exc.disable_account,
                )
                return {"id": acc.id, "ok": False, "error": exc.message}

    results = await asyncio.gather(*(_one(a) for a in targets)) if targets else []
    return {"results": list(results)}


@router.post("/accounts/refresh-all")
async def refresh_all_accounts(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    ids = [a.id for a in pool.list_accounts()]
    return await batch_refresh_accounts(BatchIdsRequest(ids=ids), _)


@router.post("/accounts/{account_id}/reset-project")
async def reset_warm_project(
    account_id: str,
    delete_remote: bool = Query(default=False),
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    acc = pool.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    old_pid = acc.warm_project_id
    if delete_remote and old_pid:
        try:
            await freecode_client.delete_project(acc, old_pid)
        except FreecodeError:
            pass
    acc.warm_project_id = None
    acc.warm_chat_id = None
    acc.updated_at = time.time()
    await pool.save()
    return {"ok": True, "old_project_id": old_pid, "account": acc.to_public_dict(pool.get_active_concurrency(acc.id))}


@router.post("/accounts/{account_id}/cleanup-projects")
async def cleanup_account_projects(
    account_id: str,
    include_warm: bool = Query(default=False),
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    acc = pool.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    try:
        res = await freecode_client.cleanup_api_projects(acc, include_warm=include_warm)
        return {"ok": True, **res, "account": acc.to_public_dict(pool.get_active_concurrency(acc.id))}
    except FreecodeError as exc:
        raise HTTPException(status_code=exc.status or 502, detail=exc.message) from exc


@router.post("/accounts/{account_id}/test")
async def test_account(
    account_id: str,
    req: TestAccountRequest,
    _: str = Depends(require_admin_auth),
) -> dict[str, Any]:
    acc = pool.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    t0 = time.monotonic()
    if req.mode == "session":
        try:
            data = await (desktop_client.sync_account(acc) if acc.auth_type == "desktop" else freecode_client.sync_account_full(acc))
            return {
                "ok": True,
                "mode": "session",
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "account": acc.to_public_dict(pool.get_active_concurrency(acc.id)),
                "models": data.get("models"),
            }
        except FreecodeError as exc:
            raise HTTPException(status_code=exc.status or 502, detail=exc.message) from exc

    text_chunks: list[str] = []
    reason_chunks: list[str] = []
    usage: dict[str, int] = {}
    fallback_from: str | None = None
    try:
        async with pool.acquire_slot(acc):
            if acc.auth_type == "desktop":
                async for ev in desktop_client.stream_turn_events(
                    acc,
                    model=req.model or "free",
                    messages=[{"role": "user", "content": req.prompt}],
                    timeout_seconds=90,
                ):
                    if ev["type"] == "text":
                        text_chunks.append(ev["text"])
                    elif ev["type"] == "reasoning":
                        reason_chunks.append(ev["text"])
                    elif ev["type"] == "usage":
                        usage = ev["usage"]
            else:
                async with pool.get_lock(acc.id):
                    async for ev in freecode_client.stream_turn(
                        acc,
                        text=req.prompt,
                        funded_model=req.model or "free",
                        timeout_seconds=90,
                    ):
                        if ev.kind == "text":
                            text_chunks.append(ev.text)
                        elif ev.kind == "reasoning":
                            reason_chunks.append(ev.text)
                        elif ev.kind == "usage":
                            usage = ev.usage
                        elif ev.kind == "fallback":
                            fallback_from = ev.fallback_from
        await pool.mark_success(acc)
        if acc.auth_type != "desktop":
            asyncio.create_task(freecode_client.sync_usage(acc))
        return {
            "ok": True,
            "mode": "chat",
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "reply": "".join(text_chunks),
            "reasoning": "".join(reason_chunks),
            "usage": usage,
            "fallback_from": fallback_from,
            "warm_project_id": acc.warm_project_id,
            "warm_chat_id": acc.warm_chat_id,
        }
    except FreecodeError as exc:
        await pool.mark_error(
            acc,
            code=exc.code,
            message=exc.message,
            cooldown_seconds=exc.cooldown_seconds,
            disable=exc.disable_account,
        )
        raise HTTPException(status_code=exc.status or 502, detail=exc.message) from exc


@router.post("/models/refresh")
async def refresh_models(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    candidates = pool.pick_candidates() or [a for a in pool.list_accounts() if a.enabled]
    if not candidates:
        return {"models": freecode_client.get_cached_models(), "defaultModel": freecode_client.get_default_model_id()}
    last_err: str | None = None
    for acc in candidates[:3]:
        try:
            data = await (desktop_client.get_funded_models(acc) if acc.auth_type == "desktop" else freecode_client.get_funded_models(acc, force=True))
            return data
        except FreecodeError as exc:
            last_err = exc.message
    raise HTTPException(status_code=502, detail=last_err or "Failed to refresh models")


class ModelAliasItem(BaseModel):
    source: str
    target: str


class UpdateModelAliasesRequest(BaseModel):
    aliases: dict[str, str] | None = None
    items: list[ModelAliasItem] | None = None


@router.get("/model-aliases")
async def get_model_aliases(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    aliases = store.get_model_aliases()
    return {
        "aliases": aliases,
        "items": [{"source": k, "target": v} for k, v in aliases.items()],
        "upstream_models": [str(m.get("id") or "") for m in freecode_client.get_cached_models() if m.get("id")],
    }


@router.put("/model-aliases")
async def put_model_aliases(req: UpdateModelAliasesRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    merged: dict[str, str] = {}
    if req.aliases:
        merged.update(req.aliases)
    if req.items:
        for item in req.items:
            if item.source.strip() and item.target.strip():
                merged[item.source.strip()] = item.target.strip()
    try:
        saved = await store.set_model_aliases(merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "ok": True,
        "aliases": saved,
        "items": [{"source": k, "target": v} for k, v in saved.items()],
    }


@router.get("/keys")
async def list_keys(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    return {
        "items": [k.to_dict(store.get_key_active_concurrency(k.id)) for k in store.list_keys()],
        "has_env_api_key": bool(settings.api_key),
    }


@router.post("/keys")
async def create_key(req: CreateKeyRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    try:
        rec = await store.create_key(req.name, req.max_concurrency, req.channel_mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"item": rec.to_dict(0)}


@router.patch("/keys/{key_id}")
async def update_key(key_id: str, req: UpdateKeyRequest, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    try:
        rec = await store.update_key(
            key_id,
            enabled=req.enabled,
            max_concurrency=req.max_concurrency,
            name=req.name,
            channel_mode=req.channel_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not rec:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"item": rec.to_dict(store.get_key_active_concurrency(rec.id))}


@router.delete("/keys/{key_id}")
async def delete_key(key_id: str, _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    ok = await store.delete_key(key_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"ok": True}


@router.get("/logs")
async def list_logs(limit: int = Query(default=100, ge=1, le=500), _: str = Depends(require_admin_auth)) -> dict[str, Any]:
    return {"items": store.list_logs(limit), "stats": store.total_stats()}


@router.delete("/logs")
async def clear_logs(_: str = Depends(require_admin_auth)) -> dict[str, Any]:
    cleared = await store.clear_logs()
    return {"cleared": cleared}


@router.post("/playground/chat")
async def playground_chat(req: PlaygroundChatRequest, _: str = Depends(require_admin_auth)):
    """Session-authenticated chat endpoint for the admin Web UI (no API key needed)."""
    if not req.messages:
        raise HTTPException(status_code=400, detail="messages cannot be empty")
    if req.stream:
        return make_chat_sse_response(
            model=req.model,
            messages=req.messages,
            tools=req.tools,
            tool_choice=req.tool_choice,
            preferred_account_id=(req.account_id or None),
            include_meta=True,
        )
    return await collect_chat_completion(
        model=req.model,
        messages=req.messages,
        tools=req.tools,
        tool_choice=req.tool_choice,
        preferred_account_id=(req.account_id or None),
        include_meta=True,
    )
