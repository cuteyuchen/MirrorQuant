from __future__ import annotations

from app.core.time_util import to_utc_iso

import asyncio
from decimal import Decimal
import json
import logging
import math
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_current_user, owner_filter, record_audit, require_owner_or_admin
from app.api.exposure import require_account_flat, require_account_soft_deletable
from app.core.database import get_db
from app.core.security import CredentialVault
from app.core.secret_mask import mask_sensitive_payload, redact_error_urls, redact_proxy_userinfo
from app.models.domain import CopyBinding, ProxyNode, TradingAccount, User, utcnow
from app.schemas.api import AccountCreate, AccountPositionAction, AccountPositionProtection, AccountUpdate
from app.services.account_detail.sync import sync_account_detail
from app.services.adapters.base import BaseExchangeAdapter, ExchangePosition, OrderRejected, safe_decimal
from app.services.adapters.factory import create_exchange_adapter, invalidate_account_adapter
from app.services.positions import with_current_price
from app.services.engine.orchestrator import orchestrator
from app.services.engine.serialization import serialized_execution
from app.services.engine.equity import account_equity_display, account_usdt_day_start, account_usdt_hwm, persist_equity, risk_state
from app.services.proxy.manager import ProxyEgressError, ProxyManager

router = APIRouter(prefix="/api/accounts", tags=["accounts"])
logger = logging.getLogger(__name__)


def _account_out(a: TradingAccount) -> dict:
    positions = []
    if a.positions_json:
        try:
            positions = [with_current_price(p, a.exchange) for p in json.loads(a.positions_json)
                         if isinstance(p, dict)]
        except Exception:
            pass
    return {
        "id": a.id,
        "ownerUserId": a.owner_user_id,
        "name": a.name,
        "exchange": a.exchange,
        "environment": a.environment,
        "apiKeyMasked": a.api_key_masked,
        "proxyId": a.proxy_id,
        "isEnabled": a.is_enabled,
        "marginMode": a.margin_mode,
        "positionMode": a.position_mode,
        **{key: round(value, 2) for key, value in account_equity_display(a).items()},
        "hwmEquity": round(account_usdt_hwm(a), 2),
        "riskEquityLegacyUnverified": bool(risk_state(a).get("legacy_unverified")),
        "dayStartEquity": round(account_usdt_day_start(a), 2),
        "clockOffsetMs": int(getattr(a, "clock_offset_ms", 0) or 0),
        "totalNotional": round(a.total_notional, 2),
        "unrealizedPnl": round(a.unrealized_pnl, 2),
        "positions": mask_sensitive_payload(positions),
        "lastSyncAt": to_utc_iso(a.last_sync_at),
        "lastError": redact_error_urls(a.last_error) if a.last_error else None,
        "status": a.status,
    }


@router.get("")
async def list_accounts(db: AsyncSession = Depends(get_db), _user: User = Depends(get_current_user)):
    rows = list((await db.scalars(select(TradingAccount).where(
        TradingAccount.deleted_at.is_(None),
        owner_filter(_user, TradingAccount.owner_user_id)).order_by(TradingAccount.id))).all())
    return {"items": [_account_out(a) for a in rows]}


