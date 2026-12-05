import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api import accounts
from app.core.database import get_session_factory
from app.core.security import create_access_token
from app.models.domain import AuditLog, TradingAccount, User
from app.services.adapters.base import BaseExchangeAdapter, ExchangePosition, OrderResult
from app.services.adapters.binance import BinanceAdapter


def position(inst_id="BTCUSDT", side="long", qty=1.25, current=100, entry=90):
    return ExchangePosition(inst_id, inst_id, side, "isolated", qty, 0.2, entry, 0, 0, 100, 2, cur_px=current)


class FakeCloseAdapter:
    def __init__(self):
        self.get_live_positions = AsyncMock(return_value=[position(side="short"), position()])
        self.place_order = AsyncMock(return_value=OrderResult("close-1", "", fill_sz=1.25, state="FILLED"))


class FakeAdapter(FakeCloseAdapter):
    place_tp_sl = BaseExchangeAdapter.place_tp_sl
    exchange = "fake"


@pytest.fixture
async def action_client(async_client, monkeypatch):
    async with get_session_factory()() as db:
        owner = User(username="position-owner", password_hash="unused", role="user")
        viewer = User(username="position-viewer", password_hash="unused", role="admin")
        db.add_all([owner, viewer])
        await db.flush()
        account = TradingAccount(
            owner_user_id=owner.id, name="Fake account", exchange="binance", environment="demo",
            encrypted_credentials="", api_key_masked="", position_mode="one_way", is_enabled=False,
        )
        db.add(account)
        await db.commit()
        account_id = account.id
        owner_token = create_access_token(owner.id, owner.username, owner.role)
        viewer_token = create_access_token(viewer.id, viewer.username, viewer.role)

    adapter = FakeAdapter()
    build_adapter = AsyncMock(return_value=adapter)
    sync_account = AsyncMock(return_value={"ok": True})
    sync_detail = AsyncMock(return_value={"results": {"open_orders": {"status": "ok"}}})
    monkeypatch.setattr(accounts.orchestrator, "account_adapter", build_adapter)
    monkeypatch.setattr(accounts.orchestrator, "sync_account", sync_account)
    monkeypatch.setattr(accounts, "sync_account_detail", sync_detail)

    async_client.headers["Authorization"] = f"Bearer {owner_token}"
    return async_client, f"/api/accounts/{account_id}/positions", adapter, build_adapter, sync_account, sync_detail, viewer_token


async def audit_details(action):
    async with get_session_factory()() as db:
        details = await db.scalar(select(AuditLog.details).where(AuditLog.action == action))
    return json.loads(details) if details else None


@pytest.mark.parametrize(("live_side", "live_qty", "target_side", "order_side"), [
    ("long", 1.25, "long", "sell"), ("BOTH", -1.25, "short", "buy"),
])
async def test_close_uses_full_live_quantity_and_refreshes(action_client, live_side, live_qty, target_side, order_side):
    client, path, adapter, _, sync_account, sync_detail, _ = action_client
    other_side = "short" if target_side == "long" else "long"
    adapter.get_live_positions.return_value = [position(side=other_side), position(side=live_side, qty=live_qty)]
    response = await client.post(f"{path}/close", json={"instId": "BTCUSDT", "posSide": target_side, "qty": "999"})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "orderId": "close-1", "refreshed": True}
    adapter.get_live_positions.assert_awaited_once()
    kwargs = adapter.place_order.await_args.kwargs
    client_order_id = kwargs.pop("cl_ord_id")
    assert kwargs == dict(inst_id="BTCUSDT", side=order_side, pos_side=target_side, ord_type="market", sz="1.25",
                          reduce_only=True, td_mode="isolated")
    details = await audit_details("CLOSE_ACCOUNT_POSITION")
    assert details["quantity"] == "1.25" and details["clientOrderId"] == client_order_id
    sync_account.assert_awaited_once()
    sync_detail.assert_awaited_once()


async def test_close_does_not_act_on_opposite_side(action_client):
    client, path, adapter, _, sync_account, _, _ = action_client
    adapter.get_live_positions.return_value = [position(side="BOTH", qty=-1.25), position(inst_id="ETHUSDT")]
    response = await client.post(f"{path}/close", json={"instId": "BTCUSDT", "posSide": "long"})
    assert response.status_code == 404
    adapter.place_order.assert_not_awaited()
    sync_account.assert_not_awaited()
    assert await audit_details("CLOSE_ACCOUNT_POSITION") is None


