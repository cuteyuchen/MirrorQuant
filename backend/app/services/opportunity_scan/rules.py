"""Deterministic opportunity rules. AI may describe these results but never alter them."""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence

CATEGORY_LONG_READY = "long_ready"
CATEGORY_SHORT_READY = "short_ready"
CATEGORY_WAIT_LONG = "wait_long"
CATEGORY_WAIT_SHORT = "wait_short"
CATEGORY_PULLBACK_WATCH = "pullback_watch"
CATEGORY_REBOUND_WATCH = "rebound_watch"
CATEGORY_HOLD = "hold_existing"
CATEGORY_EXCLUDED = "excluded"

READY_CATEGORIES = frozenset({CATEGORY_LONG_READY, CATEGORY_SHORT_READY})
ALL_CATEGORIES = frozenset({
    CATEGORY_LONG_READY, CATEGORY_SHORT_READY, CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT,
    CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH, CATEGORY_HOLD, CATEGORY_EXCLUDED,
})

CORRELATION_GROUPS = {
    "BTC": "crypto_major", "ETH": "crypto_major", "BNB": "crypto_major", "SOL": "crypto_major",
    "XRP": "crypto_major", "DOGE": "crypto_major", "ADA": "crypto_major", "AVAX": "crypto_major",
    "LINK": "crypto_major", "LTC": "crypto_major", "BCH": "crypto_major",
    "NVDA": "semiconductor", "AMD": "semiconductor", "AVGO": "semiconductor", "TSM": "semiconductor",
    "INTC": "semiconductor", "MU": "semiconductor", "ASML": "semiconductor", "QCOM": "semiconductor",
    "AAPL": "us_tech", "MSFT": "us_tech", "GOOGL": "us_tech", "META": "us_tech", "AMZN": "us_tech",
    "TSLA": "us_tech", "NFLX": "us_tech", "COIN": "crypto_equity", "MSTR": "crypto_equity",
    "MARA": "crypto_equity", "RIOT": "crypto_equity", "HOOD": "crypto_equity",
}
CORRELATION_LABELS = {
    "crypto_major": "同属主流币，价格高度相关",
    "semiconductor": "同属半导体板块",
    "us_tech": "同属美股科技板块",
    "crypto_equity": "同属加密资产相关股票",
}


