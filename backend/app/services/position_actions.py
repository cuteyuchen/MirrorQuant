"""Shared, reduce-only position actions for the HTTP API and MCP server.

This module is deliberately narrower than the copy-trading router: it can
inspect live positions, reduce or close an existing position, and place or
cancel protective TP/SL orders.  It has no path that opens or increases a
position.  Every exchange order submitted here is reduce-only (or a
position-side conditional TP/SL order on hedge-mode venues that do not accept
an explicit reduce-only flag for algo orders).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Literal, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import record_audit
from app.core.secret_mask import mask_sensitive_payload, redact_error_urls
from app.models.domain import AuditLog, PositionAllocation, TradingAccount, User
from app.services.account_detail.sync import sync_account_detail
from app.services.adapters.base import (
    BaseExchangeAdapter,
    ExchangePosition,
    InstrumentSpec,
    OpenOrderEntry,
    OrderRejected,
    safe_decimal,
)
from app.services.engine.orchestrator import orchestrator
from app.services.engine.serialization import execution_lock
from app.services.engine.sizer import format_exact, quantize_down

logger = logging.getLogger(__name__)

PosSide = Literal["long", "short"]
AdapterProvider = Callable[[AsyncSession, TradingAccount], Awaitable[BaseExchangeAdapter]]
RefreshHook = Callable[[AsyncSession, TradingAccount], Awaitable[bool]]

_PROTECTION_CATEGORIES = {"stop_loss", "take_profit", "trailing_stop", "conditional"}
_TERMINAL_NO_FILL_STATES = {
    "canceled",
    "cancelled",
    "rejected",
    "expired",
    "expired_in_match",
}


class PositionActionError(Exception):
    """A safe, user-facing position-action failure."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class ResolvedQuantity:
    quantity: Decimal
    remaining_quantity: Decimal
    estimated_notional_usd: Decimal
    remaining_notional_usd: Decimal
    adjusted: bool
    close_all: bool


def _decimal(value: Any, field: str) -> Decimal:
    parsed = safe_decimal(value)
    if parsed is None:
        raise PositionActionError(422, f"{field} must be a finite decimal")
    return parsed


def _optional_decimal(value: Any, field: str) -> Optional[Decimal]:
    if value is None:
        return None
    return _decimal(value, field)


def _format_decimal(value: Decimal) -> str:
    return format_exact(value)


def _position_side(position: ExchangePosition, quantity: Decimal) -> str:
    side = str(position.pos_side or "").strip().lower()
    if side in ("net", "both"):
        return "long" if quantity > 0 else "short"
    return side


async def get_position_account(db: AsyncSession, account_id: int, user: User) -> TradingAccount:
    """Return an account only when the caller owns it.

    Position actions intentionally use the stricter owner-only rule already
    used by the HTTP position-action endpoints; an admin who does not own the
    account cannot trade it through this service.
    """

    account = await db.scalar(
        select(TradingAccount).where(
            TradingAccount.id == account_id,
            TradingAccount.owner_user_id == user.id,
            TradingAccount.deleted_at.is_(None),
        )
    )
    if account is None:
        raise PositionActionError(404, "Account not found")
    return account


async def _adapter_for(
    db: AsyncSession,
    account: TradingAccount,
    adapter_provider: Optional[AdapterProvider],
) -> BaseExchangeAdapter:
    provider = adapter_provider or orchestrator.account_adapter
    try:
        return await provider(db, account)
    except PositionActionError:
        raise
    except Exception as exc:
        raise PositionActionError(502, "Unable to read live positions") from exc


async def get_live_position(
    adapter: BaseExchangeAdapter,
    inst_id: str,
    pos_side: PosSide,
) -> tuple[ExchangePosition, Decimal]:
    try:
        positions = await adapter.get_live_positions()
    except Exception as exc:
        raise PositionActionError(502, "Unable to read live positions") from exc

    matches: list[tuple[ExchangePosition, Decimal]] = []
    for position in positions:
        if position.inst_id != inst_id:
            continue
        quantity = safe_decimal(position.pos)
        if quantity is None or quantity == 0:
            continue
        if _position_side(position, quantity) == pos_side:
            matches.append((position, quantity.copy_abs()))

    if not matches:
        raise PositionActionError(404, "Open position not found")
    if len(matches) != 1:
        raise PositionActionError(409, "Multiple live positions match; no order was submitted")
    return matches[0]


