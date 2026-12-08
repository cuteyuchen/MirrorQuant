from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.services.opportunity_scan.ai import AIError, build_prompt, validate_ai_item, validate_ai_response
from app.services.opportunity_scan.market import COIN_POOL_SIZE, EQUITY_POOL_SIZE, select_symbol_pool
from app.services.opportunity_scan.outcomes import derive_experience_rules, evaluate_signal
from app.services.opportunity_scan.rules import (
    CATEGORY_EXCLUDED, CATEGORY_HOLD, CATEGORY_LONG_READY, CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH,
    CATEGORY_SHORT_READY, CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT, _nearest_levels, classify, correlation_group,
    compute_indicators, group_ready_signals,
)


def _candles(count: int, start: float, step: float, *, volume: float = 100.0,
             end_ms: int | None = None, interval_ms: int = 3600_000):
    rows = []
    price = start
    origin = (end_ms - count * interval_ms) if end_ms is not None else 0
    for index in range(count):
        opened = price
        price = start + step * (index + 1)
        ot = origin + index * interval_ms
        row = {"ot": ot, "o": opened, "h": max(opened, price) * 1.002,
               "l": min(opened, price) * 0.998, "c": price, "v": volume}
        if end_ms is not None:
            row["ct"] = ot + interval_ms - 1
        rows.append(row)
    return rows


def _swing_candles(count: int, start: float, step: float, *, swing_high: float | None = None,
                   swing_low: float | None = None, end_ms: int | None = None, interval_ms: int = 3600_000):
    rows = _candles(count, start, step, end_ms=end_ms, interval_ms=interval_ms)
    if swing_high is not None:
        rows[-5]["h"] = swing_high
    if swing_low is not None:
        rows[-5]["l"] = swing_low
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
    candles = _swing_candles(40, 100.0, 0.2, swing_high=135.0)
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
    candles = _swing_candles(40, 100.0, 0.2, swing_high=135.0)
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
    candles = _swing_candles(40, 200.0, -0.2, swing_low=175.0)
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
    candles = _swing_candles(40, 100.0, 0.01, swing_high=111.0)
    indicators = _indicators(110.0, 108.0, 105.0, atr=20.0)
    indicators["donchian20_1h"] = {"upper": 140.0, "lower": 80.0}
    result = classify(symbol="SOLUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] != CATEGORY_LONG_READY
    assert result["rr"] is not None and result["rr"] < 1.5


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
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    for key in ("ema20_15m", "ema50_15m", "last_close_15m", "last_low_15m", "last_high_15m", "candles_15m"):
        indicators.pop(key)
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_WAIT_LONG
    assert any("15分钟" in reason for reason in result["reasons"])


def test_15m_pullback_break_blocks_ready_even_with_1h_confirmation():
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["last_low_15m"] = 90.0
    result = classify(symbol="BTCUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["category"] == CATEGORY_WAIT_LONG
    assert any("15分钟" in reason for reason in result["reasons"])


def test_15m_close_must_reclaim_trigger_not_just_approach_it():
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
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
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0)
    indicators["donchian20_1h"] = {"upper": 140.0, "lower": 90.0}
    result = classify(symbol="XAUUSDT", asset_class="EQUITY", indicators=indicators, candles_1h=candles)
    assert result["target1"] == 125.0 and result["target2"] == 140.0
    assert result["target1"] != result["target2"]


def test_xau_commodity_contract_obeys_heat_and_15m_gates():
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    indicators = _indicators(110.0, 108.0, 105.0, atr=5.0, rsi=72.0)
    result = classify(symbol="XAUUSDT", asset_class="EQUITY", indicators=indicators, candles_1h=candles)
    assert result["category"] != CATEGORY_LONG_READY
    assert any("过热" in reason for reason in result["reasons"])


def test_overheat_downgrades_long_and_short():
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    hot = classify(symbol="QQQUSDT", asset_class="EQUITY",
                   indicators={**_indicators(110.0, 108.0, 105.0, atr=5.0, rsi=74.0),
                               "bollinger_position_4h": 0.97}, candles_1h=candles)
    assert hot["category"] == CATEGORY_PULLBACK_WATCH
    assert any("过热" in reason for reason in hot["reasons"])
    short_candles = _swing_candles(40, 200.0, -0.2, swing_low=175.0)
    cold = classify(symbol="SOXSUSDT", asset_class="EQUITY",
                    indicators={**_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=28.0),
                                "bollinger_position_4h": 0.03}, candles_1h=short_candles)
    assert cold["category"] == CATEGORY_REBOUND_WATCH


