"""Regressions for the 2026-11-22 allocation gate and public-lead position-diff follow.

- A disabled binding's frozen ledger must not block the live binding's opens,
  closes, or adoption (exec 158 BLOCKED_ALLOCATION_MISMATCH on 2026-11-22:
  frozen ZEC 0.673 from stopped binding #3 + live ZEC 0.842 = 1.515 > physical 0.842).
- An add that is already followed must not buy twice when the same increase
  arrives through both the order stream and the position-diff fast path
  (the order stream lags the public snapshot by ~2 minutes).
- The position-diff fast path must baseline on first sight and never backfill
  a pre-existing gap (user: do not auto-fill the missed ETH add).
"""
from datetime import datetime, timezone
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.core.database import get_session_factory
from app.core.security import CredentialVault
from app.models.domain import (
    BindingSourceProgress, CopyBinding, ExecutionRecord, LeadSource,
    OrderIntent, PositionAllocation, PositionGuardState, TradingAccount,
)
from app.services.adapters.base import BalanceInfo, ExchangePosition, InstrumentSpec, OrderBook, OrderResult
from app.services.dashboard_board import build_board
from app.services.engine.router import CopyRouter


NOW_MS = 2_000_000


class OfflineExchange:
    def __init__(self, fill=None, state="filled", price=100):
        self.orders = []
        self.fill, self.state, self.price = fill, state, price
        self.get_max_leverage = AsyncMock(return_value=100)
        self.ensure_leverage = AsyncMock(return_value=True)
        self.get_orderbook = AsyncMock(return_value=OrderBook([[99.9, 100]], [[100, 100]]))
        self.get_positions = AsyncMock(return_value=[
            ExchangePosition("BTCUSDT", "BTCUSDT", "long", "cross", 10, 10, 100, 0, 0, 1000, 10)
        ])
        self.get_usdt_balance = AsyncMock(return_value=BalanceInfo(
            eq=1000.0, avail_eq=1000.0, cash_bal=1000.0, upl=0.0, currency="USDT"))
        self.place_tp_sl = AsyncMock()
        self.cancel_tp_sl = AsyncMock()

    def resolve_symbol(self, symbol, instruments, symbol_map=None):
        inst_id = (symbol_map or {}).get(symbol, symbol)
        return inst_id, inst_id in instruments

    async def place_order(self, **order):
        self.orders.append(order)
        return OrderResult("exchange-id", order["cl_ord_id"])

    async def get_order(self, inst_id, ord_id=None, cl_ord_id=None):
        if not self.orders:
            return None
        order = self.orders[-1]
        return {"ordId": "exchange-id", "accFillSz": str(self.fill if self.fill is not None else order["sz"]),
                "avgPx": str(self.price), "state": self.state}


@pytest.fixture
async def trading(monkeypatch):
    monkeypatch.setattr("app.services.engine.router.time.time", lambda: NOW_MS / 1000)
    async with get_session_factory()() as db:
        lead = LeadSource(name="test lead", portfolio_id="test-portfolio")
        other_lead = LeadSource(name="other lead", portfolio_id="other-portfolio")
        account = TradingAccount(name="offline", exchange="binance", encrypted_credentials="offline-test-placeholder",
                                 api_key_masked="offline", usdt_equity=1000, avail_equity=1000, hwm_equity=1000,
                                 day_start_equity=1000)
        db.add_all([lead, other_lead, account])
        await db.flush()
        binding = CopyBinding(name="primary", lead_id=lead.id, account_id=account.id, max_instrument_leverage=100)
        other = CopyBinding(name="other", lead_id=other_lead.id, account_id=account.id)
        db.add_all([binding, other])
        await db.commit()
        spec = InstrumentSpec("BTCUSDT", Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
                              max_lvr=100, min_notional=Decimal("5"), max_sz=Decimal("1000"), market_max_sz=Decimal("1000"))
        pos = ExchangePosition("BTCUSDT", "BTCUSDT", "long", "cross", 10, 10, 100, 0, 0, 1000, 10)
        router = CopyRouter(CredentialVault())
        yield SimpleNamespace(db=db, lead=lead, account=account, binding=binding, other=other,
                              router=router, spec=spec, pos=pos)


async def seed_allocations(t, own_qty=1, other_qty=9, physical_qty=None):
    """Seed the primary allocation and the other binding's allocation; set physical."""
    own = PositionAllocation(binding_id=t.binding.id, account_id=t.account.id, inst_id="BTCUSDT",
                             pos_side="long", owned_qty=own_qty, entry_cost=own_qty * 100, opened_at_ms=100)
    other = PositionAllocation(binding_id=t.other.id, account_id=t.account.id, inst_id="BTCUSDT",
                               pos_side="long", owned_qty=other_qty, entry_cost=other_qty * 100)
    t.db.add_all([own, other])
    await t.db.commit()
    qty = own_qty + other_qty if physical_qty is None else physical_qty
    t.pos.pos = t.pos.avail_pos = qty
    t.pos.notional_usd = qty * 100
    return own, other


async def run_batch(t, exchange, side="SELL", qty=1, remaining=0, event="test-event",
                    position_side="LONG", avg_price="100", positions=None, my_equity=1000,
                    time_ms=NOW_MS - 150_000, lead_margin_balance=1000):
    batch = {"symbol": "BTCUSDT", "side": side, "positionSide": position_side, "qty": str(qty),
             "avgPrice": avg_price, "notional": str(Decimal(str(qty)) * 100), "_event_id": event,
             "startTime": time_ms, "endTime": time_ms}
    is_open = (side, position_side) in (("BUY", "LONG"), ("SELL", "SHORT"))
    if not is_open and not t.lead.snapshot_json:
        snapshot = {"profile": {"marginBalance": 1000}, "openPositions": (
            [{"symbol": "BTCUSDT", "positionSide": position_side, "qty": remaining, "qtyExact": str(remaining)}]
            if remaining else []),
            "openPositionsMeta": {"source": "api", "authoritative": True, "complete": True,
                                  "positionShow": True, "asOf": NOW_MS}}
        t.lead.snapshot_json = json.dumps(snapshot)
        await t.db.commit()
    await t.router._execute_batch_for_binding(
        t.db, t.binding, t.lead, t.account, exchange, batch,
        lead_margin_balance=lead_margin_balance,
        active_lead_positions={f"BTCUSDT_{position_side}": remaining}, my_equity=my_equity,
        positions=positions if positions is not None else ([] if is_open else [t.pos]),
        instruments={"BTCUSDT": t.spec}, global_kill=False,
        notify_cfg={}, resilience_cfg=None, risk_defaults=None,
    )
    await t.db.commit()