async def _instrument_spec(
    adapter: BaseExchangeAdapter,
    inst_id: str,
    *,
    required: bool,
) -> Optional[InstrumentSpec]:
    try:
        instruments = await adapter.get_instruments()
    except Exception as exc:
        if required:
            raise PositionActionError(502, "Unable to read instrument sizing rules") from exc
        return None
    spec = instruments.get(inst_id)
    if spec is None and required:
        raise PositionActionError(502, "Instrument sizing rules are unavailable")
    return spec


def _reference_price(position: ExchangePosition) -> Optional[Decimal]:
    reference = safe_decimal(position.cur_px)
    if reference is None or reference <= 0:
        reference = safe_decimal(position.avg_px)
    return reference if reference is not None and reference > 0 else None


def _unit_notional_usd(
    position: ExchangePosition,
    quantity: Decimal,
    spec: Optional[InstrumentSpec],
) -> Decimal:
    notional = safe_decimal(position.notional_usd)
    if notional is not None and notional != 0 and quantity > 0:
        return notional.copy_abs() / quantity
    reference = _reference_price(position)
    if reference is None:
        raise PositionActionError(409, "No live reference price is available for sizing")
    return reference * (spec.ct_val if spec is not None else Decimal("1"))


def resolve_reduce_quantity(
    *,
    live_quantity: Decimal,
    unit_notional_usd: Decimal,
    spec: Optional[InstrumentSpec],
    quantity: Any = None,
    notional_usd: Any = None,
    fraction: Any = None,
    close_all: bool = False,
    allow_below_min_remainder: bool = False,
) -> ResolvedQuantity:
    """Resolve one mutually exclusive reduction selector to an order size.

    Partial reductions are quantized down to the venue lot size and rejected
    when either the order or the remainder would be below the venue minimum.
    A full close always uses the exact live quantity, including dust.
    """

    selectors = sum(value is not None for value in (quantity, notional_usd, fraction)) + int(bool(close_all))
    if selectors != 1:
        raise PositionActionError(
            422,
            "Provide exactly one of quantity, notionalUsd, fraction, or closeAll",
        )
    if live_quantity <= 0:
        raise PositionActionError(409, "Live position quantity is invalid")
    if not close_all and unit_notional_usd <= 0:
        raise PositionActionError(409, "Live position reference notional is invalid")

    if close_all:
        return ResolvedQuantity(
            quantity=live_quantity,
            remaining_quantity=Decimal("0"),
            estimated_notional_usd=live_quantity * unit_notional_usd,
            remaining_notional_usd=Decimal("0"),
            adjusted=False,
            close_all=True,
        )

    if spec is None:
        raise PositionActionError(502, "Instrument sizing rules are unavailable")

    requested: Decimal
    if quantity is not None:
        requested = _decimal(quantity, "quantity")
    elif notional_usd is not None:
        requested = _decimal(notional_usd, "notionalUsd") / unit_notional_usd
    else:
        fraction_value = _decimal(fraction, "fraction")
        if fraction_value <= 0 or fraction_value > 1:
            raise PositionActionError(422, "fraction must be greater than 0 and at most 1")
        requested = live_quantity * fraction_value

    if requested <= 0:
        raise PositionActionError(422, "Reduction quantity must be positive")
    if requested > live_quantity:
        raise PositionActionError(422, "Reduction quantity exceeds the live position")

    lot_size = spec.market_lot_sz or spec.lot_sz
    minimum = spec.market_min_sz or spec.min_sz
    resolved = quantize_down(requested, lot_size)
    adjusted = resolved != requested
    if resolved <= 0 or resolved < minimum:
        raise PositionActionError(422, "Reduction quantity is below the venue minimum")
    if resolved * unit_notional_usd < spec.min_notional:
        raise PositionActionError(422, "Reduction notional is below the venue minimum")

    remaining = live_quantity - resolved
    if (
        not allow_below_min_remainder
        and remaining > 0
        and (remaining < minimum or remaining * unit_notional_usd < spec.min_notional)
    ):
        raise PositionActionError(
            422,
            "Reduction would leave a below-minimum remainder; use closeAll instead",
        )

    return ResolvedQuantity(
        quantity=resolved,
        remaining_quantity=remaining,
        estimated_notional_usd=resolved * unit_notional_usd,
        remaining_notional_usd=remaining * unit_notional_usd,
        adjusted=adjusted,
        close_all=remaining == 0,
    )