def test_missing_momentum_indicators_are_observation_only():
    candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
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
        interval_ms = {"15m": 900_000, "1h": 3600_000, "4h": 14_400_000, "1d": 86_400_000}.get(interval, 3600_000)
        step = scale if symbol != "ETHUSDT" else -scale
        base = 100.0 if symbol != "ETHUSDT" else 200.0
        return _candles(limit, base, step, end_ms=int(time.time() * 1000), interval_ms=interval_ms)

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
        assert latest["summary"]["pool"] == {"coin": COIN_POOL_SIZE, "equity": EQUITY_POOL_SIZE}
        assert latest["summary"]["opportunities"] == 0
        assert latest["summary"]["dataIssues"] == 0
        assert by_symbol["BTCUSDT"]["dataReliability"] == 100
        assert by_symbol["BTCUSDT"]["analysis"]["funding"]["open_interest"] == pytest.approx(1234.0)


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


def test_select_symbol_pool_caps_coins_at_5_and_equities_at_30():
    assert COIN_POOL_SIZE == 5
    assert EQUITY_POOL_SIZE == 30
    info = [
        {"symbol": f"COIN{i}USDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"}
        for i in range(8)
    ] + [
        {"symbol": f"EQ{i}USDT", "quoteAsset": "USDT", "contractType": "TRADIFI_PERPETUAL",
         "underlyingType": "EQUITY", "status": "TRADING"}
        for i in range(34)
    ]
    tickers = [
        {"symbol": f"COIN{i}USDT", "quoteVolume": str(1000 + i)} for i in range(8)
    ] + [
        {"symbol": f"EQ{i}USDT", "quoteVolume": str(5000 + i)} for i in range(34)
    ]
    pool = select_symbol_pool(info, tickers)
    coins = [item for item in pool if item["asset_class"] == "COIN"]
    equities = [item for item in pool if item["asset_class"] == "EQUITY"]
    assert len(coins) == 5
    assert len(equities) == 30
    assert [item["symbol"] for item in coins] == ["COIN7USDT", "COIN6USDT", "COIN5USDT", "COIN4USDT", "COIN3USDT"]
    assert [item["symbol"] for item in equities][0] == "EQ33USDT"
    assert [item["symbol"] for item in equities][-1] == "EQ4USDT"


def test_classify_execution_score_bands_and_is_opportunity():
    long_candles = _swing_candles(40, 100.0, 0.2, swing_high=125.0)
    ready_strong = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators=_indicators(110.0, 108.0, 105.0, atr=5.0), candles_1h=long_candles, equity=10_000.0,
    )
    ready_base = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators={**_indicators(110.0, 108.0, 105.0, atr=5.0), "volume_ratio_1h": 0.8},
        candles_1h=long_candles, equity=10_000.0,
    )
    assert ready_strong["category"] == CATEGORY_LONG_READY
    assert ready_strong["is_opportunity"] is True
    assert 70 <= ready_base["execution_score"] <= ready_strong["execution_score"] <= 100

    wait_1h_pending = classify(
        symbol="ETHUSDT", asset_class="COIN",
        indicators={**_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=42.0), "ema20_1h": 189.0, "ema50_1h": 191.0},
        candles_1h=_swing_candles(40, 200.0, -0.2, swing_low=175.0),
    )
    wait_15m_pending = classify(
        symbol="ETHUSDT", asset_class="COIN",
        indicators={**_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=42.0), "last_high_15m": 210.0},
        candles_1h=_swing_candles(40, 200.0, -0.2, swing_low=175.0),
    )
    assert wait_1h_pending["category"] == CATEGORY_WAIT_SHORT
    assert wait_15m_pending["category"] == CATEGORY_WAIT_SHORT
    assert wait_1h_pending["is_opportunity"] is True and wait_15m_pending["is_opportunity"] is True
    assert 40 <= wait_1h_pending["execution_score"] < wait_15m_pending["execution_score"] <= 69

    watch = classify(
        symbol="SOLUSDT", asset_class="COIN",
        indicators={**_indicators(110.0, 108.0, 105.0, atr=20.0), "donchian20_1h": {"upper": 111.0, "lower": 80.0}},
        candles_1h=_swing_candles(40, 100.0, 0.01, swing_high=111.0),
    )
    assert watch["category"] == CATEGORY_PULLBACK_WATCH
    assert watch["is_opportunity"] is False
    assert 20 <= watch["execution_score"] <= 39

    held = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators=_indicators(110.0, 108.0, 105.0), candles_1h=long_candles, held_side="long",
    )
    assert held["category"] == CATEGORY_HOLD and held["is_opportunity"] is False
    assert 0 < held["execution_score"] < 20

    neutral = _indicators(100.0, 100.0, 100.0)
    neutral.update({"ema20_4h": 101.0, "ema50_4h": 100.0, "last_close_4h": 100.0})
    excluded = classify(symbol="FLATUSDT", asset_class="COIN", indicators=neutral, candles_1h=_candles(40, 100.0, 0.0))
    assert excluded["category"] == CATEGORY_EXCLUDED and excluded["is_opportunity"] is False
    assert 0 < excluded["execution_score"] < 20

    failed = classify(symbol="FAILUSDT", asset_class="COIN", indicators={}, candles_1h=[], api_error="Timeout")
    assert failed["category"] == CATEGORY_EXCLUDED and failed["is_opportunity"] is False
    assert failed["execution_score"] == 0