@pytest.mark.parametrize(("side", "current", "prices", "expected"), [
    ("long", 100, {"tpPx": "120.01", "slPx": "99"}, ("120.01", "99")),
    ("short", 0, {"tpPx": "89"}, ("89", None)),
    ("short", 100, {"slPx": "105"}, (None, "105")),
])
async def test_set_tp_sl_uses_live_position_and_refreshes(action_client, side, current, prices, expected):
    client, path, adapter, _, sync_account, sync_detail, _ = action_client
    adapter.get_live_positions.return_value = [position(side=side, current=current)]
    adapter.place_tp_sl = AsyncMock(return_value={"ok": True, "tpOrderId": "tp-1", "raw": {"unused": "not returned"}})
    response = await client.post(f"{path}/tp-sl", json={"instId": "BTCUSDT", "posSide": side, **prices})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "refreshed": True}
    adapter.place_tp_sl.assert_awaited_once_with(inst_id="BTCUSDT", pos_side=side, sz="1.25", tp_px=expected[0],
                                               sl_px=expected[1], td_mode="isolated", close_position=True)
    details = await audit_details("SET_ACCOUNT_POSITION_TP_SL")
    assert (details["tpPx"], details["slPx"]) == expected
    sync_account.assert_awaited_once()
    sync_detail.assert_awaited_once()


@pytest.mark.parametrize("capability", ["missing", "base"])
async def test_set_tp_sl_rejects_unsupported_adapter(action_client, capability):
    client, path, _, build_adapter, sync_account, _, _ = action_client
    if capability == "missing":
        build_adapter.return_value = FakeCloseAdapter()
    response = await client.post(f"{path}/tp-sl", json={"instId": "BTCUSDT", "posSide": "long", "tpPx": "110"})
    assert response.status_code == 501
    assert "does not support TP/SL" in response.json()["detail"]
    sync_account.assert_not_awaited()


@pytest.mark.parametrize(("side", "prices"), [
    ("long", {"tpPx": "95"}), ("long", {"slPx": "100"}),
    ("short", {"tpPx": "105"}), ("short", {"slPx": "95"}),
    ("long", {"tpPx": "NaN"}), ("long", {"slPx": "Infinity"}),
    ("long", {"slPx": "0"}), ("long", {"slPx": "-1"}), ("long", {}),
])
async def test_set_tp_sl_rejects_invalid_price_or_direction(action_client, side, prices):
    client, path, adapter, _, sync_account, _, _ = action_client
    adapter.place_tp_sl = AsyncMock()
    response = await client.post(f"{path}/tp-sl", json={"instId": "BTCUSDT", "posSide": side, **prices})
    assert response.status_code == 422, response.text
    adapter.place_tp_sl.assert_not_awaited()
    sync_account.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["close", "tp-sl"])
async def test_position_actions_require_authentication_and_ownership(action_client, endpoint):
    client, path, _, build_adapter, _, _, viewer_token = action_client
    payload = {"instId": "BTCUSDT", "posSide": "long", "tpPx": "110"}
    del client.headers["Authorization"]
    assert (await client.post(f"{path}/{endpoint}", json=payload)).status_code == 401
    client.headers["Authorization"] = f"Bearer {viewer_token}"
    assert (await client.post(f"{path}/{endpoint}", json=payload)).status_code == 404
    build_adapter.assert_not_awaited()


async def test_refresh_failure_does_not_report_order_failure(action_client):
    client, path, adapter, _, sync_account, _, _ = action_client
    sync_account.side_effect = RuntimeError("Refresh not available")
    response = await client.post(f"{path}/close", json={"instId": "BTCUSDT", "posSide": "long"})
    assert response.status_code == 200
    assert response.json()["refreshed"] is False
    assert await audit_details("CLOSE_ACCOUNT_POSITION") is not None
    adapter.place_order.assert_awaited_once()


async def test_binance_live_position_read_bypasses_cache():
    adapter = BinanceAdapter({})
    position_row = {"symbol": "BTCUSDT", "positionAmt": "1.25", "entryPrice": "90", "markPrice": "100"}
    adapter._request = AsyncMock(side_effect=[[position_row], [{**position_row, "positionAmt": "-2"}]])
    assert (await adapter.get_positions())[0].pos_side == "long"
    assert (await adapter.get_positions())[0].pos_side == "long"
    live = (await adapter.get_live_positions())[0]
    assert live.pos_side == "short" and live.pos == 2
    assert adapter._request.await_count == 2