async def _allocations(
    db: AsyncSession,
    account_id: int,
    inst_id: str,
    pos_side: PosSide,
) -> list[dict[str, Any]]:
    rows = list(
        (
            await db.scalars(
                select(PositionAllocation).where(
                    PositionAllocation.account_id == account_id,
                    PositionAllocation.inst_id == inst_id,
                    PositionAllocation.pos_side == pos_side,
                )
            )
        ).all()
    )
    result: list[dict[str, Any]] = []
    for row in rows:
        owned = safe_decimal(row.owned_qty_exact) or safe_decimal(row.owned_qty) or Decimal("0")
        if owned == 0:
            continue
        result.append(
            {
                "allocationId": row.id,
                "bindingId": row.binding_id,
                "ownedQuantity": _format_decimal(owned.copy_abs()),
                "generation": row.generation,
            }
        )
    return result


def _position_payload(position: ExchangePosition, quantity: Decimal) -> dict[str, Any]:
    payload = mask_sensitive_payload(position.to_dict())
    payload["quantity"] = _format_decimal(quantity)
    return payload


async def _protection_orders(
    adapter: BaseExchangeAdapter,
    inst_id: str,
    pos_side: PosSide,
) -> tuple[list[dict[str, Any]], Optional[str]]:
    try:
        orders = await adapter.get_open_orders_normalized()
    except Exception:
        return [], "Existing TP/SL orders could not be read; verify open orders before writing."
    protection = [order.to_dict() for order in orders if _is_protection_order(order, inst_id, pos_side)]
    return protection, None


async def _preview_with_adapter(
    db: AsyncSession,
    account: TradingAccount,
    adapter: BaseExchangeAdapter,
    *,
    inst_id: str,
    pos_side: PosSide,
    quantity: Any = None,
    notional_usd: Any = None,
    fraction: Any = None,
    close_all: bool = False,
    expected_quantity: Any = None,
) -> tuple[ExchangePosition, Decimal, ResolvedQuantity, Optional[InstrumentSpec], dict[str, Any]]:
    position, live_quantity = await get_live_position(adapter, inst_id, pos_side)
    if expected_quantity is not None:
        expected = _decimal(expected_quantity, "expectedQuantity")
        if expected != live_quantity:
            raise PositionActionError(
                409,
                "Live position quantity changed since preview; preview again before writing",
            )

    spec = await _instrument_spec(adapter, inst_id, required=not close_all)
    try:
        unit_notional = _unit_notional_usd(position, live_quantity, spec)
    except PositionActionError:
        if not close_all:
            raise
        unit_notional = Decimal("0")
    resolved = resolve_reduce_quantity(
        live_quantity=live_quantity,
        unit_notional_usd=unit_notional,
        spec=spec,
        quantity=quantity,
        notional_usd=notional_usd,
        fraction=fraction,
        close_all=close_all,
    )
    allocations = await _allocations(db, account.id, inst_id, pos_side)
    protection_orders, protection_warning = await _protection_orders(adapter, inst_id, pos_side)
    warnings: list[str] = []
    if allocations:
        warnings.append("Position has copy-trading allocation; manual reduction will be reconciled by account sync.")
    if protection_warning:
        warnings.append(protection_warning)
    for order in protection_orders:
        order_quantity = safe_decimal(order.get("qty"))
        if order_quantity is not None and order_quantity > resolved.remaining_quantity:
            warnings.append("Existing TP/SL quantity exceeds the remaining quantity; cancel and replace protection after reduction.")
            break
    preview = {
        "accountId": account.id,
        "instId": inst_id,
        "posSide": pos_side,
        "position": _position_payload(position, live_quantity),
        "liveQuantity": _format_decimal(live_quantity),
        "reduceQuantity": _format_decimal(resolved.quantity),
        "remainingQuantity": _format_decimal(resolved.remaining_quantity),
        "estimatedNotionalUsd": _format_decimal(resolved.estimated_notional_usd),
        "remainingNotionalUsd": _format_decimal(resolved.remaining_notional_usd),
        "quantityAdjustedToLotSize": resolved.adjusted,
        "closeAll": resolved.close_all,
        "reduceOnly": True,
        "allocations": allocations,
        "copyOwned": bool(allocations),
        "protectionOrders": protection_orders,
        "warnings": warnings,
    }
    return position, live_quantity, resolved, spec, preview


