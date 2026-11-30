from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.opportunity_scan.ai import AIError, validate_ai_item, validate_ai_response
from app.services.opportunity_scan.outcomes import derive_experience_rules, evaluate_signal
from app.services.opportunity_scan.rules import (
    CATEGORY_EXCLUDED, CATEGORY_LONG_READY, CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH,
    CATEGORY_SHORT_READY, CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT, classify, correlation_group,
    group_ready_signals,
)


def _candles(count: int, start: float, step: float, *, volume: float = 100.0):
    rows = []
    price = start
    for index in range(count):
        opened = price
        price = start + step * (index + 1)
        rows.append({"ot": index * 3600_000, "o": opened, "h": max(opened, price) * 1.002,
                     "l": min(opened, price) * 0.998, "c": price, "v": volume})
    return rows


def _indicators(price: float, ema20: float, ema50: float, *, atr: float = 10.0, rsi: float = 60.0):
    return {
        "last_close_4h": price, "last_close_1h": price,
        "ema20_4h": ema20, "ema50_4h": ema50, "ema200_4h": ema50,
        "ema20_1h": ema20, "ema50_1h": ema50,
        "rsi14_1h": rsi, "rsi14_4h": rsi, "macd_hist_1h": 0.5, "macd_hist_4h": 0.4,
        "atr14_1h": atr, "atr14_4h": atr,
        "donchian20_1h": {"upper": price + 30.0, "lower": price - 30.0},
        "donchian20_4h": {"upper": price + 30.0, "lower": price - 30.0},
        "bollinger_position_4h": 0.5,
        "ema20_15m": price, "ema50_15m": price,
        "last_close_15m": price, "last_low_15m": price, "last_high_15m": price,
        "candles_15m": [{"o": price - 0.1, "c": price, "h": price, "l": price - 0.2}] * 3,
        "volume_ratio_1h": 1.3, "jump_suspect_4h": False,
    }


def test_classify_long_ready_and_rr_floor():
    candles = _candles(40, 100.0, 0.2)
    result = classify(symbol="BTCUSDT", asset_class="COIN",
                      indicators=_indicators(110.0, 108.0, 105.0, atr=5.0), candles_1h=candles,
                      equity=10_000.0)
    assert result["category"] == CATEGORY_LONG_READY
    assert result["direction"] == "long"
    assert result["rr"] >= 1.5
    assert result["suggested_notional"] and result["suggested_notional"] > 0
    assert result["worst_loss"] == pytest.approx(200.0)
    assert result["correlation_hint"]


def test_strong_confirmation_raises_risk_to_two_percent_cap():
    candles = _candles(40, 100.0, 0.2)
    result = classify(symbol="BTCUSDT", asset_class="COIN",
                      indicators=_indicators(110.0, 108.0, 105.0, atr=5.0), candles_1h=candles,
                      equity=10_000.0)
    assert result["category"] == CATEGORY_LONG_READY
    assert result["risk_pct"] == 2.0
    assert result["worst_loss"] == pytest.approx(200.0)

    ordinary = classify(symbol="BTCUSDT", asset_class="COIN",
                        indicators={**_indicators(110.0, 108.0, 105.0, atr=5.0), "volume_ratio_1h": 0.8},
                        candles_1h=candles, equity=10_000.0)
    assert ordinary["category"] == CATEGORY_LONG_READY
    assert ordinary["risk_pct"] == 1.0
    assert ordinary["worst_loss"] == pytest.approx(100.0)