def test_classify_data_reliability_issues_and_analysis_fields():
    candles = _candles(40, 100.0, 0.2)
    ok_res = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators=_indicators(110.0, 108.0, 105.0, atr=5.0),
        candles_1h=candles, funding_rate=0.0001,
    )
    assert ok_res["data_reliability"] == 100
    assert ok_res["data_issues"] == []
    analysis = ok_res["analysis"]
    assert set(analysis.keys()) == {"technical", "funding", "sentiment"}
    assert analysis["technical"]["bias_4h"] == "up"
    assert analysis["technical"]["bias_1h"] == "up"
    assert analysis["technical"]["rsi_1h"] == 60.0 and analysis["technical"]["rsi_4h"] == 60.0
    assert analysis["technical"]["macd_hist_1h"] == 0.5 and analysis["technical"]["macd_hist_4h"] == 0.4
    assert analysis["technical"]["volume_ratio_1h"] == 1.3
    assert isinstance(analysis["technical"]["summary"], str) and len(analysis["technical"]["summary"]) > 5
    assert analysis["funding"] == {"rate": 0.0001, "open_interest": None, "assessment": "正常"}
    assert -100 <= analysis["sentiment"]["score"] <= 100
    assert analysis["sentiment"]["label"] in ("偏多", "过热", "中性", "偏空", "极度偏空")
    assert "非新闻" in analysis["sentiment"]["summary"]
    assert all(word in analysis["sentiment"]["summary"] for word in ("强弱指标", "布林位置", "量比", "资金费率"))

    suspect_jump = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators={**_indicators(110.0, 108.0, 105.0), "jump_suspect_4h": True},
        candles_1h=candles, funding_rate=0.0008,
    )
    assert suspect_jump["data_quality"] == "suspect"
    assert 0 < suspect_jump["data_reliability"] <= 55
    assert any("跳变" in issue for issue in suspect_jump["data_issues"])
    assert suspect_jump["analysis"]["funding"]["assessment"] == "偏热"

    suspect_funding = classify(
        symbol="BTCUSDT", asset_class="COIN",
        indicators=_indicators(110.0, 108.0, 105.0),
        candles_1h=candles, funding_rate=0.005,
    )
    assert suspect_funding["data_reliability"] <= 55
    assert any("资金费率" in issue for issue in suspect_funding["data_issues"])
    assert suspect_funding["analysis"]["funding"]["assessment"] == "极端"

    missing_res = classify(symbol="NONEUSDT", asset_class="COIN", indicators={}, candles_1h=[])
    assert missing_res["data_reliability"] == 0
    assert missing_res["data_issues"]
    assert missing_res["analysis"]["funding"]["assessment"] == "缺失"