async def preview_position_reduction(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: PosSide,
    quantity: Any = None,
    notional_usd: Any = None,
    fraction: Any = None,
    close_all: bool = False,
    expected_quantity: Any = None,
    adapter_provider: Optional[AdapterProvider] = None,
) -> dict[str, Any]:
    account = await get_position_account(db, account_id, user)
    adapter = await _adapter_for(db, account, adapter_provider)
    async with execution_lock():
        _, _, _, _, preview = await _preview_with_adapter(
            db,
            account,
            adapter,
            inst_id=inst_id,
            pos_side=pos_side,
            quantity=quantity,
            notional_usd=notional_usd,
            fraction=fraction,
            close_all=close_all,
            expected_quantity=expected_quantity,
        )
    return preview


def _validate_write_confirmation(
    *,
    confirm: bool,
    idempotency_key: Optional[str],
    require_idempotency_key: bool,
) -> str:
    if confirm is not True:
        raise PositionActionError(422, "confirm must be true for a position write")
    key = (idempotency_key or "").strip()
    if require_idempotency_key and not key:
        raise PositionActionError(422, "idempotencyKey is required for a position write")
    if len(key) > 128:
        raise PositionActionError(422, "idempotencyKey must be at most 128 characters")
    return key or uuid4().hex


def _client_order_id(idempotency_key: str) -> str:
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
    return f"mqm{digest[:29]}"


async def _audit(
    db: AsyncSession,
    *,
    action: str,
    account_id: int,
    details: dict[str, Any],
    user: User,
    request: Any = None,
) -> None:
    await record_audit(
        db,
        action,
        "account",
        str(account_id),
        json.dumps(details, ensure_ascii=False, separators=(",", ":"), default=str),
        user,
        request,
    )
    await db.commit()