async def execution_statuses(t):
    rows = (await t.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.binding_id == t.binding.id))).all()
    return [row.status for row in rows]


def public_snapshot(lead_qty):
    """Authoritative fresh public-leader snapshot with one LONG BTCUSDT leg.

    Shape mirrors production: source/positionShow live in openPositionsMeta,
    NOT in the top-level meta (which only carries generatedAt/detailOk).
    A regression here caught the 2026-11-22 bug where the fast path read the
    top-level meta and never ran in production.
    """
    return {
        "meta": {"generatedAt": NOW_MS, "detailOk": True},
        "profile": {"marginBalance": 1000},
        "openPositionsMeta": {"source": "api", "positionShow": True, "asOf": NOW_MS,
                              "complete": True, "authoritative": True},
        "openPositions": [{"symbol": "BTCUSDT", "positionSide": "LONG", "qty": lead_qty,
                           "qtyExact": str(lead_qty), "markPrice": 100, "currentPrice": 100}],
    }


async def run_position_diff(t, exchange, snapshot, lead_qty):
    active = {f"BTCUSDT_LONG": Decimal(str(lead_qty))}
    await t.router._follow_position_diffs(
        t.db, t.binding, t.lead, t.account, exchange, {"BTCUSDT": t.spec}, snapshot,
        active, 1000, {}, None, None)
    await t.db.commit()


async def test_disabled_binding_frozen_allocation_does_not_block_open(trading):
    # 停用绑定的冻结账本（9 张）不在实盘上：实盘 0 张，主绑定也 0 张。
    # 修之前 claimed=9 > physical=0 会 BLOCKED_ALLOCATION_MISMATCH。
    # 主绑定 0 张是为了让已跟足保护不抢先跳过（目标 1 张、缺口 1 张）。
    t = trading
    await seed_allocations(t, own_qty=0, other_qty=9, physical_qty=0)
    t.other.is_enabled = False
    await t.db.commit()
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, positions=[t.pos])
    assert "BLOCKED_ALLOCATION_MISMATCH" not in await execution_statuses(t)
    assert len(exchange.orders) == 1


async def test_enabled_binding_frozen_allocation_still_blocks_open(trading):
    # 对照：对方绑定仍启用时，账实不符仍应拦截（门本身没被拆掉）。
    t = trading
    await seed_allocations(t, own_qty=0, other_qty=9, physical_qty=0)
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, positions=[t.pos])
    assert "BLOCKED_ALLOCATION_MISMATCH" in await execution_statuses(t)
    assert len(exchange.orders) == 0


async def test_disabled_binding_frozen_allocation_does_not_block_close(trading):
    # 平仓 reserved 同样只算启用中绑定：实盘 1 张只够主绑定的 1 张，
    # 停用绑定的 9 张冻结账本不再占用预留。
    t = trading
    await seed_allocations(t, own_qty=1, other_qty=9, physical_qty=1)
    t.other.is_enabled = False
    await t.db.commit()
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="SELL", qty=1, remaining=0)
    assert "BLOCKED_ALLOCATION_DEFICIT" not in await execution_statuses(t)
    assert len(exchange.orders) == 1


async def test_enabled_binding_frozen_allocation_still_blocks_close(trading):
    # 对照：对方绑定仍启用时，平仓预留不足仍应拦截。
    t = trading
    await seed_allocations(t, own_qty=1, other_qty=9, physical_qty=1)
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="SELL", qty=1, remaining=0)
    assert "BLOCKED_ALLOCATION_DEFICIT" in await execution_statuses(t)
    assert len(exchange.orders) == 0


async def test_already_followed_add_is_skipped(trading):
    # 账上已跟足目标量（带单 1 张、我方 1 张），同一加仓再到时直接跳过，不重复买。
    t = trading
    await seed_allocations(t, own_qty=1, other_qty=0, physical_qty=1)
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, positions=[t.pos])
    assert "SKIPPED_ALREADY_FOLLOWED" in await execution_statuses(t)
    assert len(exchange.orders) == 0


async def test_partial_add_is_capped_to_residual(trading):
    # 带单 1 张、我方已有 0.5 张：加仓事件按 1 张算，但只补差额 0.5 张。
    t = trading
    await seed_allocations(t, own_qty=Decimal("0.5"), other_qty=0, physical_qty=Decimal("0.5"))
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, positions=[t.pos])
    assert len(exchange.orders) == 1
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("0.5")


async def test_position_diff_first_run_baselines_without_trading(trading):
    # 快照快路首次见到品种只建基线、不交易（不上线前已存在的缺口）。
    t = trading
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(1), 1)
    assert len(exchange.orders) == 0
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress is not None and progress.cumulative_qty == "1"


async def test_position_diff_does_not_backfill_existing_gap(trading):
    # 基线已建（带单 1 张），我方 0 张：带单没动之前快路不补旧缺口。
    t = trading
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(1), 1)
    await run_position_diff(t, exchange, public_snapshot(1), 1)
    assert len(exchange.orders) == 0


