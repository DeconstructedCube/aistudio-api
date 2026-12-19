"""账号 Cookie / Bundle 导入校验、探测与保存服务。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from aistudio_api.config import resolve_data_dir, settings
from aistudio_api.infrastructure.account.account_models import AccountMeta
from aistudio_api.infrastructure.account.account_prober import (
    probe_account_benefit_tier,
    probe_account_email,
)
from aistudio_api.infrastructure.account.benefit_tier import normalize_benefit_tier
from aistudio_api.infrastructure.account.cookie_codec import parse_cookie_string
from aistudio_api.infrastructure.gateway.model_discovery import model_discovery
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.application.account_service import AccountService

log = get_logger("accounts")

ProbeEmailFn = Callable[..., Awaitable[str | None]]
ProbeTierFn = Callable[..., Awaitable[str | None]]


class AccountImportError(Exception):
    """账号导入校验或读取失败异常（携带建议 HTTP 状态码）。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class SingleCookieImportResult:
    account_id: str
    name: str
    cookie_count: int
    auth_user: str = "0"
    tier: str = "Free"


def _resolve_allowed_bundle_roots() -> list[Path]:
    roots: list[Path] = [
        resolve_data_dir(),
        Path(settings.data_dir).resolve(),
        Path.cwd().resolve(),
    ]
    extra = os.getenv("AISTUDIO_IMPORT_ALLOWED_DIRS", "")
    for raw in extra.split(os.pathsep):
        cleaned = raw.strip()
        if cleaned:
            roots.append(Path(cleaned).expanduser().resolve())
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return unique


def _extract_bundle_items(
    raw_data: object, raw_text_source: str
) -> list[dict[str, object]]:
    extracted: list[dict[str, object]] = []
    if isinstance(raw_data, list):
        if raw_data and isinstance(raw_data[0], dict) and "cookies" in raw_data[0]:
            for item in raw_data:
                if isinstance(item, dict) and item.get("cookies"):
                    extracted.append(item)
        elif (
            raw_data
            and isinstance(raw_data[0], dict)
            and "name" in raw_data[0]
            and "value" in raw_data[0]
        ):
            # 支持直接上传 Cookie-Editor 导出的单个 Cookie JSON 数组文件
            extracted.append(
                {
                    "name": "Google Account",
                    "cookies": raw_text_source,
                    "auth_user": "0",
                }
            )
    elif isinstance(raw_data, dict):
        raw_list = raw_data.get("accounts") or raw_data.get("profiles")
        if isinstance(raw_list, list):
            for item in raw_list:
                if isinstance(item, dict) and item.get("cookies"):
                    extracted.append(item)
        elif raw_data.get("cookies") is not None:
            raw_c = raw_data["cookies"]
            extracted.append(
                {
                    "name": raw_data.get("name") or "Google Account",
                    "email": raw_data.get("email"),
                    "cookies": raw_c if isinstance(raw_c, str) else json.dumps(raw_c),
                    "auth_user": str(
                        raw_data.get("auth_user") or raw_data.get("authUser") or "0"
                    ),
                    "tier": raw_data.get("tier") or raw_data.get("g1Tier"),
                }
            )
    return extracted


def _read_bundle_file_sync(raw_fpath: str) -> tuple[object, str]:
    fpath = Path(raw_fpath).expanduser().resolve()
    if fpath.suffix.lower() != ".json":
        raise AccountImportError(400, "仅支持导入 .json 格式的凭据文件")
    allowed_roots = _resolve_allowed_bundle_roots()
    if not any(fpath.is_relative_to(root) for root in allowed_roots):
        raise AccountImportError(
            403,
            "仅允许读取允许目录（data / 当前工作目录）内的 .json 凭据文件",
        )
    if not fpath.is_file():
        raise AccountImportError(404, "指定的凭据文件不存在")
    try:
        if fpath.stat().st_size > 16 * 1024 * 1024:
            raise AccountImportError(400, "凭据文件大小超出 16MB 限制")
        raw_text = fpath.read_text(encoding="utf-8")
        raw_data = json.loads(raw_text)
    except AccountImportError:
        raise
    except Exception as e:
        raise AccountImportError(400, f"读取或解析文件失败: {e}") from e
    return raw_data, raw_text


