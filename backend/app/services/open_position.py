"""Guarded MCP open-position channel.

This module is intentionally separate from ``position_actions``: the older
service remains reduce-only, while this service can submit one new market
position only after explicit authorization, live-state checks, daily stop-line
checks, and immediate TP/SL protection with readback verification.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import json
import logging
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import record_audit
from app.core.time_util import BEIJING_TZ
from app.models.domain import AuditLog, TradingAccount, User
from app.services.adapters.base import OrderRejected, get_collateral_balance, safe_decimal
from app.services.engine.equity import account_usdt_day_start, risk_state
from app.services.engine.orchestrator import orchestrator
from app.services.engine.serialization import execution_lock
from app.services.engine.sizer import quantize_down
from app.services.position_actions import (
    AdapterProvider,
    PositionActionError,
    RefreshHook,
    _adapter_for,
    _client_order_id,
    _decimal,
    _format_decimal,
    _instrument_spec,
    _is_protection_order,
    _position_side,
    _validate_write_confirmation,
    default_refresh_after_position_action,
    get_position_account,
)

logger = logging.getLogger(__name__)

OPEN_ACTION = "MCP_OPEN_ACCOUNT_POSITION"
DEFAULT_ALLOWED_ACCOUNT_IDS = frozenset({5, 7})
_TERMINAL_NO_FILL_STATES = {
    "canceled",
    "cancelled",
    "rejected",
    "expired",
    "expired_in_match",
}
_KNOWN_WRITE_ACTIONS = {
    "REDUCE_ACCOUNT_POSITION",
    "CLOSE_ACCOUNT_POSITION",
    "SET_ACCOUNT_POSITION_TP_SL",
    "MCP_REDUCE_ACCOUNT_POSITION",
    "MCP_CLOSE_ACCOUNT_POSITION",
    "MCP_SET_ACCOUNT_POSITION_TP_SL",
    "MCP_CANCEL_ACCOUNT_POSITION_TP_SL",
    OPEN_ACTION,
}
_KNOWN_WRITE_ACTIONS.update(f"{action}_REQUESTED" for action in list(_KNOWN_WRITE_ACTIONS))

SyncHook = Callable[[AsyncSession, TradingAccount], Awaitable[Any]]


async def _audit(
    db: AsyncSession,
    *,
    action: str,
    account_id: int,
    details: dict[str, Any],
    user: User,
) -> None:
    await record_audit(
        db,
        action,
        "account",
        str(account_id),
        json.dumps(details, ensure_ascii=False, separators=(",", ":"), default=str),
        user,
        None,
    )
    await db.commit()


async def _find_open_idempotency_state(
    db: AsyncSession,
    *,
    account_id: int,
    user: User,
    idempotency_key: str,
) -> tuple[Optional[dict[str, Any]], bool]:
    rows = list(
        (
            await db.scalars(
                select(AuditLog)
                .where(
                    AuditLog.resource_type == "account",
                    AuditLog.resource_id == str(account_id),
                    AuditLog.user_id == user.id,
                    AuditLog.details.contains(idempotency_key),
                )
                .order_by(AuditLog.id.desc())
                .limit(200)
            )
        ).all()
    )
    requested = False
    for row in rows:
        try:
            details = json.loads(row.details or "{}")
        except (TypeError, ValueError):
            continue
        if details.get("idempotencyKey") != idempotency_key:
            continue
        if row.action == OPEN_ACTION:
            result = details.get("result")
            if isinstance(result, dict):
                return result, False
            return {"ok": details.get("status") == "submitted", "status": details.get("status")}, False
        if row.action == f"{OPEN_ACTION}_REQUESTED":
            requested = True
            continue
        if row.action in _KNOWN_WRITE_ACTIONS:
            return {"ok": False, "status": "key_reused"}, False
    return None, requested


def _raise_for_open_replay(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("ok") is True:
        replay = dict(result)
        replay["idempotentReplay"] = True
        return replay
    status = str(result.get("status") or "")
    if status == "key_reused":
        raise PositionActionError(409, "idempotencyKey was already used for a different position write")
    if status == "rejected":
        raise PositionActionError(409, "Exchange rejected the open order")
    if status == "ended_without_fill":
        raise PositionActionError(409, "Exchange reported the open order ended without a fill")
    if status == "protection_failed_closed":
        raise PositionActionError(502, "TP/SL protection failed; new position was closed reduce-only")
    if status == "protection_failed_close_failed":
        raise PositionActionError(502, "TP/SL protection failed and emergency reduce-only close failed")
    raise PositionActionError(
        409,
        "A previous open with this idempotencyKey has an unknown outcome; reconcile before retrying",
    )


def _required_text(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise PositionActionError(422, f"{field} is required")
    if len(text) > 256:
        raise PositionActionError(422, f"{field} must be at most 256 characters")
    return text


def _today_net_flow(account: TradingAccount) -> Decimal:
    try:
        state = risk_state(account)
    except Exception as exc:
        raise PositionActionError(409, "Daily stop-line baseline is unavailable") from exc
    asset = state.get("assets", {}).get("USDT", {})
    today = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    if asset.get("flow_date") != today:
        return Decimal("0")
    flow = safe_decimal(asset.get("today_net_flow"))
    return flow if flow is not None else Decimal("0")


def _daily_stop_line(account: TradingAccount, current_equity: Decimal) -> dict[str, Any]:
    day_start = safe_decimal(account_usdt_day_start(account))
    if day_start is None or day_start <= 0:
        raise PositionActionError(409, "Daily stop-line baseline is unavailable")
    net_flow = _today_net_flow(account)
    adjusted_pnl = current_equity - day_start - net_flow
    ratio = adjusted_pnl / day_start
    payload = {
        "dayStartEquity": _format_decimal(day_start),
        "currentEquity": _format_decimal(current_equity),
        "todayNetFlow": _format_decimal(net_flow),
        "adjustedDailyPnl": _format_decimal(adjusted_pnl),
        "adjustedDailyPnlRatio": _format_decimal(ratio),
        "stopLineRatio": "0.05",
        "stopLineTriggered": ratio >= Decimal("0.05"),
    }
    if payload["stopLineTriggered"]:
        raise PositionActionError(409, "Daily profit stop line is triggered; new open rejected")
    return payload


async def _live_reference_price(adapter: Any, inst_id: str) -> Decimal:
    get_orderbook = getattr(adapter, "get_orderbook", None)
    if not callable(get_orderbook):
        raise PositionActionError(502, "Live reference price is unavailable")
    try:
        book = await get_orderbook(inst_id, depth=5)
    except Exception as exc:
        raise PositionActionError(502, "Live reference price is unavailable") from exc
    try:
        bid = safe_decimal(book.bids[0][0])
        ask = safe_decimal(book.asks[0][0])
    except Exception as exc:
        raise PositionActionError(502, "Live reference price is unavailable") from exc
    if bid is None or ask is None or bid <= 0 or ask < bid:
        raise PositionActionError(502, "Live reference price is unavailable")
    return (bid + ask) / Decimal("2")


def _live_position_quantity(positions: list[Any], inst_id: str, pos_side: str) -> Optional[Decimal]:
    for position in positions:
        if position.inst_id != inst_id:
            continue
        quantity = safe_decimal(position.pos)
        if quantity is None or quantity == 0:
            continue
        if _position_side(position, quantity) == pos_side:
            return quantity.copy_abs()
    return None


def _protection_verified(
    orders: list[Any],
    *,
    inst_id: str,
    pos_side: str,
    live_quantity: Decimal,
    target_price: Decimal,
    stop_price: Decimal,
    tick_size: Decimal,
) -> dict[str, Any]:
    tolerance = tick_size if tick_size > 0 else Decimal("0")
    matched: dict[str, Optional[str]] = {"takeProfitOrderId": None, "stopLossOrderId": None}
    for order in orders:
        if not _is_protection_order(order, inst_id, pos_side):  # type: ignore[arg-type]
            continue
        trigger = safe_decimal(order.trigger_price)
        if trigger is None:
            continue
        qty = safe_decimal(order.qty)
        covered = bool(order.close_position) or (qty is not None and qty >= live_quantity)
        if not covered:
            continue
        if abs(trigger - target_price) <= tolerance:
            matched["takeProfitOrderId"] = order.order_id
        if abs(trigger - stop_price) <= tolerance:
            matched["stopLossOrderId"] = order.order_id
    return {
        "verified": matched["takeProfitOrderId"] is not None and matched["stopLossOrderId"] is not None,
        **matched,
    }


async def _emergency_close(
    adapter: Any,
    *,
    inst_id: str,
    pos_side: str,
    quantity: Decimal,
    client_order_id: str,
    td_mode: str,
) -> dict[str, Any]:
    side = "sell" if pos_side == "long" else "buy"
    try:
        order = await adapter.place_order(
            inst_id=inst_id,
            side=side,
            pos_side=pos_side,
            ord_type="market",
            sz=_format_decimal(quantity),
            cl_ord_id=client_order_id,
            reduce_only=True,
            td_mode=td_mode,
        )
    except Exception as exc:
        return {"ok": False, "status": "close_failed", "errorType": type(exc).__name__}
    fill_quantity = safe_decimal(order.fill_sz) or Decimal("0")
    state = str(order.state or "").lower()
    if not order.ord_id or (state in _TERMINAL_NO_FILL_STATES and fill_quantity == 0):
        return {
            "ok": False,
            "status": "close_failed",
            "orderId": order.ord_id or None,
            "state": order.state,
            "fillQuantity": _format_decimal(fill_quantity),
        }
    try:
        positions = await adapter.get_live_positions()
        remaining = _live_position_quantity(positions, inst_id, pos_side)
    except Exception as exc:
        return {
            "ok": False,
            "status": "close_unverified",
            "orderId": order.ord_id,
            "state": order.state,
            "fillQuantity": _format_decimal(fill_quantity),
            "errorType": type(exc).__name__,
        }
    if remaining is not None and remaining > 0:
        return {
            "ok": False,
            "status": "close_failed",
            "orderId": order.ord_id,
            "state": order.state,
            "fillQuantity": _format_decimal(fill_quantity),
            "remainingQuantity": _format_decimal(remaining),
        }
    return {
        "ok": True,
        "status": "closed",
        "orderId": order.ord_id,
        "state": order.state,
        "fillQuantity": _format_decimal(fill_quantity),
    }


async def open_position(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: str,
    notional_usd: Any,
    reference_price: Any,
    stop_price: Any,
    target_price: Any,
    worst_loss_usd: Any,
    roundtrip_cost_ratio: Any,
    authorization_ref: str,
    confirm: bool = False,
    idempotency_key: Optional[str] = None,
    allowed_account_ids: Optional[set[int] | frozenset[int]] = None,
    adapter_provider: Optional[AdapterProvider] = None,
    sync_account_hook: Optional[SyncHook] = None,
    refresh_after_action: Optional[RefreshHook] = None,
) -> dict[str, Any]:
    if pos_side not in ("long", "short"):
        raise PositionActionError(422, "posSide must be long or short")
    inst_id = _required_text(inst_id, "instId")
    authorization = _required_text(authorization_ref, "authorizationRef")
    key = _validate_write_confirmation(
        confirm=confirm,
        idempotency_key=idempotency_key,
        require_idempotency_key=True,
    )
    notional = _decimal(notional_usd, "notionalUsd")
    caller_reference = _decimal(reference_price, "referencePrice")
    stop = _decimal(stop_price, "stopPrice")
    target = _decimal(target_price, "targetPrice")
    worst_loss = _decimal(worst_loss_usd, "worstLossUsd")
    cost_ratio = _decimal(roundtrip_cost_ratio, "roundtripCostRatio")
    if notional <= 0:
        raise PositionActionError(422, "notionalUsd must be positive")
    if caller_reference <= 0 or stop <= 0 or target <= 0:
        raise PositionActionError(422, "referencePrice, stopPrice, and targetPrice must be positive")
    if worst_loss <= 0:
        raise PositionActionError(422, "worstLossUsd must be positive")
    if cost_ratio < 0 or cost_ratio > Decimal("0.05"):
        raise PositionActionError(422, "roundtripCostRatio must be between 0 and 0.05")

    allowed = DEFAULT_ALLOWED_ACCOUNT_IDS if allowed_account_ids is None else allowed_account_ids
    async with execution_lock():
        account = await get_position_account(db, account_id, user)
        if account_id not in allowed:
            raise PositionActionError(403, "Account is not eligible for MCP open-position")
        completed, requested = await _find_open_idempotency_state(
            db,
            account_id=account_id,
            user=user,
            idempotency_key=key,
        )
        if completed is not None:
            return _raise_for_open_replay(completed)
        if requested:
            raise PositionActionError(
                409,
                "A previous open with this idempotencyKey has an unknown outcome; reconcile before retrying",
            )

        sync_hook = sync_account_hook or orchestrator.sync_account
        try:
            sync_result = await sync_hook(db, account)
        except Exception as exc:
            raise PositionActionError(502, "Live account sync failed; open rejected") from exc
        if isinstance(sync_result, dict) and sync_result.get("ok") is not True:
            raise PositionActionError(502, "Live account sync failed; open rejected")
        if sync_result is False:
            raise PositionActionError(502, "Live account sync failed; open rejected")
        await db.refresh(account)

        adapter = await _adapter_for(db, account, adapter_provider)
        spec = await _instrument_spec(adapter, inst_id, required=True)
        if spec is None or spec.settle_ccy != "USDT":
            raise PositionActionError(422, "MCP open-position supports USDT-settled instruments only")
        try:
            balance = await get_collateral_balance(adapter, spec)
            positions = await adapter.get_live_positions()
            open_orders = await adapter.get_open_orders_normalized()
        except PositionActionError:
            raise
        except Exception as exc:
            raise PositionActionError(502, "Live account state is unavailable; open rejected") from exc
        current_equity = safe_decimal(balance.eq)
        if current_equity is None or current_equity <= 0:
            raise PositionActionError(409, "Live equity is unavailable; open rejected")
        stop_line = _daily_stop_line(account, current_equity)

        for position in positions:
            if position.inst_id != inst_id:
                continue
            quantity = safe_decimal(position.pos)
            if quantity is not None and quantity != 0:
                raise PositionActionError(409, "Instrument already has a live position; open rejected")
        if any(order.inst_id == inst_id for order in open_orders):
            raise PositionActionError(409, "Instrument already has an open order; open rejected")

        live_reference = await _live_reference_price(adapter, inst_id)
        if abs(caller_reference - live_reference) / live_reference > Decimal("0.01"):
            raise PositionActionError(409, "referencePrice is stale versus live reference price")
        if pos_side == "long":
            if not (stop < live_reference < target):
                raise PositionActionError(422, "stopPrice/targetPrice are on the wrong side of live reference price")
        elif not (target < live_reference < stop):
            raise PositionActionError(422, "stopPrice/targetPrice are on the wrong side of live reference price")

        expected_worst = notional * (abs(live_reference - stop) / live_reference + cost_ratio)
        tolerance = max(Decimal("0.10"), expected_worst * Decimal("0.05"))
        if abs(worst_loss - expected_worst) > tolerance:
            raise PositionActionError(422, "worstLossUsd is inconsistent with notional, stop distance, and cost ratio")

        unit_notional = live_reference * spec.ct_val
        quantity = quantize_down(notional / unit_notional, spec.market_lot_sz or spec.lot_sz)
        minimum = spec.market_min_sz or spec.min_sz
        maximum = spec.market_max_sz or spec.max_sz
        if quantity <= 0 or quantity < minimum or (maximum is not None and quantity > maximum):
            raise PositionActionError(422, "Open quantity is outside venue size limits")
        actual_notional = quantity * unit_notional
        if actual_notional < spec.min_notional:
            raise PositionActionError(422, "Open notional is below the venue minimum")
        actual_worst = actual_notional * (abs(live_reference - stop) / live_reference + cost_ratio)

        client_order_id = _client_order_id(key)
        request_details = {
            "source": "mcp",
            "authorizationRef": authorization,
            "idempotencyKey": key,
            "accountId": account_id,
            "instId": inst_id,
            "posSide": pos_side,
            "notionalUsd": _format_decimal(notional),
            "actualNotionalUsd": _format_decimal(actual_notional),
            "quantity": _format_decimal(quantity),
            "referencePrice": _format_decimal(caller_reference),
            "liveReferencePrice": _format_decimal(live_reference),
            "stopPrice": _format_decimal(stop),
            "targetPrice": _format_decimal(target),
            "worstLossUsd": _format_decimal(worst_loss),
            "expectedWorstLossUsd": _format_decimal(expected_worst),
            "actualWorstLossUsd": _format_decimal(actual_worst),
            "roundtripCostRatio": _format_decimal(cost_ratio),
            "clientOrderId": client_order_id,
            "reduceOnly": False,
            "stopLine": stop_line,
        }
        await _audit(
            db,
            action=f"{OPEN_ACTION}_REQUESTED",
            account_id=account_id,
            details=request_details,
            user=user,
        )

        side = "buy" if pos_side == "long" else "sell"
        try:
            order = await adapter.place_order(
                inst_id=inst_id,
                side=side,
                pos_side=pos_side,
                ord_type="market",
                sz=_format_decimal(quantity),
                cl_ord_id=client_order_id,
                reduce_only=False,
                td_mode=account.margin_mode,
            )
        except OrderRejected as exc:
            result = {
                "ok": False,
                "status": "rejected",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "quantity": _format_decimal(quantity),
                "clientOrderId": client_order_id,
                "reduceOnly": False,
            }
            await _audit(
                db,
                action=OPEN_ACTION,
                account_id=account_id,
                details={**request_details, "status": "rejected", "result": result, "failureReason": "exchange_rejected"},
                user=user,
            )
            raise PositionActionError(409, "Exchange rejected the open order") from exc
        except Exception as exc:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "quantity": _format_decimal(quantity),
                "clientOrderId": client_order_id,
                "reduceOnly": False,
            }
            try:
                await _audit(
                    db,
                    action=OPEN_ACTION,
                    account_id=account_id,
                    details={**request_details, "status": "unknown", "result": result, "failureReason": type(exc).__name__},
                    user=user,
                )
            except Exception:
                await db.rollback()
            raise PositionActionError(502, "Open order status is unknown; verify at the exchange before retrying") from exc

        fill_quantity = safe_decimal(order.fill_sz) or Decimal("0")
        state = str(order.state or "").lower()
        if not order.ord_id or (state in _TERMINAL_NO_FILL_STATES and fill_quantity == 0):
            status = "unknown" if not order.ord_id else "ended_without_fill"
            result = {
                "ok": False,
                "status": status,
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "quantity": _format_decimal(quantity),
                "orderId": order.ord_id or None,
                "clientOrderId": client_order_id,
                "state": order.state,
                "fillQuantity": _format_decimal(fill_quantity),
                "reduceOnly": False,
            }
            await _audit(
                db,
                action=OPEN_ACTION,
                account_id=account_id,
                details={**request_details, "status": status, "result": result, "failureReason": status},
                user=user,
            )
            if status == "ended_without_fill":
                raise PositionActionError(409, "Exchange reported the open order ended without a fill")
            raise PositionActionError(502, "Open order status is unknown; verify at the exchange before retrying")

        try:
            live_positions = await adapter.get_live_positions()
            live_quantity = _live_position_quantity(live_positions, inst_id, pos_side)
        except Exception as exc:
            live_quantity = None
            logger.warning("Open position readback failed for account %s (%s)", account_id, type(exc).__name__)
        if live_quantity is None or live_quantity <= 0:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "quantity": _format_decimal(quantity),
                "orderId": order.ord_id,
                "clientOrderId": client_order_id,
                "state": order.state,
                "fillQuantity": _format_decimal(fill_quantity),
                "reduceOnly": False,
            }
            await _audit(
                db,
                action=OPEN_ACTION,
                account_id=account_id,
                details={**request_details, "status": "unknown", "result": result, "failureReason": "position_readback_missing"},
                user=user,
            )
            raise PositionActionError(502, "Open position could not be verified; reconcile before retrying")

        protection: dict[str, Any] = {"verified": False}
        protection_failure = "tp_sl_unverified"
        place_tp_sl = getattr(adapter, "place_tp_sl", None)
        if callable(place_tp_sl):
            try:
                tp_sl_result = await place_tp_sl(
                    inst_id=inst_id,
                    pos_side=pos_side,
                    sz=_format_decimal(live_quantity),
                    tp_px=_format_decimal(target),
                    sl_px=_format_decimal(stop),
                    td_mode=account.margin_mode,
                    close_position=True,
                )
                if isinstance(tp_sl_result, dict) and tp_sl_result.get("ok") is True:
                    readback_orders = await adapter.get_open_orders_normalized()
                    protection = _protection_verified(
                        readback_orders,
                        inst_id=inst_id,
                        pos_side=pos_side,
                        live_quantity=live_quantity,
                        target_price=target,
                        stop_price=stop,
                        tick_size=spec.tick_sz,
                    )
                    protection["tpSlResult"] = {
                        "tpOrderId": tp_sl_result.get("tpOrderId"),
                        "slOrderId": tp_sl_result.get("slOrderId"),
                    }
                    if not protection["verified"]:
                        protection_failure = "tp_sl_readback_mismatch"
                else:
                    protection_failure = "tp_sl_rejected"
            except Exception as exc:
                protection_failure = type(exc).__name__
        else:
            protection_failure = "tp_sl_unsupported"

        if not protection.get("verified"):
            emergency = await _emergency_close(
                adapter,
                inst_id=inst_id,
                pos_side=pos_side,
                quantity=live_quantity,
                client_order_id=_client_order_id(f"{key}:emergency-close"),
                td_mode=account.margin_mode,
            )
            status = "protection_failed_closed" if emergency.get("ok") is True else "protection_failed_close_failed"
            result = {
                "ok": False,
                "status": status,
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "quantity": _format_decimal(live_quantity),
                "orderId": order.ord_id,
                "clientOrderId": client_order_id,
                "fillQuantity": _format_decimal(fill_quantity),
                "protection": protection,
                "emergencyClose": emergency,
                "reduceOnly": False,
            }
            await _audit(
                db,
                action=OPEN_ACTION,
                account_id=account_id,
                details={
                    **request_details,
                    "status": status,
                    "result": result,
                    "failureReason": protection_failure,
                },
                user=user,
            )
            if status == "protection_failed_closed":
                raise PositionActionError(502, "TP/SL protection failed; new position was closed reduce-only")
            raise PositionActionError(502, "TP/SL protection failed and emergency reduce-only close failed")

        result = {
            "ok": True,
            "status": "submitted",
            "accountId": account_id,
            "instId": inst_id,
            "posSide": pos_side,
            "quantity": _format_decimal(live_quantity),
            "notionalUsd": _format_decimal(notional),
            "actualNotionalUsd": _format_decimal(actual_notional),
            "referencePrice": _format_decimal(live_reference),
            "stopPrice": _format_decimal(stop),
            "targetPrice": _format_decimal(target),
            "worstLossUsd": _format_decimal(worst_loss),
            "actualWorstLossUsd": _format_decimal(actual_worst),
            "orderId": order.ord_id,
            "clientOrderId": client_order_id,
            "state": order.state,
            "fillQuantity": _format_decimal(fill_quantity),
            "avgPrice": _format_decimal(safe_decimal(order.avg_px) or Decimal("0")),
            "reduceOnly": False,
            "protection": protection,
            "stopLine": stop_line,
            "refreshed": False,
        }
        await _audit(
            db,
            action=OPEN_ACTION,
            account_id=account_id,
            details={**request_details, "status": "submitted", "result": result},
            user=user,
        )
        refresh = refresh_after_action or default_refresh_after_position_action
        result["refreshed"] = await refresh(db, account)
        return result