async def test_position_diff_increase_trades_delta_and_late_order_event_is_skipped(trading):
    # 带单 1→2 张：快路按增量买 1 张；滞后到达的订单流事件（同一次加仓）
    # 因账上已跟足而跳过，不重复买入。
    t = trading
    await seed_allocations(t, own_qty=1, other_qty=0, physical_qty=1)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(1), 1)
    assert len(exchange.orders) == 0
    await run_position_diff(t, exchange, public_snapshot(2), 2)
    assert len(exchange.orders) == 1
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("1")
    # 快路成交后实盘也涨到 2 张，否则账实门会先拦住后面的订单流事件。
    t.pos.pos = t.pos.avail_pos = 2
    t.pos.notional_usd = 200
    await run_batch(t, exchange, side="BUY", qty=1, remaining=2, positions=[t.pos],
                    event="late-order-event")
    assert len(exchange.orders) == 1
    assert "SKIPPED_ALREADY_FOLLOWED" in await execution_statuses(t)

async def _publish_snapshot_for_exit(t, snapshot):
    """Mirror production: the orchestrator publishes the snapshot to the lead
    row and process_lead_events sets snapshot_admission before the fast path
    runs, so _validate_exit_source can prove the exit against fresh data."""
    t.lead.snapshot_json = json.dumps(snapshot)
    t.db.info["snapshot_admission"] = (t.lead, snapshot)
    await t.db.commit()


def _empty_snapshot():
    return {
        "meta": {"generatedAt": NOW_MS, "detailOk": True},
        "profile": {"marginBalance": 1000},
        "openPositionsMeta": {"source": "api", "positionShow": True, "asOf": NOW_MS,
                              "complete": True, "authoritative": True},
        "openPositions": [],
    }


async def test_position_diff_reduce_follows_lead_percentage(trading):
    # 带单 10→6 张：快路按持仓百分比减，我方 10 张减 4 张到 6 张。
    # 不等订单流（订单流滞后约 2 分钟）。
    t = trading
    await seed_allocations(t, own_qty=10, other_qty=0, physical_qty=10)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(10), 10)
    assert len(exchange.orders) == 0
    snapshot = public_snapshot(6)
    await _publish_snapshot_for_exit(t, snapshot)
    await run_position_diff(t, exchange, snapshot, 6)
    assert len(exchange.orders) == 1
    assert exchange.orders[0]["side"].upper() == "SELL"
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("4")
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress.cumulative_qty == "6"


async def test_position_diff_full_close_when_qty_zero_in_snapshot(trading):
    # 带单 10→0 张（快照里持仓量为 0）：快路全平我方 10 张。
    t = trading
    await seed_allocations(t, own_qty=10, other_qty=0, physical_qty=10)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(10), 10)
    snapshot = public_snapshot(0)
    await _publish_snapshot_for_exit(t, snapshot)
    await run_position_diff(t, exchange, snapshot, 0)
    assert len(exchange.orders) == 1
    assert exchange.orders[0]["side"].upper() == "SELL"
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("10")
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress.cumulative_qty == "0"


async def test_position_diff_full_close_when_position_missing_from_snapshot(trading):
    # 带单平仓后品种直接从快照消失：快路全平我方 10 张，基线清零。
    t = trading
    await seed_allocations(t, own_qty=10, other_qty=0, physical_qty=10)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(10), 10)
    snapshot = _empty_snapshot()
    await _publish_snapshot_for_exit(t, snapshot)
    await run_position_diff(t, exchange, snapshot, 0)
    assert len(exchange.orders) == 1
    assert exchange.orders[0]["side"].upper() == "SELL"
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("10")
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress.cumulative_qty == "0"


async def test_position_diff_reduce_already_done_by_order_flow_is_noop(trading):
    # 订单流已先把我方减到 6 张：快路只把基线跟进到 6，不重复下单。
    t = trading
    await seed_allocations(t, own_qty=6, other_qty=0, physical_qty=6)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(10), 10)
    snapshot = public_snapshot(6)
    await _publish_snapshot_for_exit(t, snapshot)
    await run_position_diff(t, exchange, snapshot, 6)
    assert len(exchange.orders) == 0
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress.cumulative_qty == "6"


async def test_position_diff_reduce_twice_to_same_qty_is_not_replayed(trading):
    # 同一减仓目标重复出现（快照重放）：第一次减 4 张，第二次不再下单。
    t = trading
    await seed_allocations(t, own_qty=10, other_qty=0, physical_qty=10)
    exchange = OfflineExchange()
    await run_position_diff(t, exchange, public_snapshot(10), 10)
    snapshot = public_snapshot(6)
    await _publish_snapshot_for_exit(t, snapshot)
    await run_position_diff(t, exchange, snapshot, 6)
    assert len(exchange.orders) == 1
    # 快路成交后实盘降到 6 张，否则账实门会拦住后面的处理。
    t.pos.pos = t.pos.avail_pos = 6
    t.pos.notional_usd = 600
    await run_position_diff(t, exchange, snapshot, 6)
    assert len(exchange.orders) == 1


