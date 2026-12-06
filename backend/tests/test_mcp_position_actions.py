import json
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select

from app.api import accounts
from app.core.database import get_session_factory
from app.core.security import create_access_token
from app.core.time_util import BEIJING_TZ
from app.mcp_server import MirrorQuantMCPTools, create_mcp_server
from app.models.domain import AuditLog, TradingAccount, User
from app.services.adapters.base import BalanceInfo, ExchangePosition, InstrumentSpec, OpenOrderEntry, OrderBook, OrderResult
from app.services.open_position import open_position
from app.services.position_actions import (
    PositionActionError,
    cancel_position_tp_sl,
    preview_position_reduction,
    reduce_position,
    set_position_tp_sl,
)


def make_position(qty=2.5, current=100):
    return ExchangePosition(
        inst_id="BTCUSDT",
        symbol="BTCUSDT",
        pos_side="long",
        mgn_mode="isolated",
        pos=qty,
        avail_pos=qty,
        avg_px=90,
        upl=25,
        upl_ratio=0.1,
        notional_usd=qty * current,
        lever=2,
        cur_px=current,
    )


class FakeAdapter:
    exchange = "fake"

    def __init__(self):
        self.get_live_positions = AsyncMock(return_value=[make_position()])
        self.get_instruments = AsyncMock(
            return_value={
                "BTCUSDT": InstrumentSpec(
                    inst_id="BTCUSDT",
                    ct_val=Decimal("1"),
                    min_sz=Decimal("0.001"),
                    lot_sz=Decimal("0.001"),
                    tick_sz=Decimal("0.01"),
                    min_notional=Decimal("5"),
                    market_min_sz=Decimal("0.001"),
                    market_lot_sz=Decimal("0.001"),
                )
            }
        )
        self.place_order = AsyncMock(
            return_value=OrderResult("reduce-1", "", fill_sz=1.234, avg_px=100, state="FILLED")
        )
        self.place_tp_sl = AsyncMock(return_value={"ok": True, "tpOrderId": "tp-1", "slOrderId": "sl-1"})
        self.cancel_tp_sl = AsyncMock(return_value=True)
        self.get_open_orders_normalized = AsyncMock(return_value=[])


@pytest.fixture
async def mcp_action_context():
    async with get_session_factory()() as db:
        user = User(username="mcp-owner", password_hash="unused", role="user")
        db.add(user)
        await db.flush()
        account = TradingAccount(
            owner_user_id=user.id,
            name="MCP fake account",
            exchange="binance",
            environment="demo",
            encrypted_credentials="",
            api_key_masked="",
            position_mode="one_way",
            is_enabled=False,
        )
        db.add(account)
        await db.commit()
        user_id = user.id
        account_id = account.id

    adapter = FakeAdapter()
    adapter_provider = AsyncMock(return_value=adapter)
    refresh = AsyncMock(return_value=True)
    return user_id, account_id, adapter, adapter_provider, refresh


async def load_user(user_id):
    async with get_session_factory()() as db:
        return await db.get(User, user_id)


async def audit_rows():
    async with get_session_factory()() as db:
        rows = list((await db.scalars(select(AuditLog).order_by(AuditLog.id))).all())
    return [(row.action, json.loads(row.details)) for row in rows]


async def test_preview_partial_reduction_by_notional(mcp_action_context):
    user_id, account_id, _, adapter_provider, _ = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        preview = await preview_position_reduction(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            notional_usd="125",
            adapter_provider=adapter_provider,
        )
    assert preview["liveQuantity"] == "2.5"
    assert preview["reduceQuantity"] == "1.25"
    assert preview["remainingQuantity"] == "1.25"
    assert preview["reduceOnly"] is True