async def _load_bundle_items(
    *,
    accounts: Sequence[dict[str, object]] | None,
    content: str | None,
    file_path: str | None,
) -> list[dict[str, object]]:
    items_to_import: list[dict[str, object]] = []
    if accounts:
        items_to_import.extend(accounts)
    elif content:
        try:
            raw_data = json.loads(content)
        except Exception as e:
            raise AccountImportError(400, f"JSON 内容解析失败: {e}") from e
        items_to_import.extend(_extract_bundle_items(raw_data, content))
    elif file_path:
        raw_data, raw_text = await asyncio.to_thread(
            _read_bundle_file_sync, file_path.strip()
        )
        items_to_import.extend(_extract_bundle_items(raw_data, raw_text))
    else:
        raise AccountImportError(
            400,
            "请提供 accounts 列表、content JSON 文本或 file_path 本地文件路径",
        )

    if not items_to_import:
        raise AccountImportError(400, "未解析到任何包含有效 cookies 的账号条目")
    return items_to_import


async def _probe_missing_account_meta(
    storage_state: dict[str, object],
    *,
    auth_user: str,
    email: str | None,
    tier: str | None,
    probe_email: ProbeEmailFn,
    probe_tier: ProbeTierFn,
) -> tuple[str | None, str | None, float | None]:
    detected_email = email
    detected_tier = tier
    tier_checked_at: float | None = None
    if not detected_email or detected_tier is None:
        raw_cookies_list = storage_state.get("cookies")
        if isinstance(raw_cookies_list, list):
            cookie_dict = {
                str(c.get("name") or ""): str(c.get("value") or "")
                for c in raw_cookies_list
                if isinstance(c, dict) and c.get("name")
            }
            if cookie_dict:
                if not detected_email:
                    with contextlib.suppress(Exception):
                        detected_email = await probe_email(
                            cookie_dict, auth_user=auth_user
                        )
                if detected_tier is None:
                    with contextlib.suppress(Exception):
                        probed = await probe_tier(
                            cookie_dict, auth_user=auth_user, default=None
                        )
                        if probed:
                            detected_tier = probed
                            tier_checked_at = time.time()
    return detected_email, detected_tier, tier_checked_at