def _finite(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _positive(value: Any) -> Optional[float]:
    result = _finite(value)
    return result if result is not None and result > 0 else None


def _round(value: Optional[float], digits: int = 8) -> Optional[float]:
    return round(value, digits) if value is not None and math.isfinite(value) else None


def calc_ema(values: Sequence[float], period: int) -> Optional[float]:
    if period <= 0 or len(values) < period:
        return None
    k = 2.0 / (period + 1.0)
    ema = sum(float(v) for v in values[:period]) / period
    for value in values[period:]:
        ema = float(value) * k + ema * (1.0 - k)
    return ema


def calc_rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for index in range(1, len(closes)):
        change = float(closes[index]) - float(closes[index - 1])
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for index in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[index]) / period
        avg_loss = (avg_loss * (period - 1) + losses[index]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def calc_macd_hist(closes: Sequence[float]) -> Optional[float]:
    if len(closes) < 35:
        return None
    def ema_series(values: Sequence[float], period: int) -> List[float]:
        k = 2.0 / (period + 1.0)
        out = [float(values[0])]
        for value in values[1:]:
            out.append(float(value) * k + out[-1] * (1.0 - k))
        return out
    fast = ema_series(closes, 12)
    slow = ema_series(closes, 26)
    diffs = [a - b for a, b in zip(fast, slow)]
    signal = ema_series(diffs, 9)
    return diffs[-1] - signal[-1]


def calc_atr(candles: Sequence[Dict[str, float]], period: int = 14) -> Optional[float]:
    if len(candles) < period + 1:
        return None
    trs: List[float] = []
    for index in range(1, len(candles)):
        high, low = float(candles[index]["h"]), float(candles[index]["l"])
        prev_close = float(candles[index - 1]["c"])
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def donchian(candles: Sequence[Dict[str, float]], period: int = 20) -> Dict[str, Optional[float]]:
    # Exclude the just-closed candle: including its own high/low would place
    # target one almost at the trigger and make nearly every RR look invalid.
    if len(candles) < period + 1:
        return {"upper": None, "lower": None}
    window = candles[-(period + 1):-1]
    return {
        "upper": max(float(c["h"]) for c in window),
        "lower": min(float(c["l"]) for c in window),
    }


def volume_ratio(candles: Sequence[Dict[str, float]], lookback: int = 20) -> Optional[float]:
    if len(candles) < lookback + 1:
        return None
    prior = [float(c.get("v", 0.0)) for c in candles[-(lookback + 1):-1]]
    avg = sum(prior) / len(prior) if prior else 0.0
    current = float(candles[-1].get("v", 0.0))
    return current / avg if avg > 0 else None


def _jump_suspect(candles: Sequence[Dict[str, float]]) -> bool:
    """Flag gaps that make long EMAs untrustworthy without hiding normal volatility."""
    if len(candles) < 30:
        return True
    gaps = []
    for prev, cur in zip(candles[-60:-1], candles[-59:]):
        prev_close = _positive(prev.get("c"))
        open_price = _positive(cur.get("o"))
        if prev_close and open_price:
            gaps.append(abs(open_price / prev_close - 1.0))
    if not gaps:
        return False
    ordered = sorted(gaps)
    median = ordered[len(ordered) // 2]
    return max(gaps) > 0.25 and max(gaps) > median * 8.0


def compute_indicators(candles_4h: Sequence[Dict[str, float]], candles_1h: Sequence[Dict[str, float]]) -> Dict[str, Any]:
    c4 = [float(c["c"]) for c in candles_4h]
    c1 = [float(c["c"]) for c in candles_1h]
    return {
        "ema20_4h": calc_ema(c4, 20),
        "ema50_4h": calc_ema(c4, 50),
        "ema200_4h": calc_ema(c4, 200),
        "ema20_1h": calc_ema(c1, 20),
        "ema50_1h": calc_ema(c1, 50),
        "rsi14_1h": calc_rsi(c1, 14),
        "rsi14_4h": calc_rsi(c4, 14),
        "macd_hist_1h": calc_macd_hist(c1),
        "macd_hist_4h": calc_macd_hist(c4),
        "atr14_1h": calc_atr(candles_1h, 14),
        "atr14_4h": calc_atr(candles_4h, 14),
        "donchian20_1h": donchian(candles_1h, 20),
        "volume_ratio_1h": volume_ratio(candles_1h, 20),
        "jump_suspect_4h": _jump_suspect(candles_4h),
        "last_close_4h": c4[-1] if c4 else None,
        "last_close_1h": c1[-1] if c1 else None,
    }


def derive_direction(indicators: Dict[str, Any]) -> str:
    price = _positive(indicators.get("last_close_4h"))
    ema20 = _positive(indicators.get("ema20_4h"))
    ema50 = _positive(indicators.get("ema50_4h"))
    if not price or not ema20 or not ema50:
        return "neutral"
    if price > ema20 > ema50:
        return "long"
    if price < ema20 < ema50:
        return "short"
    return "neutral"


def _confirmed_1h(direction: str, indicators: Dict[str, Any]) -> bool:
    price = _positive(indicators.get("last_close_1h"))
    ema20 = _positive(indicators.get("ema20_1h"))
    ema50 = _positive(indicators.get("ema50_1h"))
    if not price or not ema20 or not ema50:
        return False
    if direction == "long":
        return price > ema20 and price > ema50
    if direction == "short":
        return price < ema20 and price < ema50
    return False


def _nearest_levels(direction: str, indicators: Dict[str, Any], candles: Sequence[Dict[str, float]]) -> Dict[str, Optional[float]]:
    price = _positive(indicators.get("last_close_1h")) or _positive(indicators.get("last_close_4h"))
    don = indicators.get("donchian20_1h") or {}
    upper = _positive(don.get("upper"))
    lower = _positive(don.get("lower"))
    prior = candles[-41:-1] if len(candles) > 1 else candles
    highs = [float(c["h"]) for c in prior[-40:]]
    lows = [float(c["l"]) for c in prior[-40:]]
    if direction == "long":
        # Target one must be a structural high beyond the trigger. A Donchian
        # upper edge at or below price is not a target, so let the plan fall
        # back to an ATR-based objective rather than emit an impossible RR.
        candidates = [level for level in (upper, max(highs) if highs else None) if level and price and level > price * 1.001]
        return {"target1": min(candidates) if candidates else None, "target2": max(highs) if highs else None,
                "structure_stop": min(lows[-20:]) if len(lows) >= 20 else (min(lows) if lows else None)}
    if direction == "short":
        candidates = [level for level in (lower, min(lows) if lows else None) if level and price and level < price * 0.999]
        return {"target1": max(candidates) if candidates else None, "target2": min(lows) if lows else None,
                "structure_stop": max(highs[-20:]) if len(highs) >= 20 else (max(highs) if highs else None)}
    return {"target1": None, "target2": None, "structure_stop": None}


def build_plan(
    direction: str,
    indicators: Dict[str, Any],
    candles_1h: Sequence[Dict[str, float]],
    *,
    equity: float = 0.0,
    risk_pct: float = 1.0,
) -> Dict[str, Any]:
    price = _positive(indicators.get("last_close_1h")) or _positive(indicators.get("last_close_4h"))
    atr = _positive(indicators.get("atr14_1h")) or _positive(indicators.get("atr14_4h"))
    levels = _nearest_levels(direction, indicators, candles_1h)
    if not price or not atr or direction not in ("long", "short"):
        return {"price": price, "trigger_price": None, "stop_price": None, "target1": None,
                "target2": None, "rr": None, "suggested_notional": None, "worst_loss": None,
                "risk_pct": risk_pct, "reasons": ["缺少已收线价格或 ATR，无法生成计划"]}
    trigger = price
    structure_stop = _positive(levels.get("structure_stop"))
    if direction == "long":
        atr_stop = price - atr * 1.5
        stop = min(structure_stop, atr_stop) if structure_stop else atr_stop
        risk_per_unit = price - stop
        target1 = levels.get("target1") or (price + risk_per_unit * 1.8)
        target2 = levels.get("target2") or (price + risk_per_unit * 3.0)
        target2 = max(target2, target1)
    else:
        atr_stop = price + atr * 1.5
        stop = max(structure_stop, atr_stop) if structure_stop else atr_stop
        risk_per_unit = stop - price
        target1 = levels.get("target1") or (price - risk_per_unit * 1.8)
        target2 = levels.get("target2") or (price - risk_per_unit * 3.0)
        target2 = min(target2, target1)
    rr = abs((target1 - price) / risk_per_unit) if risk_per_unit > 0 else None
    worst_loss = equity * risk_pct / 100.0 if equity > 0 else None
    notional = (worst_loss / (risk_per_unit / price)) if worst_loss and risk_per_unit > 0 and price > 0 else None
    reasons = [
        f"4小时收盘价 {price:.6g} 位于 EMA20/50 的{'上方' if direction == 'long' else '下方'}",
        f"止损取结构位与 1.5×ATR 的{'较低' if direction == 'long' else '较高'}者",
        f"目标一为近端{'压力' if direction == 'long' else '支撑'}，目标二为趋势位",
    ]
    return {
        "price": _round(price), "trigger_price": _round(trigger), "stop_price": _round(stop),
        "target1": _round(target1), "target2": _round(target2), "rr": _round(rr, 4),
        "suggested_notional": _round(notional, 2), "worst_loss": _round(worst_loss, 2),
        "risk_pct": risk_pct, "reasons": reasons,
    }


def correlation_hint(symbol: str) -> Optional[str]:
    base = symbol.upper()
    for suffix in ("USDT", "USDC", "BUSD", "FDUSD", "PERP"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    group = CORRELATION_GROUPS.get(base)
    return CORRELATION_LABELS.get(group) if group else None


def classify(
    *,
    symbol: str,
    asset_class: str,
    indicators: Dict[str, Any],
    candles_1h: Sequence[Dict[str, float]],
    equity: float = 0.0,
    held_side: Optional[str] = None,
    funding_rate: Optional[float] = None,
    api_error: Optional[str] = None,
    risk_pct: float = 1.0,
) -> Dict[str, Any]:
    """Return a rule result. All numeric plan fields originate here."""
    base = {
        "symbol": symbol, "asset_class": asset_class, "direction": "neutral", "category": CATEGORY_EXCLUDED,
        "price": None, "trigger_price": None, "stop_price": None, "target1": None, "target2": None,
        "rr": None, "suggested_notional": None, "worst_loss": None, "risk_pct": risk_pct,
        "confidence": 0.0, "correlation_hint": correlation_hint(symbol),
        "data_quality": "ok", "reasons": [], "invalidations": [], "risk_notes": [],
    }
    if api_error:
        base["reasons"] = [f"行情接口失败：{api_error}"]
        base["data_quality"] = "error"
        return base
    if held_side:
        base["direction"] = held_side.lower()
        base["category"] = CATEGORY_HOLD
        base["price"] = _round(indicators.get("last_close_1h") or indicators.get("last_close_4h"))
        base["confidence"] = 0.5
        base["reasons"] = ["账户已有该标的持仓，只给止损跟随提示，不给加仓结论"]
        base["risk_notes"] = ["按当前结构位或 ATR 地板跟随止损，不新增仓位"]
        return base

    direction = derive_direction(indicators)
    base["direction"] = direction
    quality_reasons: List[str] = []
    if indicators.get("jump_suspect_4h"):
        base["data_quality"] = "suspect"
        quality_reasons.append("4小时历史价格存在异常跳变，长周期均线可能失真")
    if funding_rate is not None and abs(float(funding_rate)) > 0.003:
        base["data_quality"] = "suspect" if base["data_quality"] == "ok" else base["data_quality"]
        quality_reasons.append(f"资金费率绝对值过高（{float(funding_rate) * 100:.3f}%），信号降级")
    if direction == "neutral":
        base["category"] = CATEGORY_EXCLUDED
        base["reasons"] = quality_reasons + ["4小时收盘未形成 EMA20/50 同向排列"]
        return base

    plan = build_plan(direction, indicators, candles_1h, equity=equity, risk_pct=risk_pct)
    for key in ("price", "trigger_price", "stop_price", "target1", "target2", "rr", "suggested_notional", "worst_loss"):
        base[key] = plan.get(key)
    base["reasons"] = quality_reasons + list(plan.get("reasons") or [])
    confirmed = _confirmed_1h(direction, indicators)
    rr = _finite(plan.get("rr"))
    volume = _finite(indicators.get("volume_ratio_1h"))
    if base["data_quality"] == "suspect":
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.25
        base["invalidations"] = ["异常跳变或资金费率恢复前不视为可开仓"]
        return base
    if rr is None or rr < 1.5:
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.3
        base["reasons"].append(f"盈亏比 {rr:.2f} 低于 1.5，不得判可开" if rr is not None else "无法计算盈亏比，不得判可开")
        base["invalidations"] = ["目标一与止损距离改善、盈亏比达到 1.5 以上前不执行"]
        return base
    if confirmed:
        base["category"] = CATEGORY_LONG_READY if direction == "long" else CATEGORY_SHORT_READY
        base["confidence"] = min(0.95, 0.55 + min(rr, 4.0) * 0.08 + (0.08 if (volume or 0) >= 1.2 else 0.0))
        strong = (volume or 0.0) >= 1.2 and base["confidence"] >= 0.8
        if strong and risk_pct < 2.0:
            # 强确认只允许把单笔风险提高到 2% 上限；所有名义金额仍由确定性规则重算。
            base["risk_pct"] = 2.0
            strong_plan = build_plan(direction, indicators, candles_1h, equity=equity, risk_pct=2.0)
            for key in ("suggested_notional", "worst_loss"):
                base[key] = strong_plan.get(key)
            base["reasons"].append("1小时量能与结构强确认，单笔风险上限 2%")
    else:
        base["category"] = CATEGORY_WAIT_LONG if direction == "long" else CATEGORY_WAIT_SHORT
        base["confidence"] = 0.45
        base["reasons"].append("1小时收盘尚未确认关键位，等待触发")
        base["invalidations"] = ["1小时收盘重新跌回/升破 EMA20 与 EMA50 的确认区间"]
    if volume is not None:
        base["reasons"].append(f"1小时量比 {volume:.2f}")
    return base


def summarize_category_counts(signals: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    counts = {category: 0 for category in sorted(ALL_CATEGORIES)}
    for signal in signals:
        category = signal.get("category")
        if category in counts:
            counts[category] += 1
    return counts
