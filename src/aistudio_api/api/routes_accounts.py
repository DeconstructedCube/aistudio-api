"""账号管理路由。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from fastapi import APIRouter, Body, Depends, HTTPException, Path as FastApiPath

from aistudio_api.api.account_schemas import (
    AccountResponse,
    ImportBundleRequest,
    ImportBundleResponse,
    ImportCookiesRequest,
    ImportCookiesResponse,
    ProbeAndImportRequest,
    ProbeAndImportResponse,
    ToggleAccountRequest,
    UpdateAccountRequest,
    UpdateGroupRequest,
    UpdateNotesRequest,
    UpdateTierRequest,
    to_account_response,
)
from aistudio_api.api.dependencies import (
    get_account_service,
    get_runtime_state,
)
from aistudio_api.api.routes_account_presets import router as presets_router
from aistudio_api.application.account_import_service import (
    AccountImportError,
    import_bundle_accounts,
    import_single_cookies,
    probe_and_import_accounts,
)
from aistudio_api.infrastructure.account.account_prober import (
    probe_account_benefit_tier,
    probe_account_email,
)
from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier
from aistudio_api.infrastructure.account.credential_cache import (
    load_cookies_from_auth_file,
)
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.common import mask_email
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.api.state import RuntimeState
    from aistudio_api.application.account_service import AccountService

log = get_logger("accounts")

router = APIRouter(prefix="/accounts")
router.include_router(presets_router)

__all__ = [
    "router",
]


def _sync_active_session_tier(
    runtime_state: RuntimeState,
    account_service: AccountService,
    account_id: str,
    tier: str,
) -> None:
    client_obj = getattr(runtime_state, "client", None)
    gateway_session = client_obj.session if client_obj is not None else None
    active = account_service.get_active_account()
    if gateway_session is not None and active is not None and active.id == account_id:
        clean_tier = normalize_benefit_tier(tier)
        gateway_session._tier = clean_tier
        if gateway_session.active_context is not None:
            gateway_session.active_context.tier = clean_tier


async def _failover_active_account_after_delete(
    account_service: AccountService,
    runtime_state: RuntimeState,
) -> None:
    remaining_accounts = account_service.list_accounts()
    new_active = next((a for a in remaining_accounts if a.enabled), None)
    gateway_session = runtime_state.client.session if runtime_state.client else None
    if new_active is not None:
        account_service.set_active_account(new_active.id)
        if gateway_session is not None:
            new_auth_path = account_service.get_account_auth_path(new_active.id)
            await gateway_session.switch_auth(
                str(new_auth_path) if new_auth_path else None
            )
    elif gateway_session is not None:
        await gateway_session.switch_auth(None)


@router.get("", response_model=list[AccountResponse])
@router.get("/", response_model=list[AccountResponse])
async def list_accounts(
    account_service: AccountService = Depends(get_account_service),
) -> list[AccountResponse]:
    """列出所有账号。"""
    accounts = account_service.list_accounts()
    return [to_account_response(a) for a in accounts]


@router.get("/active", response_model=AccountResponse)
async def get_active_account(
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """获取当前活跃账号。"""
    account = account_service.get_active_account()
    if account is None:
        raise HTTPException(status_code=404, detail="没有活跃账号")
    return to_account_response(account)


@router.post("/{account_id}/activate", response_model=AccountResponse)
async def activate_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """切换到指定账号。"""
    gateway_session = runtime_state.client.session if runtime_state.client else None

    if gateway_session is None:
        raise HTTPException(status_code=503, detail="服务未就绪")

    account = await account_service.activate_account(account_id, gateway_session)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在或切换失败")
    if runtime_state.rotator:
        runtime_state.rotator.add_account(account.id)
        runtime_state.rotator.clear_cooldown(account.id)
    model_discovery.invalidate_cache()
    log.info("激活账号: id=%s, name=%s", account.id, account.name)
    return to_account_response(account)


@router.post("/{account_id}/detect-email", response_model=AccountResponse)
async def detect_account_email(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """自动获取并更新指定账号的真实邮箱与订阅等级。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    target_auth = account_service.get_account_auth_path(account_id)
    email: str | None = None
    detected_tier: str | None = None

    if target_auth:
        try:
            cookie_dict = load_cookies_from_auth_file(target_auth)
            if cookie_dict:
                email = await probe_account_email(
                    cookie_dict, auth_user=acc.auth_user or "0"
                )
                http_tier = await probe_account_benefit_tier(
                    cookie_dict, auth_user=acc.auth_user or "0", default=None
                )
                if http_tier:
                    detected_tier = (
                        "Ultra_20X"
                        if acc.tier == "Ultra_20X" and http_tier == "Ultra"
                        else http_tier
                    )
        except Exception as e:
            log.debug("探测账号 %s 邮箱/等级失败: %s", account_id, e)
    if email:
        account_service.update_account_email(account_id, email)
        log.info("更新账号邮箱: id=%s, email=%s", account_id, mask_email(email))

    if detected_tier:
        account_service.update_account_tier(
            account_id, detected_tier, checked_at=time.time()
        )
        _sync_active_session_tier(
            runtime_state, account_service, account_id, detected_tier
        )
        model_discovery.invalidate_cache()
        log.info("更新账号订阅等级: id=%s, tier=%s", account_id, detected_tier)
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/{account_id}/detect-tier", response_model=AccountResponse)
async def detect_account_tier(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """探测并更新指定账号的订阅权益等级 (Free / Pro / Ultra / Plus)。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")

    detected_tier: str | None = None
    target_auth = account_service.get_account_auth_path(account_id)
    if target_auth:
        try:
            cookie_dict = load_cookies_from_auth_file(target_auth)
            if cookie_dict:
                probed_tier = await probe_account_benefit_tier(
                    cookie_dict, auth_user=acc.auth_user or "0", default=None
                )
                if probed_tier:
                    detected_tier = (
                        "Ultra_20X"
                        if acc.tier == "Ultra_20X" and probed_tier == "Ultra"
                        else probed_tier
                    )
        except Exception as e:
            log.debug("探测账号 %s 订阅等级失败: %s", account_id, e)

    if detected_tier:
        account_service.update_account_tier(
            account_id, detected_tier, checked_at=time.time()
        )
        _sync_active_session_tier(
            runtime_state, account_service, account_id, detected_tier
        )
        model_discovery.invalidate_cache()
        log.info("更新账号订阅等级: id=%s, tier=%s", account_id, detected_tier)
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(acc)


@router.post("/refresh-tiers")
async def refresh_all_account_tiers(
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """批量重新探测所有账号的邮箱与订阅权益等级 (Free / Plus / Pro / Ultra)。"""
    from aistudio_api.application.background_tasks import auto_refresh_tiers

    summary = await auto_refresh_tiers(
        account_service._store,
        runtime_state.client,
        force=True,
    )
    accounts = [to_account_response(a) for a in account_service.list_accounts()]
    return {"ok": True, **summary, "accounts": accounts}


@router.put("/{account_id}/tier", response_model=AccountResponse)
async def update_account_tier_manual(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateTierRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> AccountResponse:
    """手动设置账号的订阅权益等级 (Free / Plus / Pro / Ultra / Ultra_20X)。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    clean_tier = normalize_benefit_tier(req.tier)
    account_service.update_account_tier(account_id, clean_tier, checked_at=time.time())
    _sync_active_session_tier(runtime_state, account_service, account_id, clean_tier)
    model_discovery.invalidate_cache()
    log.info("手动更新账号订阅等级: id=%s, tier=%s", account_id, clean_tier)
    updated = account_service.get_account(account_id)
    if not updated:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(updated)


@router.post("/{account_id}/rotate-cookies")
async def rotate_account_cookies(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, object]:
    """手动触发指定账号及其同源子账号的 Google Cookie 轮换续期。"""
    acc = account_service.get_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="账号不存在")
    gateway_session = runtime_state.client.session if runtime_state.client else None
    res = await account_service.rotate_account_cookies(account_id, gateway_session)
    ok = bool(res.get("ok"))
    if ok and runtime_state.rotator:
        runtime_state.rotator.clear_cooldown(account_id)
    return {
        "ok": ok,
        "account_id": account_id,
        "status": res.get("status", 0),
        "updated": res.get("updated", []),
        "skipped": res.get("skipped"),
        "error": res.get("error"),
    }