def test_serialize_signal_handles_legacy_records_without_crashing():
    from app.models.domain import OpportunitySignal
    from app.services.opportunity_scan.service import serialize_signal

    legacy_ready = OpportunitySignal(
        id=1, scan_id=1, symbol="BTCUSDT", asset_class="COIN", category="long_ready", direction="long",
        price=100.0, trigger_price=100.0, stop_price=95.0, target1=110.0, rr=2.0, confidence=0.82,
        system_json=json.dumps({"price": 100.0, "data_quality": "ok", "reasons": ["旧格式记录"]}),
        ai_status="disabled",
    )
    s_ready = serialize_signal(legacy_ready)
    assert s_ready["isOpportunity"] is True
    assert s_ready["executionScore"] >= 70
    assert s_ready["dataReliability"] == 100
    assert s_ready["dataIssues"] == []
    assert s_ready["analysis"]["technical"]["bias_4h"] == "up"

    legacy_suspect = OpportunitySignal(
        id=2, scan_id=1, symbol="DOGEUSDT", asset_class="COIN", category="pullback_watch", direction="long",
        confidence=0.25,
        system_json=json.dumps({"data_quality": "suspect", "reasons": ["4小时历史价格存在异常跳变"]}),
        ai_status="disabled",
    )
    s_suspect = serialize_signal(legacy_suspect)
    assert s_suspect["isOpportunity"] is False
    assert 20 <= s_suspect["executionScore"] <= 39
    assert s_suspect["dataReliability"] <= 55
    assert s_suspect["dataIssues"]

    legacy_broken = OpportunitySignal(
        id=3, scan_id=1, symbol="BADUSDT", asset_class="COIN", category="excluded", direction="neutral",
        system_json="{not-json", ai_status="disabled",
    )
    s_broken = serialize_signal(legacy_broken)
    assert s_broken["isOpportunity"] is False
    assert 0 <= s_broken["executionScore"] < 20
    assert s_broken["dataReliability"] == 100
    assert "technical" in s_broken["analysis"]

    legacy_error = OpportunitySignal(
        id=4, scan_id=1, symbol="ERRUSDT", asset_class="COIN", category="excluded", direction="neutral",
        system_json=json.dumps({"data_quality": "error"}), ai_status="disabled",
    )
    s_err = serialize_signal(legacy_error)
    assert s_err["executionScore"] == 0
    assert s_err["dataReliability"] == 0
    assert s_err["dataIssues"]


def test_serialize_scan_derives_opportunities_for_legacy_summary():
    from app.models.domain import OpportunityScan
    from app.services.opportunity_scan.service import serialize_scan

    scan = OpportunityScan(
        id=7, trigger="scheduled", status="ok",
        summary_json=json.dumps({
            "counts": {"wait_short": 1, "excluded": 14}, "total": 15, "ready": 0,
        }),
    )
    out = serialize_scan(scan, [])
    assert out["summary"]["opportunities"] == 1
    assert out["summary"]["ready"] == 0