def test_classify_short_ready_and_wait_path():
    candles = _candles(40, 200.0, -0.2)
    short_indicators = _indicators(190.0, 192.0, 195.0, atr=5.0, rsi=35.0)
    short_indicators["candles_15m"] = [{"o": 190.1, "c": 190.0, "h": 190.2, "l": 189.8}] * 3
    result = classify(symbol="ETHUSDT", asset_class="COIN",
                      indicators=short_indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_SHORT_READY
    assert result["direction"] == "short"
    wait = classify(symbol="ETHUSDT", asset_class="COIN",
                    indicators={**_indicators(190.0, 192.0, 195.0, atr=5.0),
                                "ema20_1h": 189.0, "ema50_1h": 191.0}, candles_1h=candles)
    assert wait["category"] == CATEGORY_WAIT_SHORT


def test_low_rr_is_never_ready():
    candles = _candles(40, 100.0, 0.01)
    indicators = _indicators(110.0, 108.0, 105.0, atr=20.0)
    indicators["donchian20_1h"] = {"upper": 111.0, "lower": 80.0}
    result = classify(symbol="SOLUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] != CATEGORY_LONG_READY
    assert result["rr"] is None or result["rr"] < 1.5


def test_suspect_and_held_are_downgraded():
    candles = _candles(40, 100.0, 0.2)
    suspect = classify(symbol="BTCUSDT", asset_class="COIN",
                       indicators={**_indicators(110.0, 108.0, 105.0), "jump_suspect_4h": True}, candles_1h=candles)
    assert suspect["data_quality"] == "suspect"
    assert suspect["category"] != CATEGORY_LONG_READY
    held = classify(symbol="BTCUSDT", asset_class="COIN", indicators=_indicators(110.0, 108.0, 105.0),
                    candles_1h=candles, held_side="long")
    assert held["category"] == "hold_existing"
    assert "不给加仓结论" in "".join(held["reasons"])
    failed = classify(symbol="XUSDT", asset_class="COIN", indicators={}, candles_1h=[], api_error="Timeout")
    assert failed["category"] == CATEGORY_EXCLUDED and failed["data_quality"] == "error"


def test_excluded_with_valid_data_keeps_price_and_failure_names_reason():
    candles = _candles(40, 100.0, 0.0)
    neutral = _indicators(100.0, 100.0, 100.0)
    neutral.update({"ema20_4h": 101.0, "ema50_4h": 100.0, "last_close_4h": 100.0})
    result = classify(symbol="FLATUSDT", asset_class="COIN", indicators=neutral, candles_1h=candles)
    assert result["category"] == CATEGORY_EXCLUDED
    assert result["price"] == pytest.approx(100.0)
    assert result["data_quality"] == "ok"
    failed = classify(symbol="TIMEOUTUSDT", asset_class="COIN", indicators={}, candles_1h=[],
                      api_error="MarketDataError", data_error="Binance public data unavailable: timeout")
    assert "timeout" in "".join(failed["reasons"])
    assert failed["data_quality"] == "error"
    missing = classify(symbol="EMPTYUSDT", asset_class="COIN", indicators={}, candles_1h=[])
    assert missing["data_quality"] == "error"
    assert missing["price"] is None
    assert any("无数据" in reason for reason in missing["reasons"])


def test_missing_structural_target_is_never_ready_and_never_uses_fixed_rr():
    # 04:02 海力士式贴高点：触发上方没有真实结构目标，旧实现会造出 1.8 倍目标。
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["donchian20_1h"] = {"upper": 109.0, "lower": 90.0}
    indicators["donchian20_4h"] = {"upper": 200.0, "lower": 80.0}
    result = classify(symbol="SKHYNIXUSDT", asset_class="EQUITY", indicators=indicators, candles_1h=candles)
    assert result["category"] != CATEGORY_LONG_READY
    assert result["category"] == CATEGORY_PULLBACK_WATCH
    assert result["target1"] is None and result["rr"] is None
    assert all("近端压力" not in reason for reason in result["reasons"])
    assert any("没有可用的真实结构目标" in reason for reason in result["reasons"])


def test_missing_15m_pullback_confirmation_blocks_ready():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    for key in ("ema20_15m", "ema50_15m", "last_close_15m", "last_low_15m", "last_high_15m", "candles_15m"):
        indicators.pop(key)
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_WAIT_LONG
    assert any("15分钟" in reason for reason in result["reasons"])


def test_15m_pullback_break_blocks_ready_even_with_1h_confirmation():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["last_low_15m"] = 90.0
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_WAIT_LONG
    assert any("15分钟" in reason for reason in result["reasons"])


def test_15m_close_must_reclaim_trigger_not_just_approach_it():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators.update({"ema20_15m": 109.0, "ema50_15m": 109.0, "last_low_15m": 109.0,
                       "last_close_15m": 109.7,
                       "candles_15m": [{"o": 109.2, "c": 109.7, "h": 109.8, "l": 109.0}]})
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_WAIT_LONG


def test_15m_data_is_collected_and_feeds_pullback_confirmation():
    from app.services.opportunity_scan.market import collect_market_context
    import asyncio

    class Market:
        def __init__(self):
            self.intervals = []

        async def klines(self, symbol, interval, limit):
            self.intervals.append(interval)
            return _candles(60, 100.0, 0.1)

        async def funding_rate(self, symbol):
            return 0.0

        async def open_interest(self, symbol):
            return 1.0

    market = Market()
    data = asyncio.run(collect_market_context(market, "BTCUSDT"))
    assert "15m" in market.intervals and data["15m"]


def test_target1_and_target2_are_never_identical():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["donchian20_1h"] = {"upper": 140.0, "lower": 90.0}
    result = classify(symbol="XAUUSDT", asset_class="EQUITY", indicators=indicators, candles_1h=candles)
    assert result["target1"] != result["target2"]


def test_xau_commodity_contract_obeys_heat_and_15m_gates():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0, rsi=72.0)
    result = classify(symbol="XAUUSDT", asset_class="EQUITY", indicators=indicators, candles_1h=candles)
    assert result["category"] != CATEGORY_LONG_READY
    assert any("过热" in reason for reason in result["reasons"])


def test_overheat_downgrades_long_and_short():
    candles = _candles(40, 100.0, 0.2)
    hot = classify(symbol="QQQUSDT", asset_class="EQUITY",
                   indicators={**_indicators(110.0, 108.0, 105.0, atr=5.0, rsi=74.0),
                               "bollinger_position_4h": 0.97}, candles_1h=candles)
    assert hot["category"] == CATEGORY_PULLBACK_WATCH
    assert any("过热" in reason for reason in hot["reasons"])
    short_candles = _candles(40, 200.0, -0.2)
    cold = classify(symbol="SOXSUSDT", asset_class="EQUITY",
                    indicators={**_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=28.0),
                                "bollinger_position_4h": 0.03}, candles_1h=short_candles)
    assert cold["category"] == CATEGORY_REBOUND_WATCH