@router.delete("/{account_id}")
async def delete_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, bool]:
    """删除账号。"""
    active_account = account_service.get_active_account()
    is_active = active_account is not None and active_account.id == account_id

    success = account_service.delete_account(account_id)
    if not success:
        raise HTTPException(status_code=404, detail="账号不存在")

    if runtime_state.rotator:
        runtime_state.rotator.remove_account(account_id)
    if is_active:
        await _failover_active_account_after_delete(account_service, runtime_state)
    model_discovery.invalidate_cache()

    log.info("已删除账号: id=%s", account_id)
    return {"ok": True}


@router.delete("/group/{cookie_id}")
async def delete_cookie_group(
    cookie_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@:]+$"),
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> dict[str, int]:
    """按 Cookie 组批量删除该 Cookie 下的所有子账号。"""
    active_account = account_service.get_active_account()
    active_id = active_account.id if active_account is not None else None
    active_deleted = False

    accounts = account_service.list_accounts()
    deleted_count = 0
    rotator = runtime_state.rotator
    for a in accounts:
        acc_cid = getattr(a, "cookie_id", None) or (
            f"cookie_{a.created_at[:16]}"
            if getattr(a, "created_at", None)
            else f"cookie_{a.id}"
        )
        if acc_cid == cookie_id:
            if a.id == active_id:
                active_deleted = True
            if account_service.delete_account(a.id):
                deleted_count += 1
                if rotator:
                    rotator.remove_account(a.id)
                log.info("已删除子账号: cookie_id=%s, id=%s", cookie_id, a.id)

    if active_deleted:
        await _failover_active_account_after_delete(account_service, runtime_state)
    if deleted_count > 0:
        model_discovery.invalidate_cache()

    return {"deleted": deleted_count}


