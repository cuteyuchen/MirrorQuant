"""Unit tests for BinanceAdapter short-TTL request caching and risk_tick disabled-binding skip."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services.adapters.base import ExchangeAPIError
from app.services.adapters.binance import BinanceAdapter
from app.services.engine.orchestrator import EngineOrchestrator
from app.services.proxy.manager import ProxyManager


def _position_row(symbol: str = "BTCUSDT", amt: str = "0.25") -> dict:
    return {
        "symbol": symbol,
        "positionSide": "LONG",
        "positionAmt": amt,
        "entryPrice": "68000",
        "markPrice": "69000",
        "notional": "17250",
        "unRealizedProfit": "250",
        "leverage": "10",
        "marginType": "cross",
        "initialMargin": "1725",
    }


def _account_payload(*, multi_assets: bool = False, update_ms: int = 1_700_000_000_000) -> dict:
    return {
        "multiAssetsMargin": multi_assets,
        "updateTime": update_ms,
        "totalMarginBalance": "5000",
        "availableBalance": "4500",
        "totalWalletBalance": "4900",
        "totalUnrealizedProfit": "100",
        "canTrade": True,
        "canDeposit": True,
        "canWithdraw": True,
        "assets": [
            {
                "asset": "USDT",
                "marginBalance": "5000",
                "availableBalance": "4500",
                "walletBalance": "4900",
                "unrealizedProfit": "100",
                "initialMargin": "500",
                "maintMargin": "50",
            }
        ],
    }


@pytest.mark.asyncio
async def test_get_positions_caches_within_ttl_and_expires(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter._request = AsyncMock(
        side_effect=[
            [_position_row("BTCUSDT", "0.25")],
            [_position_row("ETHUSDT", "1.50")],
        ]
    )

    first = await adapter.get_positions()
    clock[0] = 102.9
    second = await adapter.get_positions()

    assert adapter._request.await_count == 1
    assert len(first) == 1 and first[0].symbol == "BTCUSDT"
    assert second == first

    clock[0] = 103.0
    third = await adapter.get_positions()

    assert adapter._request.await_count == 2
    assert len(third) == 1 and third[0].symbol == "ETHUSDT"


@pytest.mark.asyncio
async def test_open_orders_and_normalized_share_5s_cache(monkeypatch):
    clock = [200.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    ordinary = [
        {
            "orderId": 101,
            "clientOrderId": "ord-1",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "positionSide": "LONG",
            "type": "LIMIT",
            "status": "NEW",
            "origQty": "0.1",
            "executedQty": "0",
            "price": "65000",
            "time": 1_700_000_000_000,
            "updateTime": 1_700_000_000_000,
        }
    ]
    conditional = [
        {
            "algoId": "alg-1",
            "clientAlgoId": "ca-1",
            "symbol": "BTCUSDT",
            "side": "SELL",
            "positionSide": "LONG",
            "orderType": "STOP_MARKET",
            "algoStatus": "NEW",
            "quantity": "0.1",
            "triggerPrice": "62000",
        }
    ]

    async def fake_req(method, path, params=None, **kwargs):
        if path == "/fapi/v1/openOrders":
            return ordinary
        if path == "/fapi/v1/openAlgoOrders":
            return conditional
        raise AssertionError(f"Unexpected request: {method} {path}")

    adapter._request = AsyncMock(side_effect=fake_req)

    raw_orders = await adapter.get_open_orders()
    assert len(raw_orders) == 2
    assert adapter._request.await_count == 2

    clock[0] = 204.9
    normalized = await adapter.get_open_orders_normalized()
    raw_orders_again = await adapter.get_open_orders()

    assert adapter._request.await_count == 2
    assert {o.category for o in normalized} == {"ordinary", "stop_loss"}
    assert len(raw_orders_again) == 2

    clock[0] = 205.0
    normalized_refreshed = await adapter.get_open_orders_normalized()
    assert adapter._request.await_count == 4
    assert len(normalized_refreshed) == 2


@pytest.mark.asyncio
async def test_account_payload_cache_shared_by_balance_and_risk_reads(monkeypatch):
    clock = [300.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.services.adapters.binance.time.time", lambda: 1_700_000_001.0)

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    account_calls = 0

    async def fake_req(method, path, params=None, **kwargs):
        nonlocal account_calls
        if path == "/fapi/v2/account":
            account_calls += 1
            return _account_payload(multi_assets=False)
        if path == "/fapi/v1/positionSide/dual":
            return {"dualSidePosition": True}
        raise AssertionError(f"Unexpected request: {method} {path}")

    adapter._request = AsyncMock(side_effect=fake_req)

    usdt_bal = await adapter.get_usdt_balance()
    clock[0] = 301.5
    contract_bal = await adapter.get_contract_balance()
    risk = await adapter.get_account_risk_snapshot()

    assert account_calls == 1
    assert usdt_bal.eq == pytest.approx(5000.0)
    assert contract_bal.eq == pytest.approx(5000.0)
    assert float(risk.equity) == pytest.approx(5000.0)
    assert risk.dual_side_position is True

    clock[0] = 303.0
    await adapter.get_usdt_balance()
    assert account_calls == 2


@pytest.mark.asyncio
async def test_account_payload_cache_preserves_contract_validation(monkeypatch):
    clock = [400.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter._request = AsyncMock(return_value=_account_payload(multi_assets=True))

    bal = await adapter.get_usdt_balance()
    assert bal.eq == pytest.approx(5000.0)
    with pytest.raises(ValueError, match="collateral mode"):
        await adapter.get_contract_balance()
    assert adapter._request.await_count == 1


@pytest.mark.asyncio
async def test_place_order_clears_positions_and_read_caches(monkeypatch):
    clock = [500.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter.validate_order = AsyncMock()

    pos_calls = 0
    order_calls = 0
    acct_calls = 0

    async def fake_req(method, path, params=None, **kwargs):
        nonlocal pos_calls, order_calls, acct_calls
        if method == "GET" and path == "/fapi/v2/positionRisk":
            pos_calls += 1
            return [_position_row("BTCUSDT", "0.25" if pos_calls == 1 else "0.50")]
        if method == "GET" and path == "/fapi/v1/openOrders":
            order_calls += 1
            return []
        if method == "GET" and path == "/fapi/v1/openAlgoOrders":
            return []
        if method == "GET" and path == "/fapi/v2/account":
            acct_calls += 1
            return _account_payload()
        if method == "POST" and path == "/fapi/v1/order":
            return {"orderId": 999, "clientOrderId": "c1", "executedQty": "0.25", "avgPrice": "68500", "status": "FILLED"}
        raise AssertionError(f"Unexpected request: {method} {path}")

    adapter._request = AsyncMock(side_effect=fake_req)

    p1 = await adapter.get_positions()
    await adapter.get_open_orders()
    await adapter.get_usdt_balance()
    assert (pos_calls, order_calls, acct_calls) == (1, 1, 1)

    await adapter.place_order("BTCUSDT", "BUY", "LONG", "market", "0.25", cl_ord_id="c1")

    clock[0] = 500.5
    p2 = await adapter.get_positions()
    await adapter.get_open_orders()
    await adapter.get_usdt_balance()

    assert (pos_calls, order_calls, acct_calls) == (2, 2, 2)
    assert p1[0].pos == pytest.approx(0.25)
    assert p2[0].pos == pytest.approx(0.50)


@pytest.mark.asyncio
async def test_failed_place_order_preserves_positions_cache(monkeypatch):
    clock = [600.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter.validate_order = AsyncMock()
    adapter._request = AsyncMock(
        side_effect=[
            [_position_row("BTCUSDT", "0.25")],
            ExchangeAPIError("binance", "-2019", "Margin is insufficient"),
        ]
    )

    first = await adapter.get_positions()
    with pytest.raises(ExchangeAPIError):
        await adapter.place_order("BTCUSDT", "BUY", "LONG", "market", "0.25")
    second = await adapter.get_positions()

    assert adapter._request.await_count == 2
    assert second == first


@pytest.mark.asyncio
async def test_other_mutations_and_request_non_get_invalidate_caches(monkeypatch):
    clock = [700.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter._request = AsyncMock(return_value=[_position_row()])

    await adapter.get_positions()
    assert adapter._request.await_count == 1

    # cancel_order clears cache
    adapter._request = AsyncMock(side_effect=[{}, [_position_row()]])
    await adapter.cancel_order("BTCUSDT", "ord-1")
    await adapter.get_positions()
    assert adapter._request.await_count == 2

    # place_tp_sl clears cache
    adapter._request = AsyncMock(side_effect=[{"algoId": "tp-1"}, [_position_row()]])
    await adapter.place_tp_sl("BTCUSDT", "long", "0.25", tp_px="75000")
    await adapter.get_positions()
    assert adapter._request.await_count == 2

    # cancel_tp_sl clears cache when an algo order is cancelled
    adapter._request = AsyncMock(
        side_effect=[
            [{"algoId": "tp-1", "orderType": "TAKE_PROFIT_MARKET", "positionSide": "LONG"}],
            {},
            [_position_row()],
        ]
    )
    assert await adapter.cancel_tp_sl("BTCUSDT", "long") is True
    await adapter.get_positions()
    assert adapter._request.await_count == 3

    # ensure_leverage clears cache on POST /fapi/v1/leverage
    adapter._request = AsyncMock(
        side_effect=[
            {"dualSidePosition": True},
            {"multiAssetsMargin": False},
            [{"marginType": "cross", "leverage": 5}],
            {"leverage": 10},
            [{"marginType": "cross", "leverage": 10}],
            [_position_row()],
        ]
    )
    assert await adapter.ensure_leverage("BTCUSDT", 10) is True
    await adapter.get_positions()
    assert adapter._request.await_count == 6

    # Real _request path clears cache on non-GET HTTP call without method-level hook
    real_adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/fapi/v2/positionRisk":
            return httpx.Response(200, json=[_position_row()])
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        ProxyManager,
        "build_client",
        staticmethod(lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )
    await real_adapter.get_positions()
    await real_adapter.get_positions()
    assert len(calls) == 1
    await real_adapter._request("POST", "/fapi/v1/syntheticMutation")
    await real_adapter.get_positions()
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_sync_time_caches_within_300s_and_keeps_offset_updated(monkeypatch):
    mono = [1000.0]
    wall = [1_700_000_000.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: mono[0])
    monkeypatch.setattr("app.services.adapters.binance.time.time", lambda: wall[0])
    monkeypatch.setattr("app.services.adapters.base.time.time", lambda: wall[0])

    adapter = BinanceAdapter(credentials={"api_key": "k", "secret_key": "s"})
    adapter._request = AsyncMock(
        side_effect=[
            {"serverTime": 1_700_000_000_250},
            {"serverTime": 1_700_000_300_500},
        ]
    )

    offset1 = await adapter.sync_time()
    assert offset1 == 250
    assert adapter._time_offset_ms == 250
    assert adapter._request.await_count == 1

    # Even if an external caller resets _time_offset_ms, cached sync_time restores it without a request.
    adapter._time_offset_ms = 0
    mono[0] = 1299.0
    offset2 = await adapter.sync_time()
    assert offset2 == 250
    assert adapter._time_offset_ms == 250
    assert adapter._request.await_count == 1

    # Order mutation must not discard time calibration cache.
    adapter._invalidate_read_caches()
    assert await adapter.sync_time() == 250
    assert adapter._request.await_count == 1

    mono[0] = 1300.0
    wall[0] = 1_700_000_300.0
    offset3 = await adapter.sync_time()
    assert offset3 == 500
    assert adapter._time_offset_ms == 500
    assert adapter._request.await_count == 2


@pytest.mark.asyncio
async def test_caches_never_shared_across_adapter_instances(monkeypatch):
    clock = [50.0]
    monkeypatch.setattr("app.services.adapters.binance.time.monotonic", lambda: clock[0])

    a1 = BinanceAdapter(credentials={"api_key": "k1", "secret_key": "s1"})
    a2 = BinanceAdapter(credentials={"api_key": "k2", "secret_key": "s2"})
    a1._request = AsyncMock(return_value=[_position_row("BTCUSDT", "0.25")])
    a2._request = AsyncMock(return_value=[_position_row("ETHUSDT", "2.00")])

    p1 = await a1.get_positions()
    p2 = await a2.get_positions()

    assert a1._request.await_count == 1
    assert a2._request.await_count == 1
    assert p1[0].symbol == "BTCUSDT"
    assert p2[0].symbol == "ETHUSDT"


@pytest.mark.parametrize(
    "account_enabled,binding_enabled,positions_json,should_skip",
    [
        (False, False, "[]", True),
        (False, False, '[{"instId": "BTCUSDT", "pos": 0}, {"instId": "ETHUSDT", "pos": "0.0"}]', True),
        (True, False, "[]", False),
        (False, True, "[]", False),
        (True, True, "[]", False),
        (False, False, '[{"instId": "BTCUSDT", "pos": 0.1}]', False),
        (False, False, '[{"instId": "BTCUSDT", "pos": "-0.05"}]', False),
        (False, False, None, False),
        (False, False, "", False),
        (False, False, "not-json", False),
        (False, False, "{}", False),
        (False, False, "[123]", False),
        (False, False, '[{"error": "corrupt"}]', False),
        (False, False, '[{"pos": "bad"}]', False),
        (False, False, '[{"pos": null}]', False),
        (False, False, '[{"pos": true}]', False),
    ],
)
@pytest.mark.asyncio
async def test_risk_tick_skips_only_disabled_flat_accounts(
    monkeypatch, account_enabled, binding_enabled, positions_json, should_skip
):
    binding = SimpleNamespace(
        id=1, lead_id=2, account_id=3, is_enabled=binding_enabled,
        circuit_breaker_tripped=False, circuit_breaker_reason=None,
    )
    lead = SimpleNamespace(id=2, status="stopped", snapshot_json="{}")
    account = SimpleNamespace(
        id=3, exchange="binance", encrypted_credentials="unused",
        proxy_id=None, environment="demo", margin_mode="cross",
        position_mode="hedge", clock_offset_ms=0, status="connected",
        is_enabled=account_enabled, positions_json=positions_json,
    )
    adapter = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        get_instruments=AsyncMock(return_value={}),
    )
    db = AsyncMock()
    db.__aenter__.return_value = db
    db.scalars.side_effect = [
        Mock(all=Mock(return_value=[binding.id])),
        Mock(all=Mock(return_value=[])),
    ]
    db.get.side_effect = [binding, lead, account]
    monkeypatch.setattr(
        "app.services.engine.orchestrator.get_session_factory",
        Mock(return_value=Mock(return_value=db)),
    )
    create_adapter = Mock(return_value=adapter)
    monkeypatch.setattr("app.services.engine.orchestrator.create_exchange_adapter", create_adapter)
    monkeypatch.setattr("app.services.engine.orchestrator.ProxyManager.select_proxy_url", Mock(return_value=None))

    engine = EngineOrchestrator.__new__(EngineOrchestrator)
    engine.vault = SimpleNamespace(decrypt_dict=Mock(return_value={}))
    engine.router = SimpleNamespace(
        _get_config=AsyncMock(return_value={"reconcile_interval_sec": 60}),
        check_position_guards=AsyncMock(),
        _has_resting=AsyncMock(return_value=False),
        reconcile_orphan_positions=AsyncMock(),
    )
    engine._last_reconcile = {}
    engine._last_auto_blacklist = {}
    engine._check_account_equity = AsyncMock(return_value=True)
    engine._persist_account_positions = AsyncMock()
    engine._capture_risk_tick_snapshot = AsyncMock()

    await engine.risk_tick()

    if should_skip:
        create_adapter.assert_not_called()
        adapter.get_positions.assert_not_awaited()
        adapter.get_instruments.assert_not_awaited()
        engine._check_account_equity.assert_not_awaited()
    else:
        create_adapter.assert_called_once()
        adapter.get_positions.assert_awaited_once()
        adapter.get_instruments.assert_awaited_once()
        engine._check_account_equity.assert_awaited_once()