def test_missing_momentum_indicators_are_observation_only():
    candles = _candles(40, 100.0, 0.2)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["rsi14_4h"] = None
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] not in (CATEGORY_LONG_READY, CATEGORY_SHORT_READY)
    assert any("数据不足" in reason for reason in result["reasons"])


def test_correlation_groups_cover_semiconductor_and_nasdaq_names():
    assert correlation_group("SKHYNIXUSDT") == "semiconductor"
    assert correlation_group("SOXSUSDT") == "semiconductor"
    assert correlation_group("SNXXUSDT") == "semiconductor"
    assert correlation_group("KORUUSDT") == "semiconductor"
    assert correlation_group("QQQUSDT") == "nasdaq"
    assert correlation_group("SPCXUSDT") == "nasdaq"
    grouped = group_ready_signals([
        {"symbol": "SOXSUSDT", "direction": "short", "confidence": 0.7, "worst_loss": 100.0},
        {"symbol": "SKHYNIXUSDT", "direction": "short", "confidence": 0.9, "worst_loss": 80.0},
        {"symbol": "BTCUSDT", "direction": "long", "confidence": 0.8, "worst_loss": 50.0},
    ])
    by_lead = {items[0]["symbol"]: items for items in grouped}
    assert [row["symbol"] for row in by_lead["SKHYNIXUSDT"]] == ["SKHYNIXUSDT", "SOXSUSDT"]
    assert by_lead["BTCUSDT"][0]["symbol"] == "BTCUSDT"