async def test_reduce_requires_confirmation_and_idempotency_key(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="confirm must be true"):
            await reduce_position(
                db,
                user,
                account_id,
                inst_id="BTCUSDT",
                pos_side="long",
                quantity="1",
                confirm=False,
                idempotency_key="confirm-test",
                require_idempotency_key=True,
                adapter_provider=adapter_provider,
                refresh_after_action=refresh,
            )
        with pytest.raises(PositionActionError, match="idempotencyKey is required"):
            await reduce_position(
                db,
                user,
                account_id,
                inst_id="BTCUSDT",
                pos_side="long",
                quantity="1",
                confirm=True,
                require_idempotency_key=True,
                adapter_provider=adapter_provider,
                refresh_after_action=refresh,
            )
    adapter.place_order.assert_not_awaited()
    assert await audit_rows() == []


async def test_partial_reduce_is_reduce_only_audited_and_idempotent(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        result = await reduce_position(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            quantity="1.2345",
            confirm=True,
            idempotency_key="partial-reduce-1",
            require_idempotency_key=True,
            source="mcp",
            audit_action="MCP_REDUCE_ACCOUNT_POSITION",
            adapter_provider=adapter_provider,
            refresh_after_action=refresh,
        )
        replay = await reduce_position(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            quantity="1.2345",
            confirm=True,
            idempotency_key="partial-reduce-1",
            require_idempotency_key=True,
            source="mcp",
            audit_action="MCP_REDUCE_ACCOUNT_POSITION",
            adapter_provider=adapter_provider,
            refresh_after_action=refresh,
        )

    assert result["quantity"] == "1.234"
    assert result["remainingQuantity"] == "1.266"
    assert result["orderId"] == "reduce-1"
    assert replay["idempotentReplay"] is True
    adapter.place_order.assert_awaited_once()
    kwargs = adapter.place_order.await_args.kwargs
    assert kwargs["sz"] == "1.234"
    assert kwargs["reduce_only"] is True
    assert kwargs["side"] == "sell"

    rows = await audit_rows()
    assert [action for action, _ in rows] == [
        "MCP_REDUCE_ACCOUNT_POSITION_REQUESTED",
        "MCP_REDUCE_ACCOUNT_POSITION",
    ]
    assert rows[0][1]["idempotencyKey"] == "partial-reduce-1"
    assert rows[1][1]["result"]["orderId"] == "reduce-1"


async def test_reduce_rejects_below_minimum_remainder(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="below-minimum remainder"):
            await reduce_position(
                db,
                user,
                account_id,
                inst_id="BTCUSDT",
                pos_side="long",
                quantity="2.499",
                confirm=True,
                idempotency_key="dust-remainder",
                require_idempotency_key=True,
                adapter_provider=adapter_provider,
                refresh_after_action=refresh,
            )
    adapter.place_order.assert_not_awaited()


async def test_set_tp_sl_supports_partial_quantity(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        result = await set_position_tp_sl(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            tp_px="120",
            sl_px="90",
            quantity="1.25",
            confirm=True,
            idempotency_key="partial-tp-sl",
            require_idempotency_key=True,
            source="mcp",
            audit_action="MCP_SET_ACCOUNT_POSITION_TP_SL",
            adapter_provider=adapter_provider,
            refresh_after_action=refresh,
        )
    assert result["quantity"] == "1.25"
    assert result["closePosition"] is False
    adapter.place_tp_sl.assert_awaited_once_with(
        inst_id="BTCUSDT",
        pos_side="long",
        sz="1.25",
        tp_px="120",
        sl_px="90",
        td_mode="isolated",
        close_position=False,
    )


async def test_set_tp_sl_full_position_uses_close_position(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        result = await set_position_tp_sl(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            tp_px="120",
            sl_px="90",
            confirm=True,
            idempotency_key="full-tp-sl",
            require_idempotency_key=True,
            source="mcp",
            audit_action="MCP_SET_ACCOUNT_POSITION_TP_SL",
            adapter_provider=adapter_provider,
            refresh_after_action=refresh,
        )
    assert result["quantity"] == "2.5"
    assert result["closePosition"] is True
    adapter.place_tp_sl.assert_awaited_once_with(
        inst_id="BTCUSDT",
        pos_side="long",
        sz="2.5",
        tp_px="120",
        sl_px="90",
        td_mode="isolated",
        close_position=True,
    )


async def test_cancel_tp_sl_verifies_orders_are_gone(mcp_action_context):
    user_id, account_id, adapter, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    protection = OpenOrderEntry(
        exchange="fake",
        order_id="sl-1",
        client_order_id=None,
        algo_id="sl-1",
        category="stop_loss",
        symbol="BTCUSDT",
        inst_id="BTCUSDT",
        side="SELL",
        position_side="LONG",
        order_type="STOP_MARKET",
        status="NEW",
        qty=Decimal("2.5"),
        filled_qty=Decimal("0"),
        limit_price=None,
        trigger_price=Decimal("90"),
        reduce_only=True,
        close_position=False,
        working_type="MARK_PRICE",
        created_at_ms=1,
        updated_at_ms=1,
    )
    adapter.get_open_orders_normalized.side_effect = [[protection], []]
    async with get_session_factory()() as db:
        result = await cancel_position_tp_sl(
            db,
            user,
            account_id,
            inst_id="BTCUSDT",
            pos_side="long",
            confirm=True,
            idempotency_key="cancel-tp-sl",
            require_idempotency_key=True,
            adapter_provider=adapter_provider,
            refresh_after_action=refresh,
        )
    assert result["cancelled"] is True
    assert result["cancelledOrderIds"] == ["sl-1"]
    adapter.cancel_tp_sl.assert_awaited_once_with("BTCUSDT", "long")


async def test_reduce_endpoint_requires_confirmation(async_client, mcp_action_context, monkeypatch):
    user_id, account_id, adapter, adapter_provider, _ = mcp_action_context
    monkeypatch.setattr(accounts.orchestrator, "account_adapter", adapter_provider)
    monkeypatch.setattr(accounts.orchestrator, "sync_account", AsyncMock(return_value={"ok": True}))
    monkeypatch.setattr(
        accounts,
        "sync_account_detail",
        AsyncMock(return_value={"results": {"open_orders": {"status": "ok"}}}),
    )
    async_client.headers["Authorization"] = f"Bearer {create_access_token(user_id, 'mcp-owner', 'user')}"
    path = f"/api/accounts/{account_id}/positions/reduce"
    payload = {"instId": "BTCUSDT", "posSide": "long", "quantity": "1", "idempotencyKey": "api-reduce"}

    rejected = await async_client.post(path, json=payload)
    assert rejected.status_code == 422
    adapter.place_order.assert_not_awaited()

    accepted = await async_client.post(path, json={**payload, "confirm": True})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["quantity"] == "1"
    assert accepted.json()["reduceOnly"] is True


async def test_mcp_protocol_lists_tools_and_enforces_write_gate(mcp_action_context):
    user_id, account_id, _, _, _ = mcp_action_context
    tools = MirrorQuantMCPTools(user_id=user_id, enable_writes=False, session_factory=get_session_factory())
    server = create_mcp_server(tools)
    async with Client(server) as client:
        listed = await client.list_tools()
        names = {tool.name for tool in listed.tools}
        assert {
            "mirrorquant_health",
            "preview_position_reduction",
            "reduce_position",
            "close_position",
            "set_position_tp_sl",
            "cancel_position_tp_sl",
        } <= names

        health = await client.call_tool("mirrorquant_health", {})
        assert health.is_error is False
        assert health.structured_content["writesEnabled"] is False

        blocked = await client.call_tool(
            "reduce_position",
            {
                "account_id": account_id,
                "inst_id": "BTCUSDT",
                "pos_side": "long",
                "confirm": True,
                "idempotency_key": "blocked-write",
                "quantity": "1",
            },
        )
        assert blocked.is_error is True
        assert "MCP writes are disabled" in blocked.content[0].text


class OpenFakeAdapter(FakeAdapter):
    def __init__(self, *, balance_eq=1000.0, tp_sl_ok=True):
        super().__init__()
        self.balance_eq = balance_eq
        self.tp_sl_ok = tp_sl_ok
        self.positions = []
        self.orders = []
        self.get_live_positions = AsyncMock(side_effect=lambda: list(self.positions))
        self.get_open_orders_normalized = AsyncMock(side_effect=lambda: list(self.orders))
        self.get_orderbook = AsyncMock(return_value=OrderBook(bids=[[99.99, 1.0]], asks=[[100.01, 1.0]]))
        self.get_contract_balance = AsyncMock(
            return_value=BalanceInfo(eq=balance_eq, avail_eq=balance_eq, cash_bal=balance_eq, upl=0.0)
        )
        self.place_order = AsyncMock(side_effect=self._place_order)
        self.place_tp_sl = AsyncMock(side_effect=self._place_tp_sl)

    async def _place_order(self, **kwargs):
        qty = float(kwargs["sz"])
        if kwargs["reduce_only"]:
            self.positions = []
            return OrderResult("emergency-close-1", kwargs["cl_ord_id"], fill_sz=qty, avg_px=100, state="FILLED")
        self.positions = [make_position(qty=qty, current=100)]
        return OrderResult("open-1", kwargs["cl_ord_id"], fill_sz=qty, avg_px=100, state="FILLED")

    async def _place_tp_sl(self, **kwargs):
        if not self.tp_sl_ok:
            return {"ok": False}
        qty = Decimal(kwargs["sz"])
        common = {
            "exchange": "fake",
            "client_order_id": None,
            "symbol": "BTCUSDT",
            "inst_id": "BTCUSDT",
            "side": "SELL",
            "position_side": "LONG",
            "order_type": "STOP_MARKET",
            "status": "NEW",
            "qty": qty,
            "filled_qty": Decimal("0"),
            "limit_price": None,
            "reduce_only": True,
            "close_position": True,
            "working_type": "MARK_PRICE",
            "created_at_ms": 1,
            "updated_at_ms": 1,
        }
        self.orders = [
            OpenOrderEntry(
                order_id="tp-1",
                algo_id="tp-1",
                category="take_profit",
                trigger_price=Decimal(kwargs["tp_px"]),
                **common,
            ),
            OpenOrderEntry(
                order_id="sl-1",
                algo_id="sl-1",
                category="stop_loss",
                trigger_price=Decimal(kwargs["sl_px"]),
                **common,
            ),
        ]
        return {"ok": True, "tpOrderId": "tp-1", "slOrderId": "sl-1"}


async def sync_open_account(db, account):
    today = __import__("datetime").datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    account.day_start_equity = 1000.0
    account.day_start_date = today
    account.usdt_equity = 1000.0
    account.risk_equity_json = json.dumps(
        {
            "legacy_unverified": False,
            "assets": {
                "USDT": {
                    "hwm": 1000.0,
                    "day_start": 1000.0,
                    "date": today,
                    "equity": 1000.0,
                    "available": 1000.0,
                }
            },
        }
    )
    await db.commit()
    return {"ok": True}


def open_kwargs(account_id, **overrides):
    payload = {
        "account_id": account_id,
        "inst_id": "BTCUSDT",
        "pos_side": "long",
        "notional_usd": "500",
        "reference_price": "100",
        "stop_price": "90",
        "target_price": "120",
        "worst_loss_usd": "50.5",
        "roundtrip_cost_ratio": "0.001",
        "authorization_ref": "user-approved-open-test",
        "confirm": True,
        "idempotency_key": "open-test-1",
    }
    payload.update(overrides)
    return payload


async def test_mcp_open_position_default_gate_blocks(mcp_action_context):
    user_id, account_id, _, _, _ = mcp_action_context
    tools = MirrorQuantMCPTools(
        user_id=user_id,
        enable_writes=True,
        enable_open_position=False,
        session_factory=get_session_factory(),
    )
    health = await tools.health()
    assert health["openPositionEnabled"] is False
    with pytest.raises(ToolError, match="open-position channel is disabled"):
        await tools.open_position(**open_kwargs(account_id))


async def test_open_position_rejects_non_allowlisted_and_missing_authorization(mcp_action_context):
    user_id, account_id, _, adapter_provider, refresh = mcp_action_context
    user = await load_user(user_id)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="not eligible"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id),
                adapter_provider=adapter_provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
        with pytest.raises(PositionActionError, match="authorizationRef is required"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, authorization_ref=" ", idempotency_key="open-missing-auth"),
                allowed_account_ids={account_id},
                adapter_provider=adapter_provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
        with pytest.raises(PositionActionError, match="confirm must be true"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, confirm=False, idempotency_key="open-missing-confirm"),
                allowed_account_ids={account_id},
                adapter_provider=adapter_provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
        with pytest.raises(PositionActionError, match="idempotencyKey is required"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, idempotency_key=""),
                allowed_account_ids={account_id},
                adapter_provider=adapter_provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
    adapter_provider.assert_not_awaited()


async def test_open_position_rejects_stop_line_wrong_stop_and_bad_worst_loss(mcp_action_context):
    user_id, account_id, _, _, refresh = mcp_action_context
    user = await load_user(user_id)

    stop_adapter = OpenFakeAdapter(balance_eq=1060.0)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="Daily profit stop line"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, idempotency_key="open-stop-line"),
                allowed_account_ids={account_id},
                adapter_provider=AsyncMock(return_value=stop_adapter),
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
    stop_adapter.place_order.assert_not_awaited()

    adapter = OpenFakeAdapter()
    provider = AsyncMock(return_value=adapter)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="wrong side"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, stop_price="110", idempotency_key="open-wrong-stop"),
                allowed_account_ids={account_id},
                adapter_provider=provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
        with pytest.raises(PositionActionError, match="worstLossUsd is inconsistent"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, worst_loss_usd="10", idempotency_key="open-bad-worst"),
                allowed_account_ids={account_id},
                adapter_provider=provider,
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
    adapter.place_order.assert_not_awaited()