@pytest.mark.asyncio
async def test_data_checks_penalties_and_error_path_in_run_scan(async_client):
    from app.core.database import get_session_factory
    from app.services.opportunity_scan import service

    now = datetime(2026, 12, 1, 10, 2, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    class _MixedMarket:
        async def exchange_info(self):
            return [
                {"symbol": "BTCUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
                {"symbol": "ETHUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
                {"symbol": "FAILUSDT", "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"},
            ]

        async def tickers_24h(self):
            return [
                {"symbol": "BTCUSDT", "quoteVolume": "9000000"},
                {"symbol": "ETHUSDT", "quoteVolume": "8000000"},
                {"symbol": "FAILUSDT", "quoteVolume": "7000000"},
            ]

        async def klines(self, symbol, interval, limit):
            if symbol == "FAILUSDT":
                raise RuntimeError("boom-timeout")
            interval_ms = {"15m": 900_000, "1h": 3600_000, "4h": 14_400_000, "1d": 86_400_000}[interval]
            if symbol == "ETHUSDT" and interval == "1h":
                # 数量不足 (<60) 且过旧 (3 小时前收线)
                return _candles(30, 100.0, 0.2, end_ms=now_ms - 3 * 3600_000, interval_ms=interval_ms)
            return _candles(limit, 100.0, 0.2, end_ms=now_ms, interval_ms=interval_ms)

        async def funding_rate(self, symbol):
            return None if symbol == "BTCUSDT" else 0.0001

        async def open_interest(self, symbol):
            return None if symbol == "BTCUSDT" else 555.0

    async with get_session_factory()() as db:
        scan = await service.run_scan(db, trigger="manual", market=_MixedMarket(), now=now)
        latest = await service.get_latest_scan(db)
        assert scan.status == "partial"
        by_symbol = {row["symbol"]: row for row in latest["signals"]}
        btc = by_symbol["BTCUSDT"]
        eth = by_symbol["ETHUSDT"]
        fail = by_symbol["FAILUSDT"]

        # 资金或持仓量缺失 -> 小幅下调
        assert 85 <= btc["dataReliability"] < 100
        assert any("资金费率" in item for item in btc["dataIssues"])
        assert any("持仓量" in item for item in btc["dataIssues"])
        assert btc["system"]["data_checks"]["funding_fetched"] is False
        assert btc["system"]["data_checks"]["open_interest_fetched"] is False

        # 1小时数量不足与过旧 -> 明显下调
        assert eth["dataReliability"] < btc["dataReliability"]
        assert eth["dataReliability"] <= 55
        assert any("数量不足" in item for item in eth["dataIssues"])
        assert any("过旧" in item for item in eth["dataIssues"])
        assert eth["analysis"]["funding"]["open_interest"] == pytest.approx(555.0)

        # 错误路径
        assert fail["dataReliability"] == 0
        assert fail["executionScore"] == 0
        assert fail["dataIssues"]
        assert latest["summary"]["dataIssues"] == 3
        assert latest["summary"]["pool"] == {"coin": 5, "equity": 30}


@pytest.mark.asyncio
async def test_ai_candidate_selection_and_prompt_fields(async_client, monkeypatch):
    from app.core.database import get_session_factory
    from app.services.opportunity_scan import ai, service

    now = datetime(2026, 12, 1, 10, 2, tzinfo=timezone.utc)
    now_ms = int(now.timestamp() * 1000)

    class _CandidateMarket:
        async def exchange_info(self):
            return [
                {"symbol": s, "quoteAsset": "USDT", "contractType": "PERPETUAL", "status": "TRADING"}
                for s in ("READYUSDT", "WAIT1USDT", "WAIT2USDT", "FLATUSDT")
            ]

        async def tickers_24h(self):
            return [{"symbol": s, "quoteVolume": "9000000"} for s in ("READYUSDT", "WAIT1USDT", "WAIT2USDT", "FLATUSDT")]

        async def klines(self, symbol, interval, limit):
            interval_ms = {"15m": 900_000, "1h": 3600_000, "4h": 14_400_000, "1d": 86_400_000}[interval]
            return _candles(limit, 100.0, 0.2, end_ms=now_ms, interval_ms=interval_ms)

        async def funding_rate(self, symbol):
            return 0.0001

        async def open_interest(self, symbol):
            return 1000.0

    # Inject deterministic indicators per symbol so we cover ready + two wait + one excluded.
    def fake_compute(c4, c1, c15=None):
        return {"tag_price": c1[-1]["c"]}

    preset = {
        "READYUSDT": {**_indicators(110.0, 108.0, 105.0, atr=5.0), "volume_ratio_1h": 1.6},
        "WAIT1USDT": {**_indicators(110.0, 108.0, 105.0, atr=5.0), "last_low_15m": 90.0, "volume_ratio_1h": 1.3},
        "WAIT2USDT": {**_indicators(110.0, 108.0, 105.0, atr=5.0), "ema20_1h": 111.0, "ema50_1h": 112.0, "volume_ratio_1h": 0.7},
        "FLATUSDT": {**_indicators(100.0, 100.0, 100.0), "ema20_4h": 101.0, "ema50_4h": 100.0, "last_close_4h": 100.0},
    }
    calls: dict = {}

    async def fake_collect(client, symbol, *, include_15m=True):
        return {
            "15m": _candles(60, 96.0, 0.1, end_ms=now_ms, interval_ms=900_000),
            "1h": _swing_candles(60, 96.0, 0.2, swing_high=125.0, end_ms=now_ms, interval_ms=3600_000),
            "4h": _candles(60, 96.0, 0.2, end_ms=now_ms, interval_ms=14_400_000),
            "1d": _candles(60, 96.0, 0.2, end_ms=now_ms, interval_ms=86_400_000),
            "funding": 0.0001,
            "open_interest": 1000.0,
            "_symbol": symbol,
        }

    def fake_classify(*, symbol, asset_class, indicators, candles_1h, equity=0.0, held_side=None, funding_rate=None, api_error=None, data_error=None, risk_pct=1.0):
        return classify(
            symbol=symbol, asset_class=asset_class, indicators=preset[symbol],
            candles_1h=candles_1h, equity=equity, held_side=held_side, funding_rate=funding_rate,
            api_error=api_error, data_error=data_error, risk_pct=risk_pct,
        )

    async def fake_request_ai(*, base_url, model, api_key, signals, experience_rules, timeout_sec):
        calls["signals"] = signals
        calls["prompt"] = build_prompt(signals, experience_rules)
        # Return one valid judgement and one tampered stop_price to ensure validation rejects altered numbers.
        raw_payload = {
            "items": [
                {"symbol": signals[0]["symbol"], "direction": "long", "confidence": 0.88,
                 "reasons": ["趋势结构完整"], "invalidations": [], "risk_notes": []},
                {"symbol": signals[1]["symbol"], "direction": "long", "confidence": 0.7,
                 "reasons": ["尝试篡改止损"], "invalidations": [], "risk_notes": [],
                 "stop_price": (signals[1]["stop_price"] or 0.0) - 5.0},
            ]
        }
        return ai.validate_ai_response(raw_payload, signals)

    monkeypatch.setattr(service, "collect_market_context", fake_collect)
    monkeypatch.setattr(service, "compute_indicators", fake_compute)
    monkeypatch.setattr(service, "classify", fake_classify)
    monkeypatch.setattr(ai, "request_ai", fake_request_ai)

    async with get_session_factory()() as db:
        await service.save_ai_settings(db, {
            "enabled": True, "base_url": "https://ai.example.com/v1", "model": "test-model", "max_symbols": 2,
        })
        await db.commit()
        await service.run_scan(db, trigger="manual", market=_CandidateMarket(), now=now)
        latest = await service.get_latest_scan(db)

    sent = calls["signals"]
    assert [item["symbol"] for item in sent] == ["READYUSDT", "WAIT1USDT"]
    assert sent[0]["execution_score"] >= sent[1]["execution_score"]
    for field in ("execution_score", "data_reliability", "data_issues", "analysis"):
        assert field in calls["prompt"]

    by_symbol = {row["symbol"]: row for row in latest["signals"]}
    assert latest["summary"]["opportunities"] == 3
    assert by_symbol["READYUSDT"]["aiStatus"] == "ok"
    assert by_symbol["WAIT1USDT"]["aiStatus"] == "rejected"
    assert by_symbol["WAIT2USDT"]["aiStatus"] == "not_reviewed"
    assert by_symbol["FLATUSDT"]["aiStatus"] == "disabled"


def test_target1_uses_nearest_confirmed_1h_swing_high_and_leaves_channel_for_target2_long():
    # 近端存在已确认摆动高点 114.0（左右已收线K线高点均低于它），且通道上沿/极端高点在更远的 126.0：
    # target1 必须取近端摆动高点 114.0，通道上沿只能作 target2；最新未确认高点/插针不得当 target1。
    candles = _candles(40, 100.0, 0.1)
    candles[-15]["h"] = 126.0  # 20周期通道上沿 & 40根前高
    candles[-6]["h"] = 114.0   # 近端已确认摆动高点（左右 -7 与 -5 均低于 114.0）
    candles[-1]["c"] = 108.0
    candles[-1]["h"] = 128.0   # 最新一根的插针没有右侧确认 K 线，只能作 target2 候选，不能作 target1
    indicators = {
        **_indicators(108.0, 106.0, 103.0, atr=3.0),
        "donchian20_1h": {"upper": 126.0, "lower": 99.0},
    }

    levels = _nearest_levels("long", indicators, candles)
    assert levels["target1"] == pytest.approx(114.0)
    assert levels["target1_source"] == "1小时已确认摆动高点"
    assert levels["target2"] == pytest.approx(128.0)
    expected_stop_low = min(float(c["l"]) for c in candles[-21:-1])
    assert levels["structure_stop"] == pytest.approx(expected_stop_low)

    # 通道上沿 126.0 远于近端摆动高点 114.0 时，RR 按 114.0 计算而不是 126.0
    result = classify(symbol="EVAAUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["target1"] == pytest.approx(114.0)
    assert result["target2"] == pytest.approx(128.0)
    stop_price = min(expected_stop_low, 108.0 - 3.0 * 1.5)
    assert result["rr"] == pytest.approx((114.0 - 108.0) / (108.0 - stop_price), rel=1e-4)
    assert any("1小时已确认摆动高点" in reason for reason in result["reasons"])


def test_target1_is_none_on_monotonic_new_high_without_confirmed_swing_long():
    # 单边新高序列：即使 20 周期通道上沿高于现价，没有已确认摆动高点时 target1 必须为 None，不得用通道上沿顶替。
    candles = _candles(40, 100.0, 0.2)
    indicators = {
        **_indicators(110.0, 108.0, 105.0, atr=5.0),
        "donchian20_1h": {"upper": 140.0, "lower": 95.0},
    }
    levels = _nearest_levels("long", indicators, candles)
    assert levels["target1"] is None
    assert levels["target1_source"] is None
    assert levels["target2"] is None

    result = classify(symbol="EVAAUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["target1"] is None
    assert result["target2"] is None
    assert result["rr"] is None
    assert result["category"] == CATEGORY_PULLBACK_WATCH


def test_target1_uses_nearest_confirmed_1h_swing_low_and_leaves_channel_for_target2_short():
    # 对称空头：近端已确认摆动低点 184.0，通道下沿/40根极低 170.0 -> target1=184.0, target2=170.0。
    candles = _candles(40, 200.0, -0.1)
    candles[-15]["l"] = 170.0  # 20周期通道下沿 & 40根前低
    candles[-6]["l"] = 184.0   # 近端已确认摆动低点
    candles[-1]["c"] = 192.0
    candles[-1]["l"] = 191.5
    indicators = {
        **_indicators(192.0, 194.0, 197.0, atr=3.0, rsi=35.0),
        "donchian20_1h": {"upper": 205.0, "lower": 170.0},
        "candles_15m": [{"o": 192.1, "c": 192.0, "h": 192.2, "l": 191.8}] * 3,
    }

    levels = _nearest_levels("short", indicators, candles)
    assert levels["target1"] == pytest.approx(184.0)
    assert levels["target1_source"] == "1小时已确认摆动低点"
    assert levels["target2"] == pytest.approx(170.0)
    expected_stop_high = max(float(c["h"]) for c in candles[-21:-1])
    assert levels["structure_stop"] == pytest.approx(expected_stop_high)

    result = classify(symbol="ETHUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["target1"] == pytest.approx(184.0)
    assert result["target2"] == pytest.approx(170.0)
    assert any("1小时已确认摆动低点" in reason for reason in result["reasons"])


def test_target1_is_none_on_monotonic_new_low_without_confirmed_swing_short():
    # 单边新低序列：即使通道下沿低于现价，没有已确认摆动低点时 target1 必须为 None，不给进场结论。
    candles = _candles(40, 200.0, -0.2)
    indicators = {
        **_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=35.0),
        "donchian20_1h": {"upper": 205.0, "lower": 160.0},
        "candles_15m": [{"o": 190.1, "c": 190.0, "h": 190.2, "l": 189.8}] * 3,
    }
    levels = _nearest_levels("short", indicators, candles)
    assert levels["target1"] is None
    assert levels["target1_source"] is None
    assert levels["target2"] is None

    result = classify(symbol="ETHUSDT", asset_class="COIN", indicators=indicators, candles_1h=candles)
    assert result["target1"] is None
    assert result["target2"] is None
    assert result["rr"] is None
    assert result["category"] == CATEGORY_REBOUND_WATCH


def test_opportunity_scan_scheduler_switch(monkeypatch):
    # 机会扫描总开关：默认开；MQ_ENABLE_OPPORTUNITY_SCAN=false 时关。
    # main.py 只在开关开时才启动整点调度器，手动触发接口不受影响。
    from app.core.config import Settings

    monkeypatch.delenv("MQ_ENABLE_OPPORTUNITY_SCAN", raising=False)
    assert Settings().enable_opportunity_scan is True
    monkeypatch.setenv("MQ_ENABLE_OPPORTUNITY_SCAN", "false")
    assert Settings().enable_opportunity_scan is False
    monkeypatch.setenv("MQ_ENABLE_OPPORTUNITY_SCAN", "true")
    assert Settings().enable_opportunity_scan is True