def test_ai_validator_keeps_rules_and_discards_changed_numbers():
    system = {"symbol": "BTCUSDT", "price": 100.0, "trigger_price": 100.0, "stop_price": 95.0,
              "target1": 110.0, "target2": 120.0, "rr": 2.0, "suggested_notional": 2000.0,
              "worst_loss": 100.0}
    good = {"symbol": "BTCUSDT", "direction": "long", "confidence": 0.72, "reasons": ["structure"],
            "invalidations": ["below stop"], "risk_notes": ["size down"], "stop_price": 95.0}
    accepted_item = validate_ai_item(good, system)
    assert accepted_item["confidence"] == 0.72
    assert accepted_item["riskNotes"] == ["size down"]
    bad = {**good, "stop_price": 90.0}
    with pytest.raises(AIError):
        validate_ai_item(bad, system)
    accepted = validate_ai_response({"items": [good, bad]}, [system])
    assert set(accepted) == {"BTCUSDT"}


def test_outcome_first_touch_and_mfe_mae():
    signal = {"direction": "long", "trigger_price": 100.0, "stop_price": 95.0, "target1": 110.0}
    candles = [
        {"ot": 0, "h": 103.0, "l": 98.0},
        {"ot": 900_000, "h": 111.0, "l": 99.0},
    ]
    result = evaluate_signal(signal, candles, horizon_hours=24)
    assert result["outcome"] == "target1_first"
    assert result["mfe_pct"] == pytest.approx(11.0)
    assert result["mae_pct"] == pytest.approx(-2.0)
    stop_first = evaluate_signal(signal, [{"ot": 0, "h": 101.0, "l": 94.0}], horizon_hours=24)
    assert stop_first["outcome"] == "stop_first"


def test_experience_rules_are_candidates_only():
    rows = [{"category": "long_ready", "outcome": "stop_first"} for _ in range(4)]
    rules = derive_experience_rules(rows)
    assert rules and all(rule["status"] == "candidate" for rule in rules)


@pytest.mark.asyncio
async def test_ai_settings_api_masks_key_and_requires_auth(async_client):
    from app.core.database import get_session_factory
    from app.core.security import create_access_token
    from app.models.domain import User
    assert (await async_client.get("/api/opportunity-scan/latest")).status_code == 401
    async with get_session_factory()() as db:
        user = User(username="admin", password_hash="unused-in-this-test", role="admin", is_active=True)
        db.add(user)
        plain = User(username="plain", password_hash="unused-in-this-test", role="user", is_active=True)
        db.add(plain)
        await db.commit()
        await db.refresh(user)
        await db.refresh(plain)
        token = create_access_token(user.id, user.username, user.role, user.session_version)
        plain_token = create_access_token(plain.id, plain.username, plain.role, plain.session_version)
    headers = {"Authorization": f"Bearer {token}"}
    plain_headers = {"Authorization": f"Bearer {plain_token}"}
    assert (await async_client.get("/api/opportunity-scan/ai-settings", headers=plain_headers)).status_code == 403
    assert (await async_client.put("/api/opportunity-scan/ai-settings", headers=plain_headers,
                                    json={"enabled": True})).status_code == 403
    response = await async_client.put("/api/opportunity-scan/ai-settings", headers=headers, json={
        "enabled": True, "baseUrl": "https://ai.example.com/v1", "model": "test-model",
        "apiKey": "super-secret-key", "maxSymbols": 6, "timeoutSec": 12,
    })
    assert response.status_code == 200
    item = response.json()["item"]
    assert item["apiKeyConfigured"] is True
    assert "super-secret-key" not in json.dumps(item)
    # Omitted secret fields must not clear the saved key.
    update = await async_client.put("/api/opportunity-scan/ai-settings", headers=headers, json={"maxSymbols": 4})
    assert update.status_code == 200 and update.json()["item"]["apiKeyConfigured"] is True
    latest = await async_client.get("/api/opportunity-scan/latest", headers=headers)
    assert latest.status_code == 200
    history = await async_client.get("/api/opportunity-scan/history", headers=headers)
    assert history.status_code == 200
    rules = await async_client.get("/api/opportunity-scan/experience-rules", headers=headers)
    assert rules.status_code == 200