async def test_guard_skip_record_is_not_rewritten_every_cycle(trading):
    # 1.3.19：持仓差额路径的风控结论（已跟足/低于最小量）没有投递事件，
    # 1.3.17 只压了钉钉通知，执行记录仍每轮写一条，执行记录页刷屏
    #（2026-11-23 实测 10 分钟 28 条 SKIPPED_ALREADY_FOLLOWED）。
    # 同一明细 24 小时内只记一条；明细变化才记新条；真实成交永不去重。
    t = trading
    details = "Owned 1.23 already covers target 1.2122 for lead qty 78.46"
    await t.router._record_execution(
        t.db, t.binding, t.lead, t.account, "SNDKUSDT", "SNDKUSDT", "BUY", "LONG",
        "OPEN_LONG", "SKIPPED_ALREADY_FOLLOWED", 78.46, 85.38, 6700.0,
        my_price=83.88, details=details, notify_cfg=None)
    await t.router._record_execution(
        t.db, t.binding, t.lead, t.account, "SNDKUSDT", "SNDKUSDT", "BUY", "LONG",
        "OPEN_LONG", "SKIPPED_ALREADY_FOLLOWED", 78.46, 85.38, 6700.0,
        my_price=83.88, details=details, notify_cfg=None)
    await t.router._record_execution(
        t.db, t.binding, t.lead, t.account, "SNDKUSDT", "SNDKUSDT", "BUY", "LONG",
        "OPEN_LONG", "SKIPPED_ALREADY_FOLLOWED", 78.46, 85.38, 6700.0,
        my_price=83.88, details=details, notify_cfg=None)
    rows = (await t.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.binding_id == t.binding.id,
        ExecutionRecord.status == "SKIPPED_ALREADY_FOLLOWED"))).all()
    assert len(rows) == 1
    # 明细变化（带单加仓到 90）：新情况，记新条。
    await t.router._record_execution(
        t.db, t.binding, t.lead, t.account, "SNDKUSDT", "SNDKUSDT", "BUY", "LONG",
        "OPEN_LONG", "SKIPPED_ALREADY_FOLLOWED", 90.0, 85.38, 7684.2,
        my_price=83.88,
        details="Owned 1.23 already covers target 1.3939 for lead qty 90.0",
        notify_cfg=None)
    rows = (await t.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.binding_id == t.binding.id,
        ExecutionRecord.status == "SKIPPED_ALREADY_FOLLOWED"))).all()
    assert len(rows) == 2
    # 真实成交不去重：同一明细连记两条 EXECUTED。
    for _ in range(2):
        await t.router._record_execution(
            t.db, t.binding, t.lead, t.account, "SNDKUSDT", "SNDKUSDT", "BUY", "LONG",
            "OPEN_LONG", "EXECUTED", 78.46, 85.38, 6700.0,
            my_qty=0.5, my_price=83.88, my_notional=41.94,
            details="Bought 0.5", notify_cfg=None, order_id=None)
    rows = (await t.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.binding_id == t.binding.id,
        ExecutionRecord.status == "EXECUTED"))).all()
    assert len(rows) == 2


async def test_locked_cycle_ratio_equity_drop_1000_to_800_board_aligned_add_incremental_and_reduce_by_pct(trading):
    # 回归：权益从 1000 降到 800（其他仓亏损）时：
    # 1) 带单量不变 -> 已有仓位在看板与路由均判对齐，不误报偏离也不重复补/减；
    # 2) 带单加仓 +1 -> 只按当时权益 800 对增量下单 0.8 并更新锁定应有量为 1.8；
    # 3) 带单减仓 50% (2->1) -> 继续严格按持仓百分比减 0.9（留 0.9），不受权益降为 800 干扰；
    # 4) 带单全平 -> 仓位清零且锁定字段重置为 None。
    t = trading
    now_dt = datetime.fromtimestamp(NOW_MS / 1000, tz=timezone.utc)
    t.binding.enable_circuit_breaker = False
    t.lead.status = "running"
    t.lead.last_sync_at = now_dt
    t.account.status = "connected"
    t.account.last_sync_at = now_dt

    def sync_account(eq: float, qty: float) -> None:
        t.account.usdt_equity = eq
        t.account.avail_equity = eq
        t.account.risk_equity_json = json.dumps({"assets": {
            "USDT": {"equity": eq, "available": eq, "hwm": 1000, "day_start": 1000, "date": "1970-01-01"},
        }})
        t.pos.pos = t.pos.avail_pos = qty
        t.pos.notional_usd = qty * 100
        t.account.positions_json = json.dumps([{
            "instId": "BTCUSDT", "symbol": "BTCUSDT", "posSide": "long",
            "pos": qty, "avgPx": 100, "markPrice": 100, "notionalUsd": qty * 100, "upl": 0,
        }] if qty > 0 else [])

    def full_snapshot(lead_qty: float):
        snap = public_snapshot(lead_qty) if lead_qty > 0 else _empty_snapshot()
        snap["meta"]["orderHistoryComplete"] = True
        snap["profile"]["positionShow"] = True
        return snap

    sync_account(1000.0, 0.0)
    exchange = OfflineExchange()
    exchange.get_positions = AsyncMock(side_effect=lambda: [t.pos] if t.pos.pos > 0 else [])
    equity_state = {"eq": 1000.0}
    exchange.get_usdt_balance = AsyncMock(side_effect=lambda: BalanceInfo(
        eq=equity_state["eq"], avail_eq=equity_state["eq"], cash_bal=equity_state["eq"], upl=0.0, currency="USDT"))

    # 1. 新开仓（权益 1000）：买 1 BTC 并锁定比例与应有量
    snap1 = full_snapshot(1)
    await _publish_snapshot_for_exit(t, snap1)
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, event="open-1000", positions=[], my_equity=1000)
    assert len(exchange.orders) == 1
    assert Decimal(str(exchange.orders[0]["sz"])) == Decimal("1")
    alloc = await t.db.scalar(select(PositionAllocation).where(
        PositionAllocation.binding_id == t.binding.id,
        PositionAllocation.inst_id == "BTCUSDT",
        PositionAllocation.pos_side == "long"))
    assert alloc.owned_qty_exact == "1"
    assert alloc.expected_qty_exact == "1"
    assert alloc.lead_qty_exact == "1"
    assert alloc.cycle_ratio_exact == "1"

    sync_account(1000.0, 1.0)
    await t.db.commit()
    await run_position_diff(t, exchange, snap1, 1)
    assert len(exchange.orders) == 1

    # 2. 权益降为 800、带单量仍是 1：看板仍判对齐，重复事件/权益升到 1200 也触发已跟足跳过
    equity_state["eq"] = 800.0
    sync_account(800.0, 1.0)
    await t.db.commit()
    mine = (await build_board(t.db, now=now_dt))["leads"][0]["positions"][0]["mine"][0]
    assert mine["state"] == "aligned"
    assert mine["qty"] == 1
    assert mine["expectedQty"] == 1
    assert mine["reason"] is None

    await run_position_diff(t, exchange, snap1, 1)
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, event="dup-at-800", positions=[t.pos], my_equity=800)
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, event="dup-at-1200", positions=[t.pos], my_equity=1200)
    assert len(exchange.orders) == 1
    assert "SKIPPED_ALREADY_FOLLOWED" in await execution_statuses(t)

    # 3. 权益为 800 时带单加仓 1 -> 2：只对增量 1 用当前权益 800 算得 0.8，总应有量更新为 1.8
    snap2 = full_snapshot(2)
    await _publish_snapshot_for_exit(t, snap2)
    await run_position_diff(t, exchange, snap2, 2)
    assert len(exchange.orders) == 2
    assert Decimal(str(exchange.orders[1]["sz"])) == Decimal("0.8")
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "1.8"
    assert alloc.expected_qty_exact == "1.8"
    assert alloc.lead_qty_exact == "2"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.9")
    progress = await t.db.get(BindingSourceProgress, (t.binding.id, "posdiff:BTCUSDT:LONG"))
    assert progress.cumulative_qty == "2"

    sync_account(800.0, 1.8)
    await t.db.commit()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=2, event="late-add-stream", positions=[t.pos], my_equity=800)
    assert len(exchange.orders) == 2
    mine = (await build_board(t.db, now=now_dt))["leads"][0]["positions"][0]["mine"][0]
    assert mine["state"] == "aligned"
    assert mine["qty"] == pytest.approx(1.8)
    assert mine["expectedQty"] == pytest.approx(1.8)

    # 4. 权益仍为 800 时带单减仓 50% (2 -> 1)：严格按持仓百分比减 0.9，留 0.9 且保持对齐
    snap_reduce = full_snapshot(1)
    await _publish_snapshot_for_exit(t, snap_reduce)
    await run_position_diff(t, exchange, snap_reduce, 1)
    assert len(exchange.orders) == 3
    assert exchange.orders[2]["side"].upper() == "SELL"
    assert Decimal(str(exchange.orders[2]["sz"])) == Decimal("0.9")
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "0.9"
    assert alloc.expected_qty_exact == "0.9"
    assert alloc.lead_qty_exact == "1"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.9")
    await t.db.refresh(progress)
    assert progress.cumulative_qty == "1"

    sync_account(800.0, 0.9)
    await t.db.commit()
    await run_position_diff(t, exchange, snap_reduce, 1)
    assert len(exchange.orders) == 3
    mine = (await build_board(t.db, now=now_dt))["leads"][0]["positions"][0]["mine"][0]
    assert mine["state"] == "aligned"
    assert mine["qty"] == pytest.approx(0.9)
    assert mine["expectedQty"] == pytest.approx(0.9)

    # 5. 带单全平（1 -> 0）：清空持仓并重置锁定字段
    snap_empty = full_snapshot(0)
    await _publish_snapshot_for_exit(t, snap_empty)
    await run_position_diff(t, exchange, snap_empty, 0)
    assert len(exchange.orders) == 4
    assert exchange.orders[3]["side"].upper() == "SELL"
    assert Decimal(str(exchange.orders[3]["sz"])) == Decimal("0.9")
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "0"
    assert alloc.expected_qty_exact is None
    assert alloc.lead_qty_exact is None
    assert alloc.cycle_ratio_exact is None
    await t.db.refresh(progress)
    assert progress.cumulative_qty == "0"