@router.put("/{account_id}", response_model=AccountResponse)
async def update_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateAccountRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号名称。"""
    account = account_service.update_account(account_id, req.name)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号名称已更新: id=%s, name=%s", account.id, req.name)
    return to_account_response(account)


@router.post("/{account_id}/toggle", response_model=AccountResponse)
async def toggle_account(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: ToggleAccountRequest = Body(default_factory=ToggleAccountRequest),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """切换单个账号的使能状态 (Enabled/Disabled)。"""
    active_before = account_service.get_active_account()
    was_active = active_before is not None and active_before.id == account_id
    account = account_service.toggle_account_enabled(account_id, req.enabled)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")

    # 如果刚好关闭了当前活跃账号，顺延切到下一个可用账号
    if was_active and not account.enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=account_id)
    log.info("账号状态已切换: id=%s, enabled=%s", account.id, account.enabled)
    return to_account_response(account)


@router.put("/{account_id}/group", response_model=AccountResponse)
async def update_account_group(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateGroupRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号所属业务分组。"""
    account = account_service.update_account_group(account_id, req.group)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    log.info("账号分组已更新: id=%s, group=%s", account.id, account.group)
    return to_account_response(account)


@router.put("/{account_id}/notes", response_model=AccountResponse)
async def update_account_notes(
    account_id: str = FastApiPath(..., pattern=r"^[a-zA-Z0-9_\-\.@]+$"),
    req: UpdateNotesRequest = Body(...),
    account_service: AccountService = Depends(get_account_service),
) -> AccountResponse:
    """更新账号备注。"""
    account = account_service.update_account_notes(account_id, req.notes)
    if account is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    return to_account_response(account)


@router.get("/groups/list", response_model=list[str])
async def list_groups(
    account_service: AccountService = Depends(get_account_service),
) -> list[str]:
    """列出当前存在的所有分组名称。"""
    return account_service.list_groups()


@router.post("/groups/{group_name}/toggle")
async def batch_toggle_group(
    group_name: str,
    enabled: bool = Body(..., embed=True),
    account_service: AccountService = Depends(get_account_service),
) -> dict[str, object]:
    """按分组批量启用或停用账号。"""
    active_before = account_service.get_active_account()
    updated = account_service.batch_toggle_group(group_name, enabled)
    if active_before and active_before.group == group_name and not enabled:
        from aistudio_api.application.account_orchestrator import try_switch_account

        await try_switch_account(failed_account_id=active_before.id)
    return {"ok": True, "count": len(updated), "group": group_name, "enabled": enabled}


@router.post("/import-cookies", response_model=ImportCookiesResponse)
async def import_cookies(
    req: ImportCookiesRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportCookiesResponse:
    """从 Cookie 导入账号（支持 JSON 数组、Netscape、KV 或 JSON 对象）。"""
    try:
        res = await import_single_cookies(
            account_service=account_service,
            runtime_state=runtime_state,
            cookies=req.cookies,
            name=req.name,
            email=req.email,
            account_id=req.account_id,
            auth_user=req.auth_user,
            tier=req.tier,
            probe_email=probe_account_email,
            probe_tier=probe_account_benefit_tier,
        )
    except AccountImportError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    return ImportCookiesResponse(
        account_id=res.account_id,
        name=res.name,
        cookie_count=res.cookie_count,
        auth_user=res.auth_user,
        tier=res.tier,
    )


@router.post("/probe-import", response_model=ProbeAndImportResponse)
async def probe_and_import(
    req: ProbeAndImportRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ProbeAndImportResponse:
    """探测 Cookie 中的多个已登录账号并批量导入。"""
    try:
        metas = await probe_and_import_accounts(
            account_service=account_service,
            runtime_state=runtime_state,
            cookies=req.cookies,
            name_prefix=req.name_prefix,
        )
    except AccountImportError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    imported_accounts = [to_account_response(account) for account in metas]
    return ProbeAndImportResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )


@router.post("/import-bundle", response_model=ImportBundleResponse)
async def import_bundle(
    req: ImportBundleRequest,
    account_service: AccountService = Depends(get_account_service),
    runtime_state: RuntimeState = Depends(get_runtime_state),
) -> ImportBundleResponse:
    """批量导入多个账号的凭据 Bundle（支持传入 JSON 文本、直接解析列表或服务器本地文件路径）。"""
    account_items = (
        [
            {
                "name": a.name or "Google Account",
                "email": a.email,
                "cookies": a.cookies,
                "auth_user": a.auth_user or "0",
                "tier": a.tier,
            }
            for a in req.accounts
        ]
        if req.accounts
        else None
    )
    try:
        metas = await import_bundle_accounts(
            account_service=account_service,
            runtime_state=runtime_state,
            accounts=account_items,
            content=req.content,
            file_path=req.file_path,
            probe_email=probe_account_email,
            probe_tier=probe_account_benefit_tier,
        )
    except AccountImportError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail) from e
    imported_accounts = [to_account_response(account) for account in metas]
    return ImportBundleResponse(
        imported_count=len(imported_accounts),
        accounts=imported_accounts,
    )