class _FakeMarket:
    async def exchange_info(self):
        return [
            {"symbol": "BTCUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
            {"symbol": "ETHUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
            {"symbol": "NVDAUSDT", "quoteAsset": "USDT", "contractType": "TRADIFI_PERPETUAL", "underlyingType": "EQUITY", "status": "TRADING"},
        ]

    async def tickers_24h(self):
        return [
            {"symbol": "BTCUSDT", "quoteVolume": "9000000"},
            {"symbol": "ETHUSDT", "quoteVolume": "8000000"},
            {"symbol": "NVDAUSDT", "quoteVolume": "7000000"},
        ]

    async def klines(self, symbol, interval, limit):
        # 4h/1d 的长期趋势更强，1h 的近端结构留出足够目标空间；15m 供结果评估。
        scale = {"15m": 0.1, "1h": 0.2, "4h": 0.8, "1d": 3.0}.get(interval, 0.2)
        step = scale if symbol != "ETHUSDT" else -scale
        base = 100.0 if symbol != "ETHUSDT" else 200.0
        return _candles(limit, base, step)

    async def funding_rate(self, symbol):
        return 0.0001

    async def open_interest(self, symbol):
        return 1234.0


@pytest.mark.asyncio
async def test_scan_persists_rules_without_ai_and_holds_existing_position(async_client):
    from app.core.database import get_session_factory
    from app.core.security import create_access_token
    from app.models.domain import AccountOpenOrderSnapshot, CopyBinding, LeadSource, TradingAccount, User
    from app.services.opportunity_scan import service

    async with get_session_factory()() as db:
        user = User(username="scanner", password_hash="unused", role="admin", is_active=True)
        db.add(user)
        await db.flush()
        lead = LeadSource(name="scan-lead", portfolio_id="scan-portfolio")
        db.add(lead)
        await db.flush()
        db.add(TradingAccount(
            owner_user_id=user.id, name="scan-account", exchange="binance", environment="demo",
            encrypted_credentials="", api_key_masked="****", is_enabled=True,
            usdt_equity=10_000, avail_equity=10_000, positions_json=json.dumps([
                {"symbol": "ETHUSDT", "posSide": "long", "pos": 1.0, "avgPx": 190.0},
            ]),
        ))
        await db.flush()
        db.add(CopyBinding(name="scan-binding", lead_id=lead.id, account_id=1))
        db.add(AccountOpenOrderSnapshot(
            account_id=1, fetched_at_ms=1, complete=True, order_count=1,
            orders_json=json.dumps([{"instId": "BTCUSDT", "status": "NEW"}]),
        ))
        await db.commit()
        token = create_access_token(user.id, user.username, user.role, user.session_version)

    headers = {"Authorization": f"Bearer {token}"}
    # Exercise deterministic orchestration without the real public client.
    async with get_session_factory()() as db:
        scan = await service.run_scan(db, trigger="manual", market=_FakeMarket())
        latest = await service.get_latest_scan(db)
        assert scan.status == "ok"
        assert latest and latest["signals"]
        by_symbol = {row["symbol"]: row for row in latest["signals"]}
        assert by_symbol["BTCUSDT"]["category"] == "pullback_watch"
        assert any("真实结构目标" in reason for reason in by_symbol["BTCUSDT"]["reasons"])
        assert any("挂单" in note for note in by_symbol["BTCUSDT"]["riskNotes"])
        assert by_symbol["ETHUSDT"]["category"] == "hold_existing"
        assert by_symbol["NVDAUSDT"]["assetClass"] == "EQUITY"
        assert all(row["aiStatus"] in ("disabled", "no_candidates") for row in latest["signals"])


@pytest.mark.asyncio
async def test_account_context_excludes_accounts_without_enabled_binding(async_client):
    from app.core.database import get_session_factory
    from app.models.domain import CopyBinding, LeadSource, TradingAccount, User
    from app.services.opportunity_scan import service

    async with get_session_factory()() as db:
        user = User(username="equity-owner", password_hash="unused", role="admin", is_active=True)
        db.add(user)
        await db.flush()
        lead = LeadSource(name="equity-lead", portfolio_id="equity-portfolio")
        db.add(lead)
        await db.flush()
        active = TradingAccount(
            owner_user_id=user.id, name="active", exchange="binance", environment="demo",
            encrypted_credentials="", api_key_masked="****", is_enabled=True,
            usdt_equity=10_000, avail_equity=10_000,
            positions_json=json.dumps([{"symbol": "BTCUSDT", "posSide": "long", "pos": 1.0}]),
        )
        friend = TradingAccount(
            owner_user_id=user.id, name="friend-disabled", exchange="binance", environment="demo",
            encrypted_credentials="", api_key_masked="****", is_enabled=True,
            usdt_equity=50_000, avail_equity=50_000,
            positions_json=json.dumps([{"symbol": "QQQUSDT", "posSide": "long", "pos": 5.0}]),
        )
        db.add_all([active, friend])
        await db.flush()
        db.add_all([
            CopyBinding(name="enabled", lead_id=lead.id, account_id=active.id, is_enabled=True),
            CopyBinding(name="disabled", lead_id=lead.id, account_id=friend.id, is_enabled=False),
        ])
        await db.commit()
        context = await service._account_context(db)

    assert context["equity"] == pytest.approx(10_000.0)
    assert "BTCUSDT" in context["positions"]
    assert "QQQUSDT" not in context["positions"]


@pytest.mark.asyncio
async def test_notify_dedup_and_correlation_aggregation(async_client, monkeypatch):
    from app.core.database import get_session_factory
    from app.models.domain import OpportunityScan, OpportunitySignal, utcnow
    from app.services.opportunity_scan import service
    from app.services.notifier.service import NotificationService
    from sqlalchemy import select

    sent: list[str] = []
    async def fake_dispatch(config, title, message, event_type="info"):
        sent.append(message)
        return {"outbox": {"ok": True}}

    monkeypatch.setattr(NotificationService, "dispatch", staticmethod(fake_dispatch))
    now = utcnow()
    async with get_session_factory()() as db:
        from app.models.domain import SystemConfig
        config = await db.scalar(select(SystemConfig).where(SystemConfig.key == "notifications"))
        assert config is not None
        config.value_json = json.dumps({
            "outbox_enabled": True, "outbox_path": "notifications/opportunity-test.jsonl",
        })
        old_scan = OpportunityScan(created_at=now - timedelta(hours=2), trigger="scheduled", status="ok")
        current = OpportunityScan(created_at=now, trigger="scheduled", status="ok")
        db.add_all([old_scan, current])
        await db.flush()
        db.add(OpportunitySignal(
            scan_id=old_scan.id, symbol="QQQUSDT", asset_class="EQUITY", category="long_ready",
            direction="long", trigger_price=100.0, created_at=now - timedelta(hours=2),
        ))
        await db.commit()
        ready = [
            {"symbol": "SOXSUSDT", "direction": "short", "confidence": 0.7, "trigger_price": 40.0,
             "stop_price": 42.0, "target1": 35.0, "rr": 2.5, "worst_loss": 100.0,
             "correlation_hint": "同属半导体板块"},
            {"symbol": "SKHYNIXUSDT", "direction": "short", "confidence": 0.9, "trigger_price": 200.0,
             "stop_price": 208.0, "target1": 180.0, "rr": 2.5, "worst_loss": 200.0,
             "correlation_hint": "同属半导体板块"},
            {"symbol": "QQQUSDT", "direction": "long", "confidence": 0.8, "trigger_price": 100.2,
             "stop_price": 98.0, "target1": 106.0, "rr": 2.6, "worst_loss": 150.0},
        ]
        await service._notify_ready(db, ready, scan_id=current.id)

    assert len(sent) == 1
    message = sent[0]
    assert "SKHYNIXUSDT" in message and "SOXSUSDT" in message
    assert "同方向相关" in message and "合计最坏亏损 300.00" in message
    assert "QQQUSDT" not in message