async def test_add_fill_updates_cycle_ratio_using_actual_filled_delta_not_planned_qty(trading):
    # 加仓成交用实际成交量 delta 更新累计，不按计划 expected_delta_qty 更新，
    # 且不以 event_lead_after - locked_lead 估算带单增量；多段部分成交不重复累加 lead_delta。
    t = trading
    t.binding.enable_circuit_breaker = False
    await t.db.commit()
    exchange = OfflineExchange()
    await run_batch(t, exchange, side="BUY", qty=1, remaining=1, event="open-1", positions=[], my_equity=1000)
    alloc = await t.db.scalar(select(PositionAllocation).where(
        PositionAllocation.binding_id == t.binding.id,
        PositionAllocation.inst_id == "BTCUSDT",
        PositionAllocation.pos_side == "long"))
    assert alloc.expected_qty_exact == "1"
    assert alloc.lead_qty_exact == "1"
    assert alloc.cycle_ratio_exact == "1"

    # 权益降为 800，带单加仓 1（计划下单 0.8），交易所部分成交 0.5：
    # 实际累计跟单量 = 1 + 0.5 = 1.5，累计带单量 = 1 + 1 = 2，锁定比例 = 0.75。
    t.pos.pos = t.pos.avail_pos = 1
    t.pos.notional_usd = 100
    partial_ex = OfflineExchange(fill="0.5", state="filled")
    await run_batch(t, partial_ex, side="BUY", qty=1, remaining=2, event="add-partial",
                    positions=[t.pos], my_equity=800)
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "1.5"
    assert alloc.expected_qty_exact == "1.5"
    assert alloc.lead_qty_exact == "2"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.75")

    # 限价单分两段部分成交（0.3 -> 0.7）：首段计入 lead_delta=1，二段只追加实际 delta=0.4。
    t.binding.slippage_action = "limit"
    await t.db.commit()
    t.pos.pos = t.pos.avail_pos = 1.5
    t.pos.notional_usd = 150
    resting_ex = OfflineExchange(fill="0", state="new")
    resting_ex.get_orderbook = AsyncMock(return_value=OrderBook([[102.9, 100]], [[103.0, 100]]))
    await run_batch(t, resting_ex, side="BUY", qty=1, remaining=3, event="add-limit-2step",
                    positions=[t.pos], my_equity=800)
    resting_ex.fill, resting_ex.state = "0.3", "partially_filled"
    assert await t.router.reconcile_pending_orders(t.db, t.account, resting_ex, {"BTCUSDT": t.spec}) is True
    await t.db.refresh(alloc)
    assert alloc.expected_qty_exact == "1.8"
    assert alloc.lead_qty_exact == "3"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.6")

    resting_ex.fill, resting_ex.state = "0.7", "filled"
    assert await t.router.reconcile_pending_orders(t.db, t.account, resting_ex, {"BTCUSDT": t.spec}) is True
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "2.2"
    assert alloc.expected_qty_exact == "2.2"
    assert alloc.lead_qty_exact == "3"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2.2") / Decimal("3")

    # 减仓成交保持锁定比例不变，并维持 expected / lead == cycle_ratio。
    t.pos.pos = t.pos.avail_pos = 2.2
    t.pos.notional_usd = 220
    close_ex = OfflineExchange()
    t.lead.snapshot_json = json.dumps({
        "profile": {"marginBalance": 1000},
        "openPositions": [{"symbol": "BTCUSDT", "positionSide": "LONG", "qty": 1.5, "qtyExact": "1.5"}],
        "openPositionsMeta": {"source": "api", "authoritative": True, "complete": True,
                              "positionShow": True, "asOf": NOW_MS},
    })
    await t.db.commit()
    await run_batch(t, close_ex, side="SELL", qty=1.5, remaining=1.5, event="reduce-half")
    await t.db.refresh(alloc)
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2.2") / Decimal("3")
    assert Decimal(alloc.expected_qty_exact) / Decimal(alloc.lead_qty_exact) == Decimal(alloc.cycle_ratio_exact)