async def test_open_position_success_protects_and_replays_idempotently(mcp_action_context):
    user_id, account_id, _, _, refresh = mcp_action_context
    user = await load_user(user_id)
    adapter = OpenFakeAdapter()
    provider = AsyncMock(return_value=adapter)
    async with get_session_factory()() as db:
        result = await open_position(
            db,
            user,
            **open_kwargs(account_id),
            allowed_account_ids={account_id},
            adapter_provider=provider,
            sync_account_hook=sync_open_account,
            refresh_after_action=refresh,
        )
        replay = await open_position(
            db,
            user,
            **open_kwargs(account_id),
            allowed_account_ids={account_id},
            adapter_provider=provider,
            sync_account_hook=sync_open_account,
            refresh_after_action=refresh,
        )

    assert result["ok"] is True
    assert result["quantity"] == "5"
    assert result["protection"]["verified"] is True
    assert replay["idempotentReplay"] is True
    adapter.place_order.assert_awaited_once()
    kwargs = adapter.place_order.await_args.kwargs
    assert kwargs["side"] == "buy"
    assert kwargs["reduce_only"] is False
    adapter.place_tp_sl.assert_awaited_once()
    rows = await audit_rows()
    assert [action for action, _ in rows] == [
        "MCP_OPEN_ACCOUNT_POSITION_REQUESTED",
        "MCP_OPEN_ACCOUNT_POSITION",
    ]
    assert rows[0][1]["authorizationRef"] == "user-approved-open-test"
    assert rows[1][1]["result"]["protection"]["verified"] is True


async def test_open_position_tp_sl_failure_emergency_closes(mcp_action_context):
    user_id, account_id, _, _, refresh = mcp_action_context
    user = await load_user(user_id)
    adapter = OpenFakeAdapter(tp_sl_ok=False)
    async with get_session_factory()() as db:
        with pytest.raises(PositionActionError, match="closed reduce-only"):
            await open_position(
                db,
                user,
                **open_kwargs(account_id, idempotency_key="open-protection-fails"),
                allowed_account_ids={account_id},
                adapter_provider=AsyncMock(return_value=adapter),
                sync_account_hook=sync_open_account,
                refresh_after_action=refresh,
            )
    assert adapter.positions == []
    assert adapter.place_order.await_count == 2
    assert adapter.place_order.await_args_list[0].kwargs["reduce_only"] is False
    assert adapter.place_order.await_args_list[1].kwargs["reduce_only"] is True
    rows = await audit_rows()
    assert rows[-1][1]["status"] == "protection_failed_closed"
