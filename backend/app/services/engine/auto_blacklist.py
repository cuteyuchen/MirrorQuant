"""Automatic symbol blacklisting for unowned exposure on a follower account.

The feature is scoped to one binding at a time. A symbol becomes eligible when
the account has a non-zero position or a pending order on it while *no* binding
owns any quantity of that symbol. Blacklist entries exist only to isolate
current exposure: once the account holds no position and no pending order on
a symbol, its entry is removed immediately, whether it was added manually or
automatically (user rule, 2026-12-01).
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import AutoBlacklistEntry, CopyBinding, LeadSource, OrderIntent, PositionAllocation, TradingAccount, utcnow

logger = logging.getLogger("mirrorquant.auto_blacklist")

# Treat residual quantities below this as flat; matches the account-detail
# ownership view's dust tolerance.
_ZERO_TOLERANCE = Decimal("0.000001")


@dataclass(frozen=True)
class AutoBlacklistDecision:
    """Symbols to add to / remove from one binding's automatic blacklist."""

    add: tuple[str, ...]
    remove: tuple[str, ...]


def _parse_symbols(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item).strip().upper() for item in value if str(item).strip()]


def _symbol_key(value: str) -> str:
    """Collapse exchange and lead symbol spellings to one comparison key."""
    upper = (value or "").strip().upper()
    for suffix in ("-SWAP", "-PERP"):
        if upper.endswith(suffix):
            upper = upper[: -len(suffix)]
    return upper.replace("-", "").replace("_", "")


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _owned_total(allocation: Optional[PositionAllocation]) -> Decimal:
    if allocation is None:
        return Decimal("0")
    raw = allocation.owned_qty_exact if allocation.owned_qty_exact is not None else allocation.owned_qty
    number = _decimal(raw)
    return number if number is not None and number > 0 else Decimal("0")


def _position_qty(position: Any) -> Decimal:
    value = getattr(position, "pos", None)
    if value is None and isinstance(position, dict):
        # Exchange positions use ``pos``; lead snapshot positions use
        # ``qtyExact``/``qty``. Both must prove non-zero exposure.
        value = position.get("pos", position.get("qtyExact", position.get("qty", position.get("positionAmt"))))
    number = _decimal(value)
    return abs(number) if number is not None else Decimal("0")


def _field(item: Any, *names: str) -> str:
    for name in names:
        if isinstance(item, dict):
            value = item.get(name)
        else:
            value = getattr(item, name, None)
        if value:
            return str(value)
    return ""


def _position_side(item: Any) -> str:
    raw = _field(item, "pos_side", "posSide", "positionSide", "side").strip().upper()
    if raw in ("LONG", "SHORT"):
        return raw
    if raw == "BUY":
        return "LONG"
    if raw == "SELL":
        return "SHORT"
    return ""


def _is_reduce_only(item: Any) -> bool:
    value = getattr(item, "reduce_only", None)
    if value is None and isinstance(item, dict):
        value = item.get("reduceOnly", item.get("reduce_only"))
    return value is True


def _inst_id(item: Any) -> str:
    return _field(item, "inst_id", "instId", "symbol")


def _order_id(item: Any) -> str:
    return _field(
        item,
        "exchange_order_id", "order_id", "orderId", "ord_id", "ordId",
        "client_order_id", "clientOrderId", "clOrdId", "cl_ord_id",
    ).strip()


def _display_symbol(item: Any) -> str:
    """Prefer the lead-style symbol (BTCUSDT), not the exchange contract id."""
    return _field(item, "symbol", "inst_id", "instId").strip().upper()