async def test_unfilled_canceled_add_enters_cycle_ratio_denominator_and_ignores_duplicate_confirmation(trading):
    # 回归（PEPE 实盘场景）：
    # 1) 第一笔加仓终态零成交被取消（owned==0），lead_delta_qty 计入分母，expected/ratio 保持为空；
    # 2) 零成交终态重复进入 _apply_intent_info 不重复累加分母；
    # 3) 第二笔成交（was_zero 首笔成交）保留第一笔未成交分母：ratio = 实际成交量 / 两笔 lead_delta 之和；
    # 4) 后续持仓中再来一笔零成交取消（含部分成交后撤单场景）分母不重复计入；
    # 5) 后续减仓后 cycle_ratio_exact 不变且 expected / lead == cycle_ratio_exact。
    t = trading
    t.binding.enable_circuit_breaker = False
    await t.db.commit()

    # 1. 第一笔开仓/加仓被取消、零成交（lead_delta=2）
    canceled_first = OfflineExchange(fill="0", state="canceled")
    await run_batch(t, canceled_first, side="BUY", qty=2, remaining=2, event="open-unfilled-1",
                    positions=[], my_equity=1000)
    alloc = await t.db.scalar(select(PositionAllocation).where(
        PositionAllocation.binding_id == t.binding.id,
        PositionAllocation.inst_id == "BTCUSDT",
        PositionAllocation.pos_side == "long"))
    assert alloc is not None
    assert alloc.owned_qty_exact == "0"
    assert alloc.lead_qty_exact == "2"
    assert alloc.expected_qty_exact is None
    assert alloc.cycle_ratio_exact is None

    # 零成交终态重复确认：不应重复累加 lead_qty_exact
    first_intent = await t.db.get(OrderIntent, canceled_first.orders[0]["cl_ord_id"])
    assert first_intent.state == "CANCELED"
    await t.router._apply_intent_info(
        t.db, first_intent,
        {"ordId": "exchange-id", "accFillSz": "0", "avgPx": "100", "state": "canceled"},
        t.spec,
    )
    await t.db.refresh(alloc)
    assert alloc.lead_qty_exact == "2"
    assert alloc.expected_qty_exact is None
    assert alloc.cycle_ratio_exact is None

    # 2. 第二笔加仓（lead_delta=3，权益 800 计划 2.4，实际成交 1.5）：
    # was_zero 首笔成交不能清掉第一笔的 lead_delta=2，分母应为 2 + 3 = 5，锁定比例 = 1.5 / 5 = 0.3。
    filled_second = OfflineExchange(fill="1.5", state="filled")
    await run_batch(t, filled_second, side="BUY", qty=3, remaining=5, event="add-filled-2",
                    positions=[], my_equity=800)
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "1.5"
    assert alloc.expected_qty_exact == "1.5"
    assert alloc.lead_qty_exact == "5"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.3")
    assert alloc.generation == 1
    guard = await t.db.scalar(select(PositionGuardState).where(
        PositionGuardState.binding_id == t.binding.id,
        PositionGuardState.inst_id == "BTCUSDT",
        PositionGuardState.pos_side == "long"))
    assert guard is not None

    # 3. 持仓状态下再有一笔零成交取消（lead_delta=1）：分母 5 -> 6，expected 不变（1.5），比例 1.5 / 6 = 0.25。
    t.pos.pos = t.pos.avail_pos = 1.5
    t.pos.notional_usd = 150
    canceled_third = OfflineExchange(fill="0", state="canceled")
    await run_batch(t, canceled_third, side="BUY", qty=1, remaining=6, event="add-unfilled-3",
                    positions=[t.pos], my_equity=800)
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "1.5"
    assert alloc.expected_qty_exact == "1.5"
    assert alloc.lead_qty_exact == "6"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.25")

    # 再次重入该终态零成交确认，分母仍保持 6
    third_intent = await t.db.get(OrderIntent, canceled_third.orders[0]["cl_ord_id"])
    await t.router._apply_intent_info(
        t.db, third_intent,
        {"ordId": "exchange-id", "accFillSz": "0", "avgPx": "100", "state": "canceled"},
        t.spec,
    )
    await t.db.refresh(alloc)
    assert alloc.lead_qty_exact == "6"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("0.25")

    # 4. 限价单先部分成交（0.5）后超时撤单（终态时 delta==0、prior==0.5）：
    # lead_delta=1.5 只在首段成交时计入一次，撤单终态不得重复累加分母。
    t.binding.slippage_action = "limit"
    await t.db.commit()
    resting_ex = OfflineExchange(fill="0", state="new")
    resting_ex.get_orderbook = AsyncMock(return_value=OrderBook([[102.9, 100]], [[103.0, 100]]))
    await run_batch(t, resting_ex, side="BUY", qty=1.5, remaining=7.5, event="add-partial-then-cancel-4",
                    positions=[t.pos], my_equity=800)
    resting_ex.fill, resting_ex.state = "0.5", "partially_filled"
    assert await t.router.reconcile_pending_orders(t.db, t.account, resting_ex, {"BTCUSDT": t.spec}) is True
    await t.db.refresh(alloc)
    assert alloc.expected_qty_exact == "2"
    assert alloc.lead_qty_exact == "7.5"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2") / Decimal("7.5")

    resting_ex.fill, resting_ex.state = "0.5", "canceled"
    limit_intent = await t.db.get(OrderIntent, resting_ex.orders[0]["cl_ord_id"])
    await t.router._apply_intent_info(
        t.db, limit_intent,
        {"ordId": "exchange-id", "accFillSz": "0.5", "avgPx": "100", "state": "canceled"},
        t.spec,
    )
    await t.db.refresh(alloc)
    assert alloc.lead_qty_exact == "7.5"
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2") / Decimal("7.5")

    # 5. 后续减仓（7.5 -> 3.75，减仓 50%）：锁定比例保持不变，且 expected / lead == cycle_ratio_exact。
    t.pos.pos = t.pos.avail_pos = 2
    t.pos.notional_usd = 200
    close_ex = OfflineExchange()
    t.lead.snapshot_json = json.dumps({
        "profile": {"marginBalance": 1000},
        "openPositions": [{"symbol": "BTCUSDT", "positionSide": "LONG", "qty": 3.75, "qtyExact": "3.75"}],
        "openPositionsMeta": {"source": "api", "authoritative": True, "complete": True,
                              "positionShow": True, "asOf": NOW_MS},
    })
    await t.db.commit()
    await run_batch(t, close_ex, side="SELL", qty=3.75, remaining=3.75, event="reduce-half-after-unfilled",
                    time_ms=NOW_MS - 50_000)
    await t.db.refresh(alloc)
    assert len(close_ex.orders) == 1
    assert alloc.owned_qty_exact == "1"
    assert Decimal(alloc.expected_qty_exact) == Decimal("1")
    assert Decimal(alloc.lead_qty_exact) == Decimal("3.75")
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2") / Decimal("7.5")
    assert Decimal(alloc.expected_qty_exact) / Decimal(alloc.lead_qty_exact) == Decimal(alloc.cycle_ratio_exact)

    # 6. reduce_only=True 零成交取消不计入分母；全平清锁后下个周期重新计数。
    reduce_zero_intent = OrderIntent(
        id="mq-reduce-zero", binding_id=t.binding.id, account_id=t.account.id,
        inst_id="BTCUSDT", pos_side="long", source_event_id="reduce-zero-evt",
        state="SUBMITTING", requested_qty="0.5", filled_qty="0", avg_px="0",
        reduce_only=True, target_usd="50", source_time_ms=NOW_MS - 40_000,
        lead_delta_qty="1.5",
    )
    t.db.add(reduce_zero_intent)
    await t.db.commit()
    await t.router._apply_intent_info(
        t.db, reduce_zero_intent,
        {"ordId": "exchange-id", "accFillSz": "0", "avgPx": "100", "state": "canceled"},
        t.spec,
    )
    await t.db.refresh(alloc)
    assert Decimal(alloc.lead_qty_exact) == Decimal("3.75")
    assert Decimal(alloc.cycle_ratio_exact) == Decimal("2") / Decimal("7.5")

    t.pos.pos = t.pos.avail_pos = 1
    t.pos.notional_usd = 100
    full_close_ex = OfflineExchange()
    t.lead.snapshot_json = json.dumps({
        "profile": {"marginBalance": 1000},
        "openPositions": [],
        "openPositionsMeta": {"source": "api", "authoritative": True, "complete": True,
                              "positionShow": True, "asOf": NOW_MS},
    })
    await t.db.commit()
    await run_batch(t, full_close_ex, side="SELL", qty=3.75, remaining=0, event="full-close-after-unfilled",
                    time_ms=NOW_MS - 30_000)
    await t.db.refresh(alloc)
    assert alloc.owned_qty_exact == "0"
    assert alloc.expected_qty_exact is None
    assert alloc.lead_qty_exact is None
    assert alloc.cycle_ratio_exact is None

    # expected_qty_exact 为非正占位 "0" 时（与 _positive_exact 空语义一致），零成交开仓只记分母、ratio 仍为空。
    alloc.expected_qty_exact = "0"
    await t.db.commit()
    zero_placeholder_intent = OrderIntent(
        id="mq-open-zero-placeholder", binding_id=t.binding.id, account_id=t.account.id,
        inst_id="BTCUSDT", pos_side="long", source_event_id="open-zero-placeholder",
        state="SUBMITTING", requested_qty="1", filled_qty="0", avg_px="0",
        reduce_only=False, target_usd="100", source_time_ms=NOW_MS - 20_000,
        lead_delta_qty="2.5",
    )
    t.db.add(zero_placeholder_intent)
    await t.db.commit()
    await t.router._apply_intent_info(
        t.db, zero_placeholder_intent,
        {"ordId": "exchange-id", "accFillSz": "0", "avgPx": "100", "state": "canceled"},
        t.spec,
    )
    await t.db.refresh(alloc)
    assert alloc.lead_qty_exact == "2.5"
    assert alloc.expected_qty_exact == "0"
    assert alloc.cycle_ratio_exact is None