async def _find_idempotency_state(
    db: AsyncSession,
    *,
    result_action: str,
    account_id: int,
    user: User,
    idempotency_key: str,
) -> tuple[Optional[dict[str, Any]], bool]:
    """Return (completed result, requested-without-result) for one write key."""

    requested_action = f"{result_action}_REQUESTED"
    known_actions = {
        "REDUCE_ACCOUNT_POSITION",
        "CLOSE_ACCOUNT_POSITION",
        "SET_ACCOUNT_POSITION_TP_SL",
        "MCP_REDUCE_ACCOUNT_POSITION",
        "MCP_CLOSE_ACCOUNT_POSITION",
        "MCP_SET_ACCOUNT_POSITION_TP_SL",
        "MCP_CANCEL_ACCOUNT_POSITION_TP_SL",
    }
    known_actions.update(f"{action}_REQUESTED" for action in list(known_actions))
    rows = list(
        (
            await db.scalars(
                select(AuditLog)
                .where(
                    AuditLog.action.in_(known_actions),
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
        if row.action not in (result_action, requested_action):
            return {"ok": False, "status": "key_reused"}, False
        if row.action == result_action:
            result = details.get("result")
            if isinstance(result, dict):
                return result, False
            return {"ok": details.get("status") == "submitted", "status": details.get("status")}, False
        requested = True
    return None, requested


def _raise_for_replay(result: dict[str, Any]) -> dict[str, Any]:
    status = str(result.get("status") or "")
    if result.get("ok") is True:
        replay = dict(result)
        replay["idempotentReplay"] = True
        return replay
    if status == "key_reused":
        raise PositionActionError(409, "idempotencyKey was already used for a different position write")
    if status == "ended_without_fill":
        raise PositionActionError(409, "Exchange reported the close order ended without a fill")
    if status == "rejected":
        raise PositionActionError(409, "Exchange rejected the position order")
    if status == "unsupported":
        raise PositionActionError(501, "This exchange adapter does not support TP/SL")
    raise PositionActionError(
        409,
        "A previous write with this idempotencyKey has an unknown outcome; reconcile before retrying",
    )


async def default_refresh_after_position_action(db: AsyncSession, account: TradingAccount) -> bool:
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


async def reduce_position(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: PosSide,
    quantity: Any = None,
    notional_usd: Any = None,
    fraction: Any = None,
    close_all: bool = False,
    expected_quantity: Any = None,
    confirm: bool = False,
    idempotency_key: Optional[str] = None,
    require_idempotency_key: bool = False,
    source: str = "api",
    audit_action: str = "REDUCE_ACCOUNT_POSITION",
    request: Any = None,
    adapter_provider: Optional[AdapterProvider] = None,
    refresh_after_action: Optional[RefreshHook] = None,
) -> dict[str, Any]:
    key = _validate_write_confirmation(
        confirm=confirm,
        idempotency_key=idempotency_key,
        require_idempotency_key=require_idempotency_key,
    )
    async with execution_lock():
        account = await get_position_account(db, account_id, user)
        completed, requested = await _find_idempotency_state(
            db,
            result_action=audit_action,
            account_id=account_id,
            user=user,
            idempotency_key=key,
        )
        if completed is not None:
            return _raise_for_replay(completed)
        if requested:
            raise PositionActionError(
                409,
                "A previous write with this idempotencyKey has an unknown outcome; reconcile before retrying",
            )

        adapter = await _adapter_for(db, account, adapter_provider)
        position, live_quantity, resolved, _, preview = await _preview_with_adapter(
            db,
            account,
            adapter,
            inst_id=inst_id,
            pos_side=pos_side,
            quantity=quantity,
            notional_usd=notional_usd,
            fraction=fraction,
            close_all=close_all,
            expected_quantity=expected_quantity,
        )

        side = "sell" if pos_side == "long" else "buy"
        size = _format_decimal(resolved.quantity)
        client_order_id = _client_order_id(key)
        request_details = {
            "source": source,
            "idempotencyKey": key,
            "instId": position.inst_id,
            "posSide": pos_side,
            "liveQuantity": _format_decimal(live_quantity),
            "quantity": size,
            "remainingQuantity": _format_decimal(resolved.remaining_quantity),
            "estimatedNotionalUsd": _format_decimal(resolved.estimated_notional_usd),
            "clientOrderId": client_order_id,
            "reduceOnly": True,
            "allocations": preview["allocations"],
        }
        await _audit(
            db,
            action=f"{audit_action}_REQUESTED",
            account_id=account_id,
            details=request_details,
            user=user,
            request=request,
        )

        try:
            order = await adapter.place_order(
                inst_id=position.inst_id,
                side=side,
                pos_side=pos_side,
                ord_type="market",
                sz=size,
                cl_ord_id=client_order_id,
                reduce_only=True,
                td_mode=position.mgn_mode or account.margin_mode,
            )
        except OrderRejected as exc:
            result = {
                "ok": False,
                "status": "rejected",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "clientOrderId": client_order_id,
                "reduceOnly": True,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "rejected", "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(409, "Exchange rejected the close order") from exc
        except Exception as exc:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "clientOrderId": client_order_id,
                "reduceOnly": True,
            }
            try:
                await _audit(
                    db,
                    action=audit_action,
                    account_id=account_id,
                    details={**request_details, "status": "unknown", "result": result},
                    user=user,
                    request=request,
                )
            except Exception:
                await db.rollback()
            raise PositionActionError(
                502,
                "Close order status is unknown; verify at the exchange before retrying",
            ) from exc

        state = str(order.state or "").lower()
        fill_quantity = safe_decimal(order.fill_sz) or Decimal("0")
        if not order.ord_id:
            status = "unknown"
            result = {
                "ok": False,
                "status": status,
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "orderId": order.ord_id or None,
                "clientOrderId": client_order_id,
                "state": order.state,
                "reduceOnly": True,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": status, "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(
                502,
                "Close order status is unknown; verify at the exchange before retrying",
            )
        if state in _TERMINAL_NO_FILL_STATES and fill_quantity == 0:
            status = "ended_without_fill"
            result = {
                "ok": False,
                "status": status,
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "orderId": order.ord_id,
                "clientOrderId": client_order_id,
                "state": order.state,
                "reduceOnly": True,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": status, "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(409, "Exchange reported the close order ended without a fill")

        result = {
            "ok": True,
            "status": "submitted",
            "accountId": account_id,
            "instId": position.inst_id,
            "posSide": pos_side,
            "quantity": size,
            "remainingQuantity": _format_decimal(resolved.remaining_quantity),
            "estimatedNotionalUsd": _format_decimal(resolved.estimated_notional_usd),
            "orderId": order.ord_id,
            "clientOrderId": client_order_id,
            "state": order.state,
            "fillQuantity": _format_decimal(fill_quantity),
            "reduceOnly": True,
            "protectionOrdersBefore": preview["protectionOrders"],
            "warnings": preview["warnings"],
            "refreshed": False,
        }
        await _audit(
            db,
            action=audit_action,
            account_id=account_id,
            details={**request_details, "status": "submitted", "result": result},
            user=user,
            request=request,
        )
        refresh = refresh_after_action or default_refresh_after_position_action
        result["refreshed"] = await refresh(db, account)
        return result


async def close_position(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: PosSide,
    expected_quantity: Any = None,
    confirm: bool = False,
    idempotency_key: Optional[str] = None,
    require_idempotency_key: bool = False,
    source: str = "api",
    audit_action: str = "CLOSE_ACCOUNT_POSITION",
    request: Any = None,
    adapter_provider: Optional[AdapterProvider] = None,
    refresh_after_action: Optional[RefreshHook] = None,
) -> dict[str, Any]:
    return await reduce_position(
        db,
        user,
        account_id,
        inst_id=inst_id,
        pos_side=pos_side,
        close_all=True,
        expected_quantity=expected_quantity,
        confirm=confirm,
        idempotency_key=idempotency_key,
        require_idempotency_key=require_idempotency_key,
        source=source,
        audit_action=audit_action,
        request=request,
        adapter_provider=adapter_provider,
        refresh_after_action=refresh_after_action,
    )


def _validate_tp_sl_direction(
    *,
    pos_side: PosSide,
    reference: Decimal,
    tp_px: Optional[Decimal],
    sl_px: Optional[Decimal],
) -> None:
    is_long = pos_side == "long"
    if tp_px is not None and not (tp_px > reference if is_long else tp_px < reference):
        raise PositionActionError(422, "TP/SL prices are on the wrong side of the live reference price")
    if sl_px is not None and not (sl_px < reference if is_long else sl_px > reference):
        raise PositionActionError(422, "TP/SL prices are on the wrong side of the live reference price")


async def set_position_tp_sl(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: PosSide,
    tp_px: Any = None,
    sl_px: Any = None,
    quantity: Any = None,
    notional_usd: Any = None,
    fraction: Any = None,
    expected_quantity: Any = None,
    confirm: bool = False,
    idempotency_key: Optional[str] = None,
    require_idempotency_key: bool = False,
    source: str = "api",
    audit_action: str = "SET_ACCOUNT_POSITION_TP_SL",
    request: Any = None,
    adapter_provider: Optional[AdapterProvider] = None,
    refresh_after_action: Optional[RefreshHook] = None,
) -> dict[str, Any]:
    tp_price = _optional_decimal(tp_px, "tpPx")
    sl_price = _optional_decimal(sl_px, "slPx")
    if tp_price is None and sl_price is None:
        raise PositionActionError(422, "Enter a take-profit and/or stop-loss price")
    if (tp_price is not None and tp_price <= 0) or (sl_price is not None and sl_price <= 0):
        raise PositionActionError(422, "TP/SL prices must be positive")

    key = _validate_write_confirmation(
        confirm=confirm,
        idempotency_key=idempotency_key,
        require_idempotency_key=require_idempotency_key,
    )
    async with execution_lock():
        account = await get_position_account(db, account_id, user)
        completed, requested = await _find_idempotency_state(
            db,
            result_action=audit_action,
            account_id=account_id,
            user=user,
            idempotency_key=key,
        )
        if completed is not None:
            return _raise_for_replay(completed)
        if requested:
            raise PositionActionError(
                409,
                "A previous write with this idempotencyKey has an unknown outcome; reconcile before retrying",
            )

        adapter = await _adapter_for(db, account, adapter_provider)
        place_tp_sl = getattr(adapter, "place_tp_sl", None)
        if not callable(place_tp_sl) or getattr(place_tp_sl, "__func__", None) is BaseExchangeAdapter.place_tp_sl:
            raise PositionActionError(501, "This exchange adapter does not support TP/SL")

        position, live_quantity = await get_live_position(adapter, inst_id, pos_side)
        if expected_quantity is not None and _decimal(expected_quantity, "expectedQuantity") != live_quantity:
            raise PositionActionError(
                409,
                "Live position quantity changed since preview; preview again before writing",
            )
        reference = _reference_price(position)
        if reference is None:
            raise PositionActionError(409, "No live reference price is available for TP/SL validation")
        _validate_tp_sl_direction(
            pos_side=pos_side,
            reference=reference,
            tp_px=tp_price,
            sl_px=sl_price,
        )

        has_selector = any(value is not None for value in (quantity, notional_usd, fraction))
        if has_selector:
            spec = await _instrument_spec(adapter, inst_id, required=True)
            unit_notional = _unit_notional_usd(position, live_quantity, spec)
            resolved = resolve_reduce_quantity(
                live_quantity=live_quantity,
                unit_notional_usd=unit_notional,
                spec=spec,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                allow_below_min_remainder=True,
            )
            protection_quantity = resolved.quantity
        else:
            protection_quantity = live_quantity

        tp_text = _format_decimal(tp_price) if tp_price is not None else None
        sl_text = _format_decimal(sl_price) if sl_price is not None else None
        size = _format_decimal(protection_quantity)
        # Full-position protection uses the venue's position-bound form so
        # the order dies with the position instead of surviving a manual
        # close as an orphan. Partial protection stays quantity-based.
        close_position = protection_quantity == live_quantity
        allocations = await _allocations(db, account_id, inst_id, pos_side)
        request_details = {
            "source": source,
            "idempotencyKey": key,
            "instId": position.inst_id,
            "posSide": pos_side,
            "liveQuantity": _format_decimal(live_quantity),
            "quantity": size,
            "tpPx": tp_text,
            "slPx": sl_text,
            "reduceOnly": True,
            "closePosition": close_position,
            "allocations": allocations,
        }
        await _audit(
            db,
            action=f"{audit_action}_REQUESTED",
            account_id=account_id,
            details=request_details,
            user=user,
            request=request,
        )

        try:
            result_payload = await place_tp_sl(
                inst_id=position.inst_id,
                pos_side=pos_side,
                sz=size,
                tp_px=tp_text,
                sl_px=sl_text,
                td_mode=position.mgn_mode or account.margin_mode,
                close_position=close_position,
            )
        except NotImplementedError as exc:
            result = {
                "ok": False,
                "status": "unsupported",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "tpPx": tp_text,
                "slPx": sl_text,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "unsupported", "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(501, "This exchange adapter does not support TP/SL") from exc
        except Exception as exc:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "tpPx": tp_text,
                "slPx": sl_text,
            }
            try:
                await _audit(
                    db,
                    action=audit_action,
                    account_id=account_id,
                    details={**request_details, "status": "unknown", "result": result},
                    user=user,
                    request=request,
                )
            except Exception:
                await db.rollback()
            raise PositionActionError(
                502,
                "TP/SL could not be confirmed; verify open orders before retrying",
            ) from exc

        if result_payload.get("unsupported"):
            result = {
                "ok": False,
                "status": "unsupported",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "tpPx": tp_text,
                "slPx": sl_text,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "unsupported", "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(501, "This exchange adapter does not support TP/SL")
        if result_payload.get("ok") is not True:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": position.inst_id,
                "posSide": pos_side,
                "quantity": size,
                "tpPx": tp_text,
                "slPx": sl_text,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "unknown", "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(
                502,
                "TP/SL could not be confirmed; verify open orders before retrying",
            )

        result = {
            "ok": True,
            "status": "submitted",
            "accountId": account_id,
            "instId": position.inst_id,
            "posSide": pos_side,
            "quantity": size,
            "tpPx": tp_text,
            "slPx": sl_text,
            "tpOrderId": result_payload.get("tpOrderId"),
            "slOrderId": result_payload.get("slOrderId"),
            "reduceOnly": True,
            "closePosition": close_position,
            "refreshed": False,
        }
        await _audit(
            db,
            action=audit_action,
            account_id=account_id,
            details={**request_details, "status": "submitted", "result": result},
            user=user,
            request=request,
        )
        refresh = refresh_after_action or default_refresh_after_position_action
        result["refreshed"] = await refresh(db, account)
        return result


def _is_protection_order(order: OpenOrderEntry, inst_id: str, pos_side: PosSide) -> bool:
    if order.inst_id != inst_id:
        return False
    if str(order.category or "").strip().lower() not in _PROTECTION_CATEGORIES:
        return False
    side = str(order.position_side or "").strip().lower()
    return side in (pos_side, "both", "net", "")


async def cancel_position_tp_sl(
    db: AsyncSession,
    user: User,
    account_id: int,
    *,
    inst_id: str,
    pos_side: PosSide,
    confirm: bool = False,
    idempotency_key: Optional[str] = None,
    require_idempotency_key: bool = False,
    source: str = "mcp",
    audit_action: str = "MCP_CANCEL_ACCOUNT_POSITION_TP_SL",
    request: Any = None,
    adapter_provider: Optional[AdapterProvider] = None,
    refresh_after_action: Optional[RefreshHook] = None,
) -> dict[str, Any]:
    key = _validate_write_confirmation(
        confirm=confirm,
        idempotency_key=idempotency_key,
        require_idempotency_key=require_idempotency_key,
    )
    async with execution_lock():
        account = await get_position_account(db, account_id, user)
        completed, requested = await _find_idempotency_state(
            db,
            result_action=audit_action,
            account_id=account_id,
            user=user,
            idempotency_key=key,
        )
        if completed is not None:
            return _raise_for_replay(completed)
        if requested:
            raise PositionActionError(
                409,
                "A previous write with this idempotencyKey has an unknown outcome; reconcile before retrying",
            )

        adapter = await _adapter_for(db, account, adapter_provider)
        try:
            before = await adapter.get_open_orders_normalized()
        except Exception as exc:
            raise PositionActionError(502, "Unable to read live open orders") from exc
        protection_before = [order for order in before if _is_protection_order(order, inst_id, pos_side)]
        request_details = {
            "source": source,
            "idempotencyKey": key,
            "instId": inst_id,
            "posSide": pos_side,
            "protectionOrderIds": [order.order_id for order in protection_before],
        }
        if not protection_before:
            result = {
                "ok": True,
                "status": "no_orders",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "cancelled": False,
                "refreshed": False,
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "no_orders", "result": result},
                user=user,
                request=request,
            )
            return result

        await _audit(
            db,
            action=f"{audit_action}_REQUESTED",
            account_id=account_id,
            details=request_details,
            user=user,
            request=request,
        )
        try:
            await adapter.cancel_tp_sl(inst_id, pos_side)
            after = await adapter.get_open_orders_normalized()
        except Exception as exc:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "cancelled": False,
            }
            try:
                await _audit(
                    db,
                    action=audit_action,
                    account_id=account_id,
                    details={**request_details, "status": "unknown", "result": result},
                    user=user,
                    request=request,
                )
            except Exception:
                await db.rollback()
            raise PositionActionError(
                502,
                "TP/SL cancellation could not be confirmed; verify open orders before retrying",
            ) from exc

        remaining = [order for order in after if _is_protection_order(order, inst_id, pos_side)]
        if remaining:
            result = {
                "ok": False,
                "status": "unknown",
                "accountId": account_id,
                "instId": inst_id,
                "posSide": pos_side,
                "cancelled": False,
                "remainingOrderIds": [order.order_id for order in remaining],
            }
            await _audit(
                db,
                action=audit_action,
                account_id=account_id,
                details={**request_details, "status": "unknown", "result": result},
                user=user,
                request=request,
            )
            raise PositionActionError(
                502,
                "TP/SL cancellation could not be confirmed; verify open orders before retrying",
            )

        result = {
            "ok": True,
            "status": "cancelled",
            "accountId": account_id,
            "instId": inst_id,
            "posSide": pos_side,
            "cancelled": True,
            "cancelledOrderIds": [order.order_id for order in protection_before],
            "refreshed": False,
        }
        await _audit(
            db,
            action=audit_action,
            account_id=account_id,
            details={**request_details, "status": "cancelled", "result": result},
            user=user,
            request=request,
        )
        refresh = refresh_after_action or default_refresh_after_position_action
        result["refreshed"] = await refresh(db, account)
        return result


def safe_error_detail(exc: Exception) -> str:
    if isinstance(exc, PositionActionError):
        return exc.detail
    return redact_error_urls(str(exc))[:300] or exc.__class__.__name__