def compute_auto_blacklist_changes(
    *,
    enabled: bool,
    current_blacklist: Sequence[str],
    auto_entries: Iterable[str],
    positions: Sequence[Any],
    open_orders: Sequence[Any],
    allocations: Sequence[PositionAllocation],
    lead_positions: Sequence[Any] = (),
    engine_order_ids: Iterable[str] = (),
) -> AutoBlacklistDecision:
    """Compute one reconciliation step without touching the database.

    ``allocations`` must be scoped to the whole account, not one binding: the
    rule is that the account's symbol has no follow attribution at all.

    A manual position that is aligned with the binding lead's current
    position (same symbol and same side) is not isolated: the follower is
    already mirroring the lead on that symbol, so blocking it would only
    prevent the engine from following the lead's next add. Quantity equality
    is not required; adoption aligns the ledger to the physical position.
    """
    if not enabled:
        return AutoBlacklistDecision(add=(), remove=())

    current_keys = {_symbol_key(item) for item in current_blacklist if _symbol_key(item)}
    auto_keys = {_symbol_key(item) for item in auto_entries if _symbol_key(item)}
    auto_keys &= current_keys  # safety: only markers still present are removable.

    owned_keys = {_symbol_key(allocation.inst_id) for allocation in allocations
                  if _owned_total(allocation) > _ZERO_TOLERANCE}

    physical: dict[str, str] = {}
    physical_sides: dict[str, set[str]] = {}
    for position in positions:
        inst_id = _inst_id(position)
        if not inst_id or _position_qty(position) <= _ZERO_TOLERANCE:
            continue
        key = _symbol_key(inst_id)
        if key:
            physical.setdefault(key, _display_symbol(position) or inst_id.strip().upper())
            side = _position_side(position)
            if side:
                physical_sides.setdefault(key, set()).add(side)

    lead_sides: dict[str, set[str]] = {}
    for position in lead_positions:
        inst_id = _inst_id(position)
        if not inst_id or _position_qty(position) <= _ZERO_TOLERANCE:
            continue
        key = _symbol_key(inst_id)
        side = _position_side(position)
        if key and side:
            lead_sides.setdefault(key, set()).add(side)

    aligned_keys = {
        key for key, sides in physical_sides.items()
        if sides & lead_sides.get(key, set())
    }

    # Orders the copy engine itself placed are not manual exposure: a resting
    # copy order has no allocation until it fills, and counting it here would
    # blacklist the very symbol the engine is following.
    engine_ids = {str(item).strip() for item in engine_order_ids if str(item).strip()}

    pending: dict[str, str] = {}
    for order in open_orders:
        inst_id = _inst_id(order)
        if not inst_id or _is_reduce_only(order):
            continue
        if _order_id(order) and _order_id(order) in engine_ids:
            continue
        key = _symbol_key(inst_id)
        if key:
            pending.setdefault(key, _display_symbol(order) or inst_id.strip().upper())

    # A resting non-reduce-only manual order can still create exposure that
    # conflicts with the next lead event, so it keeps the isolation in place.
    aligned_keys -= set(pending)

    exposed_keys = set(physical) | set(pending)
    unowned_keys = exposed_keys - owned_keys - aligned_keys

    add: list[str] = []
    for key in sorted(unowned_keys):
        if key in current_keys or key in auto_keys:
            continue
        symbol = physical.get(key) or pending.get(key) or key
        if _symbol_key(symbol) and symbol not in add:
            add.append(symbol)

    remove: list[str] = []
    for key in sorted(current_keys):
        if key in aligned_keys and key in auto_keys:
            remove.append(key)
            continue
        if key in physical or key in pending:
            continue
        # No isolating exposure remains: the entry goes away at once,
        # manual and automatic entries alike.
        remove.append(key)

    return AutoBlacklistDecision(add=tuple(add), remove=tuple(remove))