async def test_stale_locked_expectation_does_not_poison_new_cycle_first_fill(trading):
    # 回归（2026-12-06 BTCUSDT 实盘数值）：旧周期已平仓但 allocation 残留
    # expected=0.017 / ratio=0.00026559 / lead=64.008，owned=0。新周期首笔
    # 成交 0.017、lead_delta=24.614 不能把旧 lead 分母带进来，否则锁定比例
    # 被稀释，第二次加仓 lead_delta=24.554（总量 49.168）会被误跳过。
    t = trading
    t.binding.enable_circuit_breaker = False
    t.spec = InstrumentSpec("BTCUSDT", Decimal("1"), Decimal("0.001"), Decimal("0.001"), Decimal("0.1"),
                            max_lvr=100, min_notional=Decimal("0.1"), max_sz=Decimal("1000"),
                            market_max_sz=Decimal("1000"))
    stale = PositionAllocation(
        binding_id=t.binding.id, account_id=t.account.id, inst_id="BTCUSDT", pos_side="long",
        owned_qty=0, owned_qty_exact="0", entry_cost=0, entry_cost_exact="0",
        expected_qty_exact="0.017", cycle_ratio_exact="0.00026559", lead_qty_exact="64.008",
        generation=1, opened_at_ms=NOW_MS - 3_600_000,
    )
    t.db.add(stale)
    await t.db.commit()

    # 新周期首笔：实际成交 0.017，分母只能是本笔 lead_delta=24.614。
    first = OfflineExchange(fill="0.017", state="filled")
    await run_batch(t, first, side="BUY", qty="24.614", remaining=Decimal("24.614"), event="new-cycle-first-fill",
                    positions=[], my_equity=769.28, lead_margin_balance=1_087_221.82)
    await t.db.refresh(stale)
    assert stale.owned_qty_exact == "0.017"
    assert stale.expected_qty_exact == "0.017"
    assert stale.lead_qty_exact == "24.614"
    assert Decimal(stale.cycle_ratio_exact) == Decimal("0.017") / Decimal("24.614")
    assert stale.generation == 2

    # 带单再加 24.554（总量 49.168）：目标约 0.0344，应补买 0.017，不得误跳过。
    t.pos.pos = t.pos.avail_pos = Decimal("0.017")
    t.pos.notional_usd = 1.7
    second = OfflineExchange(fill="0.017", state="filled")
    await run_batch(t, second, side="BUY", qty="24.554", remaining=Decimal("49.168"), event="new-cycle-second-add",
                    positions=[t.pos], my_equity=769.28, lead_margin_balance=1_087_221.82)
    assert len(second.orders) == 1
    assert Decimal(str(second.orders[0]["sz"])) == Decimal("0.017")
    assert "SKIPPED_ALREADY_FOLLOWED" not in await execution_statuses(t)
    await t.db.refresh(stale)
    assert stale.owned_qty_exact == "0.034"
    assert stale.expected_qty_exact == "0.034"
    assert stale.lead_qty_exact == "49.168"
    assert Decimal(stale.cycle_ratio_exact) == Decimal("0.034") / Decimal("49.168")