async def _get_owned_account(db: AsyncSession, account_id: int, user: User) -> TradingAccount:
    """Fetch a live account the caller may touch; deleted rows are invisible."""
    acct = await db.get(TradingAccount, account_id)
    if not acct or acct.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Account not found")
    require_owner_or_admin(user, acct.owner_user_id)
    return acct


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_account(
    payload: AccountCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if payload.exchange in ("okx", "bitget") and not (payload.passphrase or "").strip():
        raise HTTPException(
            status_code=400,
            detail=f"{payload.exchange.upper()} accounts require an API passphrase",
        )

    vault = CredentialVault()
    creds = {
        "api_key": payload.api_key.strip(),
        "secret_key": payload.secret_key.strip(),
        "passphrase": (payload.passphrase or "").strip(),
    }
    encrypted = vault.encrypt_dict(creds)
    acct = TradingAccount(
        owner_user_id=current_user.id,
        name=payload.name.strip(),
        exchange=payload.exchange,
        environment=payload.environment,
        encrypted_credentials=encrypted,
        api_key_masked=vault.mask_secret(creds["api_key"]),
        proxy_id=payload.proxy_id,
        is_enabled=payload.is_enabled,
        margin_mode=payload.margin_mode,
        position_mode=payload.position_mode,
    )
    db.add(acct)
    await db.flush()
    await record_audit(
        db,
        "CREATE_ACCOUNT",
        "account",
        str(acct.id),
        f"Created {acct.exchange} ({acct.environment}) account {acct.name}",
        current_user,
        request,
    )
    await db.commit()
    await db.refresh(acct)
    return {"item": _account_out(acct)}


@router.put("/{account_id}")
@serialized_execution
async def update_account(
    account_id: int,
    payload: AccountUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    acct = await _get_owned_account(db, account_id, current_user)

    vault = CredentialVault()
    data = payload.model_dump(exclude_unset=True)
    identity_fields = {"environment", "api_key", "secret_key", "passphrase", "margin_mode", "position_mode"}
    if any(field in {"api_key", "secret_key", "passphrase"} or getattr(acct, field) != data[field]
           for field in identity_fields.intersection(data)):
        if acct.is_enabled:
            raise HTTPException(status_code=409, detail="Disable the account and drain exposure before changing account identity or mode")
        await require_account_flat(db, acct)
    if any(k in data and data[k] for k in ("api_key", "secret_key", "passphrase")):
        current_creds = vault.decrypt_dict(acct.encrypted_credentials)
        if data.get("api_key"):
            current_creds["api_key"] = data["api_key"].strip()
            acct.api_key_masked = vault.mask_secret(current_creds["api_key"])
        if data.get("secret_key"):
            current_creds["secret_key"] = data["secret_key"].strip()
        if data.get("passphrase") is not None:
            current_creds["passphrase"] = data["passphrase"].strip()
        acct.encrypted_credentials = vault.encrypt_dict(current_creds)

    for field in ("name", "environment", "proxy_id", "is_enabled", "margin_mode", "position_mode"):
        if field in data:
            setattr(acct, field, data[field])

    await record_audit(db, "UPDATE_ACCOUNT", "account", str(acct.id), f"Updated account {acct.name}", current_user, request)
    await db.commit()
    # 配置提交后再失效，不能在失败的更新中丢掉有效连接。
    if identity_fields.intersection(data) or "proxy_id" in data:
        await invalidate_account_adapter(acct.id)
    await db.refresh(acct)
    return {"item": _account_out(acct)}


@router.delete("/{account_id}")
@serialized_execution
async def delete_account(
    account_id: int,
    request: Request,
    auto_disable: bool = Query(default=False),
    force: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    acct = await _get_owned_account(db, account_id, current_user)
    if acct.is_enabled and not auto_disable:
        raise HTTPException(status_code=409, detail="Disable the account and drain exposure before deletion")
    bindings = await require_account_soft_deletable(db, acct, auto_disable=auto_disable, force=force)
    name = acct.name
    # Logical delete: stamp deleted_at instead of removing the row, so the audit
    # ledger (intents, executions, allocations) stays queryable. Clear encrypted
    # credentials and proxy reference so deleted accounts never retain secrets
    # or block proxy deletion.
    now = utcnow()
    acct.is_enabled = False
    acct.proxy_id = None
    acct.encrypted_credentials = ""
    acct.deleted_at = now
    for binding in bindings:
        binding.is_enabled = False
        binding.deleted_at = now
    await record_audit(
        db,
        "DELETE_ACCOUNT",
        "account",
        str(account_id),
        f"Soft-deleted account {name}" + (" (forced)" if force else ""),
        current_user,
        request,
    )
    await db.commit()
    await invalidate_account_adapter(account_id)
    return {"ok": True}


@router.post("/{account_id}/test")
async def test_account_connectivity(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    acct = await _get_owned_account(db, account_id, _user)

    vault = CredentialVault()
    creds = vault.decrypt_dict(acct.encrypted_credentials)
    proxies = list((await db.scalars(select(ProxyNode).order_by(ProxyNode.priority))).all())
    try:
        proxy_url = ProxyManager.select_proxy_url(proxies, acct.proxy_id, exchange=acct.exchange)
    except ProxyEgressError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    adapter = create_exchange_adapter(
        account_id=acct.id,  # 同一账户复用已校准的适配器与连接。
        exchange=acct.exchange,
        credentials=creds,
        environment=acct.environment,
        proxy_url=proxy_url,
        margin_mode=acct.margin_mode,
        position_mode=acct.position_mode,
    )
    try:
        res = await adapter.test_connection()
        acct.status = "connected"
        acct.last_error = None
        equity = res.get("usdtEquity", 0.0)
        available = (res.get("assetBalances") or {}).get("USDT", {}).get("available", res.get("availEquity", 0.0))
        usdc_equity = res.get("usdcEquity", 0.0)
        for value in (equity, available, usdc_equity):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError("Invalid native-asset display balance")
        res = {**res, "totalEquity": equity}
        await persist_equity(db, acct, display={"usdtEquity": equity,
            "availEquity": available, "usdcEquity": usdc_equity})
        await db.commit()
        return mask_sensitive_payload(res)
    except Exception as exc:
        acct.status = "error"
        acct.last_error = redact_proxy_userinfo(str(exc))[:480]
        await db.commit()
        return {"ok": False, "error": redact_error_urls(str(exc))}


@router.post("/{account_id}/sync")
async def sync_account_now(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(get_current_user),
):
    acct = await _get_owned_account(db, account_id, _user)
    res = await orchestrator.sync_account(db, acct)
    await db.refresh(acct)
    return mask_sensitive_payload({"item": _account_out(acct), **res})


async def _position_action_account(db: AsyncSession, account_id: int, user: User) -> TradingAccount:
    account = await db.scalar(select(TradingAccount).where(
        TradingAccount.id == account_id,
        TradingAccount.owner_user_id == user.id,
        TradingAccount.deleted_at.is_(None),
    ))
    if account is None:
        raise HTTPException(404, "Account not found")
    return account


async def _live_action_position(
    adapter: BaseExchangeAdapter, target: AccountPositionAction,
) -> tuple[ExchangePosition, Decimal]:
    try:
        positions = await adapter.get_live_positions()
    except Exception as exc:
        raise HTTPException(502, "Unable to read live positions") from exc
    matches = []
    for position in positions:
        if position.inst_id != target.inst_id:
            continue
        quantity = safe_decimal(position.pos)
        if not quantity:
            continue
        side = position.pos_side.lower()
        if side in ("net", "both"):
            side = "long" if quantity > 0 else "short"
        if side == target.pos_side:
            matches.append((position, quantity.copy_abs()))
    if not matches:
        raise HTTPException(404, "Open position not found")
    if len(matches) != 1:
        raise HTTPException(409, "Multiple live positions match; no order was submitted")
    return matches[0]


async def _position_action_adapter(db: AsyncSession, account: TradingAccount) -> BaseExchangeAdapter:
    try:
        return await orchestrator.account_adapter(db, account)
    except Exception as exc:
        raise HTTPException(502, "Unable to read live positions") from exc


async def _refresh_after_position_action(db: AsyncSession, account: TradingAccount) -> bool:
    account_id = account.id
    try:
        async with asyncio.timeout(5):
            summary = await orchestrator.sync_account(db, account)
            detail = await sync_account_detail(None, account_id, datasets=("open_orders",))
            return summary.get("ok") is True and detail.get("results", {}).get("open_orders", {}).get("status") == "ok"
    except Exception as exc:
        await db.rollback()
        logger.warning("Post-action refresh failed for account %s (%s)", account_id, type(exc).__name__)
        return False


@router.post("/{account_id}/positions/close")
@serialized_execution
async def close_position(
    account_id: int,
    payload: AccountPositionAction,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    account = await _position_action_account(db, account_id, current_user)
    adapter = await _position_action_adapter(db, account)
    position, quantity = await _live_action_position(adapter, payload)
    side = "sell" if payload.pos_side == "long" else "buy"
    size = format(quantity, "f")
    client_order_id = f"mqm{uuid4().hex[:29]}"
    try:
        order = await adapter.place_order(
            inst_id=position.inst_id, side=side, pos_side=payload.pos_side,
            ord_type="market", sz=size, cl_ord_id=client_order_id, reduce_only=True,
            td_mode=position.mgn_mode or account.margin_mode,
        )
    except OrderRejected as exc:
        raise HTTPException(409, "Exchange rejected the close order") from exc
    except Exception as exc:
        raise HTTPException(502, "Close order status is unknown; verify at the exchange before retrying") from exc

    await record_audit(db, "CLOSE_ACCOUNT_POSITION", "account", str(account_id), json.dumps({
        "instId": position.inst_id, "posSide": payload.pos_side, "quantity": size,
        "orderId": order.ord_id, "clientOrderId": client_order_id, "state": order.state,
    }), current_user, request)
    await db.commit()
    refreshed = await _refresh_after_position_action(db, account)
    if not order.ord_id:
        raise HTTPException(502, "Close order status is unknown; verify at the exchange before retrying")
    if order.state.lower() in ("canceled", "cancelled", "rejected", "expired", "expired_in_match") and not order.fill_sz:
        raise HTTPException(409, "Exchange reported the close order ended without a fill")
    return {"ok": True, "orderId": order.ord_id, "refreshed": refreshed}


@router.post("/{account_id}/positions/tp-sl")
@serialized_execution
async def set_position_tp_sl(
    account_id: int,
    payload: AccountPositionProtection,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    account = await _position_action_account(db, account_id, current_user)
    if payload.tp_px is None and payload.sl_px is None:
        raise HTTPException(422, "Enter a take-profit and/or stop-loss price")
    adapter = await _position_action_adapter(db, account)
    place_tp_sl = getattr(adapter, "place_tp_sl", None)
    if not callable(place_tp_sl) or getattr(place_tp_sl, "__func__", None) is BaseExchangeAdapter.place_tp_sl:
        raise HTTPException(501, "This exchange adapter does not support TP/SL")
    position, quantity = await _live_action_position(adapter, payload)
    reference = safe_decimal(position.cur_px)
    if reference is None or reference <= 0:
        reference = safe_decimal(position.avg_px)
    if reference is None or reference <= 0:
        raise HTTPException(409, "No live reference price is available for TP/SL validation")
    is_long = payload.pos_side == "long"
    if ((payload.tp_px is not None and not (payload.tp_px > reference if is_long else payload.tp_px < reference))
            or (payload.sl_px is not None and not (payload.sl_px < reference if is_long else payload.sl_px > reference))):
        raise HTTPException(422, "TP/SL prices are on the wrong side of the live reference price")

    tp_price = format(payload.tp_px, "f") if payload.tp_px is not None else None
    sl_price = format(payload.sl_px, "f") if payload.sl_px is not None else None
    try:
        result = await place_tp_sl(
            inst_id=position.inst_id, pos_side=payload.pos_side, sz=format(quantity, "f"),
            tp_px=tp_price, sl_px=sl_price, td_mode=position.mgn_mode or account.margin_mode,
        )
    except NotImplementedError as exc:
        raise HTTPException(501, "This exchange adapter does not support TP/SL") from exc
    except Exception as exc:
        raise HTTPException(502, "TP/SL could not be confirmed; verify open orders before retrying") from exc
    if result.get("unsupported"):
        raise HTTPException(501, "This exchange adapter does not support TP/SL")
    if result.get("ok") is not True:
        raise HTTPException(502, "TP/SL could not be confirmed; verify open orders before retrying")

    await record_audit(db, "SET_ACCOUNT_POSITION_TP_SL", "account", str(account_id), json.dumps({
        "instId": position.inst_id, "posSide": payload.pos_side, "tpPx": tp_price, "slPx": sl_price,
        "tpOrderId": result.get("tpOrderId"), "slOrderId": result.get("slOrderId"),
    }), current_user, request)
    await db.commit()
    return {"ok": True, "refreshed": await _refresh_after_position_action(db, account)}