async def import_bundle_accounts(
    *,
    account_service: AccountService,
    runtime_state: object,
    accounts: Sequence[dict[str, object]] | None = None,
    content: str | None = None,
    file_path: str | None = None,
    probe_email: ProbeEmailFn = probe_account_email,
    probe_tier: ProbeTierFn = probe_account_benefit_tier,
) -> list[AccountMeta]:
    """校验、探测并批量导入多个账号凭据 Bundle。"""
    items_to_import = await _load_bundle_items(
        accounts=accounts, content=content, file_path=file_path
    )

    had_active_account = account_service.get_active_account() is not None
    imported_accounts: list[AccountMeta] = []
    rotator = getattr(runtime_state, "rotator", None)
    for idx, item in enumerate(items_to_import):
        raw_cookie_str = str(item.get("cookies") or "")
        if not raw_cookie_str:
            continue
        storage_state = parse_cookie_string(raw_cookie_str)
        if not storage_state.get("cookies"):
            continue

        acc_name = str(item.get("name") or f"Account {idx + 1}")
        acc_email = str(item["email"]) if item.get("email") else None
        acc_auth_user = str(item.get("auth_user") or item.get("authUser") or "0")
        raw_item_tier = item.get("tier") or item.get("g1Tier")
        acc_tier: str | None = (
            normalize_benefit_tier(str(raw_item_tier)) if raw_item_tier else None
        )
        acc_email, acc_tier, acc_tier_checked_at = await _probe_missing_account_meta(
            storage_state,
            auth_user=acc_auth_user,
            email=acc_email,
            tier=acc_tier,
            probe_email=probe_email,
            probe_tier=probe_tier,
        )
        cid = f"cookie_{secrets.token_hex(4)}"

        account = account_service.save_account_from_cookies(
            name=acc_name,
            email=acc_email,
            storage_state=storage_state,
            auth_user=acc_auth_user,
            cookie_id=cid,
            tier=acc_tier,
            tier_checked_at=acc_tier_checked_at,
        )
        if rotator:
            rotator.add_account(account.id)
            rotator.clear_cooldown(account.id)
        imported_accounts.append(account)

    active_account = account_service.get_active_account()
    imported_ids = {account.id for account in imported_accounts}
    reload_id = (
        imported_accounts[0].id
        if not had_active_account and imported_accounts
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None:
        account_service.set_active_account(reload_id)
        client_obj = getattr(runtime_state, "client", None)
        if client_obj is not None and client_obj.session is not None:
            await account_service.activate_account(reload_id, client_obj.session)
    model_discovery.invalidate_cache()
    log.info("批量导入完成: 导入账号数=%d", len(imported_accounts))
    return imported_accounts


async def import_single_cookies(
    *,
    account_service: AccountService,
    runtime_state: object,
    cookies: str,
    name: str | None = None,
    email: str | None = None,
    account_id: str | None = None,
    auth_user: str = "0",
    tier: str | None = None,
    probe_email: ProbeEmailFn = probe_account_email,
    probe_tier: ProbeTierFn = probe_account_benefit_tier,
) -> SingleCookieImportResult:
    """从 Cookie 文本导入单个账号（若检测到多账号 Bundle JSON 则自动转批量导入）。"""
    effective_auth_user = auth_user
    effective_tier = tier
    effective_email = email
    raw_text = cookies.strip()
    if raw_text.startswith(("{", "[")):
        with contextlib.suppress(Exception):
            parsed_json = json.loads(raw_text)
            bundle_list: list[object] | None = None
            if (
                isinstance(parsed_json, dict)
                and "accounts" in parsed_json
                and isinstance(parsed_json["accounts"], list)
            ):
                bundle_list = parsed_json["accounts"]
            elif (
                isinstance(parsed_json, list)
                and len(parsed_json) > 0
                and isinstance(parsed_json[0], dict)
                and "cookies" in parsed_json[0]
            ):
                bundle_list = parsed_json

            if bundle_list:
                normalized_items: list[dict[str, object]] = [
                    {
                        "name": str(a.get("name") or "Google Account"),
                        "email": a.get("email")
                        if isinstance(a.get("email"), str)
                        else None,
                        "cookies": str(a.get("cookies") or ""),
                        "auth_user": str(
                            a.get("auth_user") or a.get("authUser") or "0"
                        ),
                        "tier": (
                            normalize_benefit_tier(
                                str(a.get("tier") or a.get("g1Tier"))
                            )
                            if (a.get("tier") or a.get("g1Tier"))
                            else None
                        ),
                    }
                    for a in bundle_list
                    if isinstance(a, dict) and a.get("cookies")
                ]
                imported = await import_bundle_accounts(
                    account_service=account_service,
                    runtime_state=runtime_state,
                    accounts=normalized_items,
                    probe_email=probe_email,
                    probe_tier=probe_tier,
                )
                first_id = imported[0].id if imported else "bundle"
                return SingleCookieImportResult(
                    account_id=first_id,
                    name=f"已成功批量导入 {len(imported)} 个账号",
                    cookie_count=len(imported),
                    auth_user="0",
                )

            if isinstance(parsed_json, dict):
                if "authUser" in parsed_json and effective_auth_user == "0":
                    effective_auth_user = str(parsed_json["authUser"])
                raw_json_tier = parsed_json.get("tier") or parsed_json.get("g1Tier")
                if raw_json_tier and not effective_tier:
                    effective_tier = normalize_benefit_tier(str(raw_json_tier))
                if "email" in parsed_json and not effective_email:
                    effective_email = str(parsed_json["email"])

    had_active_account = account_service.get_active_account() is not None
    storage_state = parse_cookie_string(cookies)
    raw_cookies = storage_state.get("cookies")
    cookie_list: list[dict[str, object]] = (
        raw_cookies if isinstance(raw_cookies, list) else []
    )
    cookie_count = len(cookie_list)

    if cookie_count == 0:
        raise AccountImportError(400, "未解析到有效 cookie")

    acc_name = name or (
        f"Google Account (u/{effective_auth_user})"
        if effective_auth_user != "0"
        else "导入的账号"
    )

    cid = f"cookie_{secrets.token_hex(4)}"
    init_tier = normalize_benefit_tier(effective_tier) if effective_tier else None
    detected_email, detected_tier, tier_checked_at = await _probe_missing_account_meta(
        storage_state,
        auth_user=effective_auth_user or "0",
        email=effective_email,
        tier=init_tier,
        probe_email=probe_email,
        probe_tier=probe_tier,
    )
    account = account_service.save_account_from_cookies(
        name=acc_name,
        email=detected_email,
        storage_state=storage_state,
        account_id=account_id,
        auth_user=effective_auth_user or "0",
        cookie_id=cid,
        tier=detected_tier,
        tier_checked_at=tier_checked_at,
    )
    rotator = getattr(runtime_state, "rotator", None)
    if rotator:
        rotator.add_account(account.id)
        rotator.clear_cooldown(account.id)
    client_obj = getattr(runtime_state, "client", None)
    gateway_session = client_obj.session if client_obj is not None else None
    active_acc = account_service.get_active_account()
    if gateway_session is not None and (
        not had_active_account or (active_acc and active_acc.id == account.id)
    ):
        await account_service.activate_account(account.id, gateway_session)
    model_discovery.invalidate_cache()
    return SingleCookieImportResult(
        account_id=account.id,
        name=account.name,
        cookie_count=cookie_count,
        auth_user=account.auth_user,
        tier=account.tier,
    )


async def probe_and_import_accounts(
    *,
    account_service: AccountService,
    runtime_state: object,
    cookies: str,
    name_prefix: str | None = None,
) -> list[AccountMeta]:
    """探测 Cookie 中的多个已登录账号并批量导入。"""
    from aistudio_api.infrastructure.account.account_prober import (
        probe_google_accounts_infinite,
    )
    from aistudio_api.infrastructure.account.cookie_codec import (
        parse_cookie_string as parse_cookies,
    )

    had_active_account = account_service.get_active_account() is not None
    probed = await probe_google_accounts_infinite(cookies)
    if not probed:
        raise AccountImportError(400, "未探测到有效已登录 Google 账号")

    storage_state = parse_cookies(cookies)
    prefix = name_prefix.strip() if name_prefix else "Google Account"
    cid = f"cookie_{secrets.token_hex(4)}"
    metas = account_service.batch_import_accounts(
        probed_list=probed,
        storage_state=storage_state,
        prefix=prefix,
        cookie_id=cid,
    )
    rotator = getattr(runtime_state, "rotator", None)
    if rotator:
        for meta in metas:
            rotator.add_account(meta.id)
            rotator.clear_cooldown(meta.id)

    client_obj = getattr(runtime_state, "client", None)
    active_account = account_service.get_active_account()
    imported_ids = {meta.id for meta in metas}
    reload_id = (
        metas[0].id
        if not had_active_account and metas
        else active_account.id
        if active_account is not None and active_account.id in imported_ids
        else None
    )
    if reload_id is not None and client_obj is not None:
        gateway_session = client_obj.session
        if gateway_session is not None:
            await account_service.activate_account(reload_id, gateway_session)
    model_discovery.invalidate_cache()
    log.info("Cookie 探活完成: 导入账号数=%d", len(metas))
    return metas
