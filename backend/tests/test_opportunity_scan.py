from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.opportunity_scan.ai import AIError, validate_ai_item, validate_ai_response
from app.services.opportunity_scan.outcomes import derive_experience_rules, evaluate_signal
from app.services.opportunity_scan.rules import (
    CATEGORY_EXCLUDED, CATEGORY_LONG_READY, CATEGORY_PULLBACK_WATCH, CATEGORY_SHORT_READY,
    CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT, classify,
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
    result = classify(symbol="ETHUSDT", asset_class="COIN",
                      indicators=_indicators(190.0, 192.0, 195.0, atr=5.0, rsi=35.0), candles_1h=candles)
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
    from app.models.domain import AccountOpenOrderSnapshot, TradingAccount, User
    from app.services.opportunity_scan import service

    async with get_session_factory()() as db:
        user = User(username="scanner", password_hash="unused", role="admin", is_active=True)
        db.add(user)
        await db.flush()
        db.add(TradingAccount(
            owner_user_id=user.id, name="scan-account", exchange="binance", environment="demo",
            encrypted_credentials="", api_key_masked="****", is_enabled=True,
            usdt_equity=10_000, avail_equity=10_000, positions_json=json.dumps([
                {"symbol": "ETHUSDT", "posSide": "long", "pos": 1.0, "avgPx": 190.0},
            ]),
        ))
        await db.flush()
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
        assert by_symbol["BTCUSDT"]["category"] == "long_ready"
        assert any("挂单" in note for note in by_symbol["BTCUSDT"]["riskNotes"])
        assert by_symbol["ETHUSDT"]["category"] == "hold_existing"
        assert by_symbol["NVDAUSDT"]["assetClass"] == "EQUITY"
        assert all(row["aiStatus"] in ("disabled", "no_candidates") for row in latest["signals"])