def _two_leg_specs():
    def spec(symbol):
        return InstrumentSpec(symbol, Decimal("1"), Decimal("0.1"), Decimal("0.1"), Decimal("0.1"),
                              max_lvr=100, min_notional=Decimal("5"), max_sz=Decimal("1000"),
                              market_max_sz=Decimal("1000"))
    return {"ETHUSDT": spec("ETHUSDT"), "XAUUSDT": spec("XAUUSDT")}


async def _seed_eth_mismatch(t):
    """2026-12-07 现场：ETH 账面 1.089、实盘 0（用户手动平仓后对账滞后）。"""
    eth = PositionAllocation(binding_id=t.binding.id, account_id=t.account.id, inst_id="ETHUSDT",
                             pos_side="long", owned_qty=Decimal("1.089"),
                             owned_qty_exact="1.089", entry_cost=Decimal("108.9"),
                             entry_cost_exact="108.9", opened_at_ms=100)
    t.db.add(eth)
    await t.db.commit()
    return eth


async def run_open_batch_for_symbol(t, exchange, symbol, side, position_side, qty=1,
                                    instruments=None, positions=None, active_qty=1):
    batch = {"symbol": symbol, "side": side, "positionSide": position_side, "qty": str(qty),
             "avgPrice": "100", "notional": str(Decimal(str(qty)) * 100),
             "_event_id": f"test-{symbol}-{side}",
             "startTime": NOW_MS - 150_000, "endTime": NOW_MS - 150_000}
    await t.router._execute_batch_for_binding(
        t.db, t.binding, t.lead, t.account, exchange, batch,
        lead_margin_balance=1000,
        active_lead_positions={f"{symbol}_{position_side}": active_qty}, my_equity=1000,
        positions=positions if positions is not None else [],
        instruments=instruments, global_kill=False,
        notify_cfg={}, resilience_cfg=None, risk_defaults=None)
    await t.db.commit()


async def test_unrelated_leg_mismatch_does_not_block_open(trading):
    # 2026-12-07：ETH 账面 1.089、实盘 0，全账户门拦住了熬鹰三笔黄金开空。
    # 门只应校验本次开仓的 (标的, 方向)，无关腿的不符只记对账提醒。
    t = trading
    await _seed_eth_mismatch(t)
    exchange = OfflineExchange()
    await run_open_batch_for_symbol(t, exchange, "XAUUSDT", "SELL", "SHORT",
                                    instruments=_two_leg_specs(), positions=[])
    assert "BLOCKED_ALLOCATION_MISMATCH" not in await execution_statuses(t)
    assert len(exchange.orders) == 1


async def test_same_leg_mismatch_still_blocks_open(trading):
    # 对照：同一腿账实不符仍应拦截，门本身没被拆掉。
    t = trading
    await _seed_eth_mismatch(t)
    exchange = OfflineExchange()
    await run_open_batch_for_symbol(t, exchange, "ETHUSDT", "BUY", "LONG",
                                    instruments=_two_leg_specs(), positions=[])
    assert "BLOCKED_ALLOCATION_MISMATCH" in await execution_statuses(t)
    assert len(exchange.orders) == 0


async def test_allocation_mismatch_details_name_triggering_leg(trading):
    # 拦截记录须写明触发的 (标的, 方向) 及 claimed / physical 的具体数值。
    t = trading
    await _seed_eth_mismatch(t)
    exchange = OfflineExchange()
    await run_open_batch_for_symbol(t, exchange, "ETHUSDT", "BUY", "LONG",
                                    instruments=_two_leg_specs(), positions=[])
    rows = (await t.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.binding_id == t.binding.id,
        ExecutionRecord.status == "BLOCKED_ALLOCATION_MISMATCH"))).all()
    assert len(rows) == 1
    assert "ETHUSDT" in rows[0].details and "long" in rows[0].details
    assert "1.089" in rows[0].details and "0" in rows[0].details