async def apply_auto_blacklist_changes(
    db: AsyncSession,
    binding: CopyBinding,
    *,
    decisions: AutoBlacklistDecision,
) -> AutoBlacklistDecision:
    """Persist decisions, keeping the JSON blacklist and marker table in sync.

    Removal no longer requires a marker row: an entry whose symbol has no
    remaining isolating exposure is dropped from the JSON blacklist, and its
    marker row is deleted when one exists. Automatic blacklist maintenance
    is deliberately silent: it updates state and logs only, and never
    becomes a user notification.
    """
    if not decisions.add and not decisions.remove:
        return decisions

    current = _parse_symbols(binding.symbol_blacklist_json)
    current_by_key = {_symbol_key(item): item for item in current if _symbol_key(item)}
    auto_rows = list((await db.scalars(select(AutoBlacklistEntry).where(
        AutoBlacklistEntry.binding_id == binding.id
    ))).all())
    auto_by_key = {_symbol_key(row.symbol): row for row in auto_rows if _symbol_key(row.symbol)}

    applied_add: list[str] = []
    applied_remove: list[str] = []

    for symbol in decisions.add:
        normalized = str(symbol).strip().upper()
        key = _symbol_key(normalized)
        if not normalized or not key or key in current_by_key:
            continue
        current.append(normalized)
        current_by_key[key] = normalized
        if key not in auto_by_key:
            row = AutoBlacklistEntry(binding_id=binding.id, symbol=normalized, added_at=utcnow())
            db.add(row)
            auto_by_key[key] = row
        applied_add.append(normalized)

    for symbol in decisions.remove:
        key = _symbol_key(symbol)
        if key not in current_by_key:
            continue
        current = [item for item in current if _symbol_key(item) != key]
        current_by_key.pop(key, None)
        row = auto_by_key.pop(key, None)
        if row is not None:
            await db.delete(row)
        applied_remove.append(str(symbol).strip().upper())

    if not applied_add and not applied_remove:
        return AutoBlacklistDecision(add=(), remove=())

    binding.symbol_blacklist_json = json.dumps(sorted(current_by_key.values()), ensure_ascii=False)

    for symbol in applied_add:
        logger.info(
            "Auto-blacklisted %s for binding %s: unowned position or open order",
            symbol, binding.id,
        )
    for symbol in applied_remove:
        logger.info(
            "Removed auto-blacklist entry %s for binding %s: flat, aligned with lead, or no isolating exposure",
            symbol, binding.id,
        )

    return AutoBlacklistDecision(add=tuple(applied_add), remove=tuple(applied_remove))


async def reconcile_auto_blacklist(
    db: AsyncSession,
    binding: CopyBinding,
    account: TradingAccount,
    *,
    positions: Sequence[Any],
    open_orders: Sequence[Any],
) -> AutoBlacklistDecision:
    """Load account-wide ownership and apply the pure decision for one binding."""
    if not bool(getattr(binding, "auto_blacklist_manual", True)):
        return AutoBlacklistDecision(add=(), remove=())

    # Only enabled bindings own followable exposure. A disabled binding's
    # frozen allocation must not make manual exposure look owned, otherwise
    # a manual add while stopped could later be treated as followable.
    allocations = list((await db.scalars(
        select(PositionAllocation)
        .join(CopyBinding, CopyBinding.id == PositionAllocation.binding_id)
        .where(
            PositionAllocation.account_id == account.id,
            CopyBinding.deleted_at.is_(None),
            CopyBinding.is_enabled.is_(True),
        )
    )).all())
    auto_rows = list((await db.scalars(select(AutoBlacklistEntry).where(
        AutoBlacklistEntry.binding_id == binding.id
    ))).all())

    lead_positions: list[Any] = []
    lead = await db.get(LeadSource, binding.lead_id) if binding.is_enabled else None
    if lead is not None:
        try:
            snapshot = json.loads(lead.snapshot_json or "{}")
        except (TypeError, ValueError):
            snapshot = {}
        if isinstance(snapshot, dict):
            meta = snapshot.get("openPositionsMeta") or {}
            as_of = meta.get("asOf") if isinstance(meta, dict) else None
            # Only a fresh lead snapshot may prove alignment; a stale snapshot
            # must not release isolation on a symbol the lead may have exited.
            if isinstance(as_of, (int, float)) and 0 <= int(time.time() * 1000) - int(as_of) <= 300_000:
                raw_positions = snapshot.get("openPositions")
                if isinstance(raw_positions, list):
                    lead_positions = raw_positions

    intent_rows = list((await db.scalars(select(OrderIntent).where(
        OrderIntent.account_id == account.id,
    ))).all())
    engine_order_ids = {
        str(value).strip()
        for row in intent_rows
        for value in (row.exchange_order_id, row.id)
        if value and str(value).strip()
    }

    decisions = compute_auto_blacklist_changes(
        enabled=True,
        current_blacklist=_parse_symbols(binding.symbol_blacklist_json),
        auto_entries=[row.symbol for row in auto_rows],
        positions=positions,
        open_orders=open_orders,
        allocations=allocations,
        lead_positions=lead_positions,
        engine_order_ids=engine_order_ids,
    )
    return await apply_auto_blacklist_changes(db, binding, decisions=decisions)
