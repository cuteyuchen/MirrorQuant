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
OPPORTUNITY_CATEGORIES = frozenset({
    CATEGORY_LONG_READY, CATEGORY_SHORT_READY, CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT,
})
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
    "SOXL": "semiconductor", "SOXS": "semiconductor", "SNDK": "semiconductor",
    "SKHYNIX": "semiconductor", "SKHY": "semiconductor", "SNXX": "semiconductor", "KORU": "semiconductor",
    "AAPL": "us_tech", "MSFT": "us_tech", "GOOGL": "us_tech", "META": "us_tech", "AMZN": "us_tech",
    "TSLA": "us_tech", "NFLX": "us_tech", "COIN": "crypto_equity", "MSTR": "crypto_equity",
    "MARA": "crypto_equity", "RIOT": "crypto_equity", "HOOD": "crypto_equity",
    "QQQ": "nasdaq", "SPCX": "nasdaq", "SPY": "nasdaq",
    "XAU": "commodity", "XAG": "commodity", "GOLD": "commodity", "SILVER": "commodity",
}
CORRELATION_LABELS = {
    "crypto_major": "同属主流币，价格高度相关",
    "semiconductor": "同属半导体板块",
    "us_tech": "同属美股科技板块",
    "crypto_equity": "同属加密资产相关股票",
    "nasdaq": "同属纳指相关标的",
    "commodity": "同属贵金属商品",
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


def bollinger_position(closes: Sequence[float], period: int = 20, width: float = 2.0) -> Optional[float]:
    """Where the close sits inside its Bollinger band: 0 at lower, 1 at upper."""
    if len(closes) < period:
        return None
    window = [float(value) for value in closes[-period:]]
    mean = sum(window) / period
    variance = sum((value - mean) ** 2 for value in window) / period
    deviation = math.sqrt(variance)
    if deviation <= 0:
        return 0.5
    lower, upper = mean - width * deviation, mean + width * deviation
    if upper <= lower:
        return 0.5
    return (float(closes[-1]) - lower) / (upper - lower)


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


def compute_indicators(candles_4h: Sequence[Dict[str, float]], candles_1h: Sequence[Dict[str, float]],
                       candles_15m: Optional[Sequence[Dict[str, float]]] = None) -> Dict[str, Any]:
    c4 = [float(c["c"]) for c in candles_4h]
    c1 = [float(c["c"]) for c in candles_1h]
    c15 = [float(c["c"]) for c in candles_15m] if candles_15m else []
    indicators = {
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
        "donchian20_4h": donchian(candles_4h, 20),
        "bollinger_position_4h": bollinger_position(c4, 20, 2.0),
        "volume_ratio_1h": volume_ratio(candles_1h, 20),
        "jump_suspect_4h": _jump_suspect(candles_4h),
        "last_close_4h": c4[-1] if c4 else None,
        "last_close_1h": c1[-1] if c1 else None,
    }
    if c15:
        indicators.update({
            "ema20_15m": calc_ema(c15, 20),
            "ema50_15m": calc_ema(c15, 50),
            "last_close_15m": c15[-1],
            "last_low_15m": float(candles_15m[-1]["l"]) if candles_15m else None,
            "last_high_15m": float(candles_15m[-1]["h"]) if candles_15m else None,
            "candles_15m": list(candles_15m)[-12:],
        })
    return indicators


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


def _confirmed_15m(direction: str, indicators: Dict[str, Any], trigger: Optional[float] = None) -> bool:
    """Pullback/rebound confirmation on closed 15m candles.

    Long: price held above support/EMA20 and closed back above the trigger.
    Short: price failed at resistance/EMA20 and closed back below the trigger.
    The latest closed 15m bar must reclaim the trigger, not merely approach
    it. Missing 15m data is never treated as confirmation.
    """
    price = _positive(indicators.get("last_close_15m"))
    ema20 = _positive(indicators.get("ema20_15m"))
    ema50 = _positive(indicators.get("ema50_15m"))
    trigger = _positive(trigger) or _positive(indicators.get("last_close_1h"))
    low = _positive(indicators.get("last_low_15m"))
    high = _positive(indicators.get("last_high_15m"))
    if not price or not ema20 or not trigger:
        return False
    candles = indicators.get("candles_15m") or []
    if direction == "long":
        held = (low is None or low >= ema20 * 0.999) and price >= ema20
        # Require the latest closed bar to reclaim the trigger from below.
        latest = candles[-1] if candles else {}
        recovering = not candles or float(latest.get("c", price)) > float(latest.get("o", price))
        return held and price >= trigger and recovering
    if direction == "short":
        held = (high is None or high <= ema20 * 1.001) and price <= ema20
        latest = candles[-1] if candles else {}
        fading = not candles or float(latest.get("c", price)) < float(latest.get("o", price))
        return held and price <= trigger and fading
    return False


def overheat_reason(direction: str, indicators: Dict[str, Any], *, pullback_confirmed: bool) -> Optional[str]:
    """Return a downgrade reason when 4h momentum is stretched.

    Missing RSI/Bollinger/Donchian values are data-insufficient, not a pass:
    callers must also require all indicators before declaring ready.
    """
    rsi = _finite(indicators.get("rsi14_4h"))
    boll = _finite(indicators.get("bollinger_position_4h"))
    don = indicators.get("donchian20_4h") or {}
    price = _positive(indicators.get("last_close_4h"))
    upper = _positive(don.get("upper"))
    lower = _positive(don.get("lower"))
    if direction == "long":
        near_high = bool(price and upper and price >= upper * 0.997)
        if (rsi is not None and rsi >= 70) or (boll is not None and boll >= 0.95) or (near_high and not pullback_confirmed):
            return "4小时动量过热（RSI/布林/20周期高点），降为回踩观察"
    elif direction == "short":
        near_low = bool(price and lower and price <= lower * 1.003)
        if (rsi is not None and rsi <= 30) or (boll is not None and boll <= 0.05) or (near_low and not pullback_confirmed):
            return "4小时动量过热（RSI/布林/20周期低点），降为反抽观察"
    return None


def _momentum_ready(direction: str, indicators: Dict[str, Any]) -> bool:
    """All overheat inputs must exist; absence means insufficient data."""
    rsi = _finite(indicators.get("rsi14_4h"))
    boll = _finite(indicators.get("bollinger_position_4h"))
    don = indicators.get("donchian20_4h") or {}
    price = _positive(indicators.get("last_close_4h"))
    if rsi is None or boll is None or not price:
        return False
    if direction == "long":
        return bool(_positive(don.get("upper")))
    if direction == "short":
        return bool(_positive(don.get("lower")))
    return False


def _confirmed_swings(candles: Sequence[Dict[str, float]], field: str) -> List[float]:
    """Return fractal swing highs ('h') or lows ('l') confirmed by closed bars on both sides."""
    swings: List[float] = []
    if len(candles) < 3:
        return swings
    for idx in range(1, len(candles) - 1):
        prev_val = _positive(candles[idx - 1].get(field))
        cur_val = _positive(candles[idx].get(field))
        next_val = _positive(candles[idx + 1].get(field))
        if prev_val is None or cur_val is None or next_val is None:
            continue
        if field == "h" and cur_val > prev_val and cur_val > next_val:
            swings.append(cur_val)
        elif field == "l" and cur_val < prev_val and cur_val < next_val:
            swings.append(cur_val)
    return swings


def _nearest_levels(direction: str, indicators: Dict[str, Any], candles: Sequence[Dict[str, float]]) -> Dict[str, Any]:
    price = _positive(indicators.get("last_close_1h")) or _positive(indicators.get("last_close_4h"))
    don = indicators.get("donchian20_1h") or {}
    upper = _positive(don.get("upper"))
    lower = _positive(don.get("lower"))
    prior = candles[-41:-1] if len(candles) > 1 else candles
    highs = [float(c["h"]) for c in prior[-40:]]
    lows = [float(c["l"]) for c in prior[-40:]]
    if direction == "long":
        # Target one must be the nearest confirmed 1h swing high beyond the trigger.
        # Channel upper and 40-bar / wick extremes may only act as target2; absent
        # confirmed swing structure leaves target1=None and RR=None.
        swings = [level for level in _confirmed_swings(candles, "h") if price and level > price * 1.001]
        target1 = min(swings) if swings else None
        last_high = _positive(candles[-1].get("h")) if candles else None
        second = [
            level for level in (max(highs) if highs else None, upper, last_high)
            if level and target1 and level > target1 * 1.0001
        ]
        return {"target1": target1, "target1_source": "1小时已确认摆动高点" if target1 is not None else None,
                "target2": max(second) if second else None,
                "structure_stop": min(lows[-20:]) if len(lows) >= 20 else (min(lows) if lows else None)}
    if direction == "short":
        swings = [level for level in _confirmed_swings(candles, "l") if price and level < price * 0.999]
        target1 = max(swings) if swings else None
        last_low = _positive(candles[-1].get("l")) if candles else None
        second = [
            level for level in (min(lows) if lows else None, lower, last_low)
            if level and target1 and level < target1 * 0.9999
        ]
        return {"target1": target1, "target1_source": "1小时已确认摆动低点" if target1 is not None else None,
                "target2": min(second) if second else None,
                "structure_stop": max(highs[-20:]) if len(highs) >= 20 else (max(highs) if highs else None)}
    return {"target1": None, "target1_source": None, "target2": None, "structure_stop": None}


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
        target1 = _positive(levels.get("target1"))
        target2 = _positive(levels.get("target2"))
        if target1 is None:
            target2 = None
        elif target2 is not None and target2 <= target1 * 1.0001:
            target2 = None
    else:
        atr_stop = price + atr * 1.5
        stop = max(structure_stop, atr_stop) if structure_stop else atr_stop
        risk_per_unit = stop - price
        target1 = _positive(levels.get("target1"))
        target2 = _positive(levels.get("target2"))
        if target1 is None:
            target2 = None
        elif target2 is not None and target2 >= target1 * 0.9999:
            target2 = None
    rr = abs((target1 - price) / risk_per_unit) if target1 and risk_per_unit > 0 else None
    worst_loss = equity * risk_pct / 100.0 if equity > 0 else None
    notional = (worst_loss / (risk_per_unit / price)) if worst_loss and target1 and risk_per_unit > 0 and price > 0 else None
    reasons = [
        f"4小时收盘价 {price:.6g} 位于 EMA20/50 的{'上方' if direction == 'long' else '下方'}",
        f"止损取结构位与 1.5×ATR 的{'较低' if direction == 'long' else '较高'}者",
    ]
    if target1:
        source = levels.get("target1_source") or "真实结构位"
        reasons.append(f"目标一来自{source} {target1:.6g}，未使用风险倍数倒推")
    else:
        reasons.append(f"触发{'上方' if direction == 'long' else '下方'}没有可用的真实结构目标，盈亏比置空，不得判可开")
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


def _bias_4h(indicators: Dict[str, Any]) -> str:
    direction = derive_direction(indicators)
    return "up" if direction == "long" else "down" if direction == "short" else "neutral"


def _bias_1h(indicators: Dict[str, Any]) -> str:
    price = _positive(indicators.get("last_close_1h"))
    ema20 = _positive(indicators.get("ema20_1h"))
    ema50 = _positive(indicators.get("ema50_1h"))
    if not price or not ema20 or not ema50:
        return "neutral"
    if price > ema20 and price > ema50:
        return "up"
    if price < ema20 and price < ema50:
        return "down"
    return "neutral"


def funding_assessment(rate: Optional[float]) -> str:
    """Deterministic funding rate assessment label."""
    value = _finite(rate)
    if value is None:
        return "缺失"
    if abs(value) > 0.003:
        return "极端"
    if abs(value) >= 0.0005:
        return "偏热"
    return "正常"


def _build_technical_analysis(indicators: Dict[str, Any]) -> Dict[str, Any]:
    bias_4h = _bias_4h(indicators)
    bias_1h = _bias_1h(indicators)
    rsi_1h = _round(_finite(indicators.get("rsi14_1h")), 2)
    rsi_4h = _round(_finite(indicators.get("rsi14_4h")), 2)
    macd_hist_1h = _round(_finite(indicators.get("macd_hist_1h")), 6)
    macd_hist_4h = _round(_finite(indicators.get("macd_hist_4h")), 6)
    volume_ratio_1h = _round(_finite(indicators.get("volume_ratio_1h")), 2)

    if bias_4h == "neutral" and bias_1h == "neutral" and rsi_1h is None and rsi_4h is None:
        summary = "行情或技术指标数据不足，暂无法形成完整技术结论。"
    else:
        bias_4h_label = {"up": "4小时多头排列", "down": "4小时空头排列", "neutral": "4小时趋势震荡"}[bias_4h]
        bias_1h_label = {"up": "1小时站上均线", "down": "1小时承压均线下方", "neutral": "1小时方向中性"}[bias_1h]
        details = []
        if rsi_4h is not None:
            details.append(f"4小时RSI {rsi_4h:.1f}")
        if rsi_1h is not None:
            details.append(f"1小时RSI {rsi_1h:.1f}")
        if volume_ratio_1h is not None:
            details.append(f"1小时量比 {volume_ratio_1h:.2f}")
        if macd_hist_1h is not None:
            details.append("1小时MACD柱翻正" if macd_hist_1h > 0 else "1小时MACD柱为负" if macd_hist_1h < 0 else "1小时MACD走平")
        tail = f"，{'、'.join(details)}" if details else ""
        summary = f"{bias_4h_label}，{bias_1h_label}{tail}。"

    return {
        "bias_4h": bias_4h,
        "bias_1h": bias_1h,
        "rsi_1h": rsi_1h,
        "rsi_4h": rsi_4h,
        "macd_hist_1h": macd_hist_1h,
        "macd_hist_4h": macd_hist_4h,
        "volume_ratio_1h": volume_ratio_1h,
        "summary": summary,
    }


def _build_funding_analysis(funding_rate: Optional[float], open_interest: Optional[float] = None) -> Dict[str, Any]:
    rate = _round(_finite(funding_rate), 8)
    oi = _round(_finite(open_interest), 4)
    return {
        "rate": rate,
        "open_interest": oi,
        "assessment": funding_assessment(rate),
    }


def _build_sentiment_analysis(indicators: Dict[str, Any], funding_rate: Optional[float]) -> Dict[str, Any]:
    """Composite sentiment synthesized solely from RSI, Bollinger position, volume ratio, and funding rate."""
    rsi_4h = _finite(indicators.get("rsi14_4h"))
    rsi_1h = _finite(indicators.get("rsi14_1h"))
    boll = _finite(indicators.get("bollinger_position_4h"))
    vol = _finite(indicators.get("volume_ratio_1h"))
    rate = _finite(funding_rate)

    rsi_values = [value for value in (rsi_4h, rsi_1h) if value is not None]
    rsi_avg = sum(rsi_values) / len(rsi_values) if rsi_values else None

    if rsi_avg is None and boll is None and vol is None and rate is None:
        return {
            "score": 0,
            "label": "中性",
            "summary": "由强弱指标/布林位置/量比/资金费率指标合成（非新闻情绪）：输入均缺失，情绪暂取中性（0分）。",
        }

    raw_score = 0.0
    if rsi_avg is not None:
        raw_score += max(-40.0, min(40.0, ((rsi_avg - 50.0) / 30.0) * 40.0))
    if boll is not None:
        raw_score += max(-35.0, min(35.0, (boll - 0.5) * 60.0))
    if vol is not None and vol > 1.0:
        sign = 1.0 if raw_score > 3.0 else (-1.0 if raw_score < -3.0 else 0.0)
        raw_score += sign * min(15.0, (vol - 1.0) * 15.0)
    if rate is not None:
        raw_score += max(-15.0, min(15.0, rate * 10000.0))

    score = int(round(max(-100.0, min(100.0, raw_score))))
    overheated = score >= 55 or (rsi_4h is not None and rsi_4h >= 70) or (boll is not None and boll >= 0.95) or (rate is not None and rate > 0.003)
    oversold = score <= -55 or (rsi_4h is not None and rsi_4h <= 30) or (boll is not None and boll <= 0.05) or (rate is not None and rate < -0.003)
    if overheated:
        label = "过热"
    elif oversold:
        label = "极度偏空"
    elif score >= 20:
        label = "偏多"
    elif score <= -20:
        label = "偏空"
    else:
        label = "中性"

    available = []
    if rsi_avg is not None:
        available.append(f"强弱指标均值 {rsi_avg:.1f}")
    if boll is not None:
        available.append(f"布林位置 {boll:.2f}")
    if vol is not None:
        available.append(f"量比 {vol:.2f}")
    if rate is not None:
        available.append(f"资金费率 {rate * 100:.3f}%")
    summary = f"由强弱指标/布林位置/量比/资金费率合成（非新闻情绪；可用项：{'、'.join(available)}），判定为{label}（{score}分）。"
    return {"score": score, "label": label, "summary": summary}


def build_analysis(
    indicators: Dict[str, Any],
    funding_rate: Optional[float] = None,
    open_interest: Optional[float] = None,
) -> Dict[str, Any]:
    return {
        "technical": _build_technical_analysis(indicators),
        "funding": _build_funding_analysis(funding_rate, open_interest),
        "sentiment": _build_sentiment_analysis(indicators, funding_rate),
    }


def compute_execution_score(
    *,
    category: str,
    direction: str,
    data_quality: str,
    confidence: float,
    rr: Optional[float],
    volume: Optional[float],
    confirmed_1h: bool,
    pullback_confirmed: bool,
    indicators: Dict[str, Any],
    target2: Optional[float],
) -> int:
    if data_quality == "error":
        return 0
    if category in READY_CATEGORIES:
        score = 70.0
        score += max(0.0, min(1.0, (confidence - 0.60) / 0.35)) * 12.0
        if rr is not None:
            score += max(0.0, min(1.0, (rr - 1.5) / 2.5)) * 9.0
        if volume is not None:
            score += 5.0 if volume >= 1.5 else (3.0 if volume >= 1.2 else (1.0 if volume >= 0.9 else 0.0))
        macd_1h = _finite(indicators.get("macd_hist_1h"))
        macd_4h = _finite(indicators.get("macd_hist_4h"))
        macd_aligned = (
            (direction == "long" and ((macd_1h or 0.0) > 0 or (macd_4h or 0.0) > 0))
            or (direction == "short" and ((macd_1h or 0.0) < 0 or (macd_4h or 0.0) < 0))
        )
        if macd_aligned:
            score += 2.0
        if target2 is not None:
            score += 2.0
        return int(max(70, min(100, round(score))))
    if category in (CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT):
        score = 54.0 if confirmed_1h else 43.0
        if rr is not None and rr >= 1.5:
            score += max(0.0, min(1.0, (rr - 1.5) / 2.5)) * 8.0
        if volume is not None:
            score += 4.0 if volume >= 1.2 else (2.0 if volume >= 0.9 else 0.0)
        if pullback_confirmed:
            score += 3.0
        return int(max(40, min(69, round(score))))
    if category in (CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH):
        score = 22.0
        if data_quality != "suspect":
            score += 4.0
        if confirmed_1h:
            score += 4.0
        if rr is not None and rr >= 1.5:
            score += 4.0
        elif rr is not None and rr >= 1.0:
            score += 2.0
        if pullback_confirmed:
            score += 3.0
        if volume is not None and volume >= 1.0:
            score += 2.0
        return int(max(20, min(39, round(score))))
    if category == CATEGORY_HOLD:
        return 15 if data_quality == "ok" else 10
    return 5 if data_quality == "suspect" else 10


def _finalize_classification(
    base: Dict[str, Any],
    *,
    indicators: Dict[str, Any],
    funding_rate: Optional[float],
    open_interest: Optional[float],
    data_issues: Sequence[str],
    confirmed_1h: bool = False,
    pullback_confirmed: bool = False,
) -> Dict[str, Any]:
    quality = base.get("data_quality") or "ok"
    issues = list(dict.fromkeys(str(item) for item in data_issues if item))
    if quality == "error":
        reliability = 0
    elif quality == "suspect":
        reliability = 55 if len(issues) <= 1 else 35
    else:
        reliability = 100
    base["data_reliability"] = reliability
    base["data_issues"] = issues
    base["is_opportunity"] = base.get("category") in OPPORTUNITY_CATEGORIES
    base["execution_score"] = compute_execution_score(
        category=str(base.get("category") or CATEGORY_EXCLUDED),
        direction=str(base.get("direction") or "neutral"),
        data_quality=quality,
        confidence=float(base.get("confidence") or 0.0),
        rr=_finite(base.get("rr")),
        volume=_finite(indicators.get("volume_ratio_1h")),
        confirmed_1h=confirmed_1h,
        pullback_confirmed=pullback_confirmed,
        indicators=indicators,
        target2=_positive(base.get("target2")),
    )
    base["analysis"] = build_analysis(indicators, funding_rate, open_interest)
    return base


def classify(
    *,
    symbol: str,
    asset_class: str,
    indicators: Dict[str, Any],
    candles_1h: Sequence[Dict[str, float]],
    equity: float = 0.0,
    held_side: Optional[str] = None,
    funding_rate: Optional[float] = None,
    open_interest: Optional[float] = None,
    api_error: Optional[str] = None,
    data_error: Optional[str] = None,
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
        detail = f"行情接口失败：{data_error or api_error}"
        base["reasons"] = [detail]
        base["data_quality"] = "error"
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=[detail],
        )
    market_price = _positive(indicators.get("last_close_1h")) or _positive(indicators.get("last_close_4h"))
    if market_price is None:
        missing_msg = "行情数据缺失：未取得已收线现价（无数据）"
        base["data_quality"] = "error"
        base["reasons"] = [missing_msg]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=[missing_msg],
        )

    quality_reasons: List[str] = []
    if indicators.get("jump_suspect_4h"):
        base["data_quality"] = "suspect"
        quality_reasons.append("4小时历史价格存在异常跳变，长周期均线可能失真")
    if funding_rate is not None and abs(float(funding_rate)) > 0.003:
        base["data_quality"] = "suspect" if base["data_quality"] == "ok" else base["data_quality"]
        quality_reasons.append(f"资金费率绝对值过高（{float(funding_rate) * 100:.3f}%），信号降级")

    if held_side:
        base["direction"] = held_side.lower()
        base["category"] = CATEGORY_HOLD
        base["price"] = _round(market_price)
        base["confidence"] = 0.5
        base["reasons"] = ["账户已有该标的持仓，只给止损跟随提示，不给加仓结论"]
        base["risk_notes"] = ["按当前结构位或 ATR 地板跟随止损，不新增仓位"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
        )

    direction = derive_direction(indicators)
    base["direction"] = direction
    if direction == "neutral":
        base["category"] = CATEGORY_EXCLUDED
        base["price"] = _round(indicators.get("last_close_1h") or indicators.get("last_close_4h"))
        base["reasons"] = quality_reasons + ["4小时收盘未形成 EMA20/50 同向排列"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
        )

    plan = build_plan(direction, indicators, candles_1h, equity=equity, risk_pct=risk_pct)
    for key in ("price", "trigger_price", "stop_price", "target1", "target2", "rr", "suggested_notional", "worst_loss"):
        base[key] = plan.get(key)
    base["reasons"] = quality_reasons + list(plan.get("reasons") or [])
    confirmed = _confirmed_1h(direction, indicators)
    pullback_confirmed = _confirmed_15m(direction, indicators, plan.get("trigger_price"))
    rr = _finite(plan.get("rr"))
    volume = _finite(indicators.get("volume_ratio_1h"))
    if base["data_quality"] == "suspect":
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.25
        base["invalidations"] = ["异常跳变或资金费率恢复前不视为可开仓"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
            confirmed_1h=confirmed, pullback_confirmed=pullback_confirmed,
        )
    if rr is None or rr < 1.5:
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.3
        base["reasons"].append(f"盈亏比 {rr:.2f} 低于 1.5，不得判可开" if rr is not None else "无法计算盈亏比，不得判可开")
        base["invalidations"] = ["目标一与止损距离改善、盈亏比达到 1.5 以上前不执行"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
            confirmed_1h=confirmed, pullback_confirmed=pullback_confirmed,
        )
    if not _momentum_ready(direction, indicators):
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.3
        base["reasons"].append("RSI/布林/20周期高低点数据不足，按数据不足处理为观察")
        base["invalidations"] = ["补齐 4 小时动量指标前不判可开"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
            confirmed_1h=confirmed, pullback_confirmed=pullback_confirmed,
        )
    heat = overheat_reason(direction, indicators, pullback_confirmed=pullback_confirmed)
    if heat:
        base["category"] = CATEGORY_PULLBACK_WATCH if direction == "long" else CATEGORY_REBOUND_WATCH
        base["confidence"] = 0.3
        base["reasons"].append(heat)
        base["invalidations"] = ["动量回落或出现有效回踩/反抽确认前不追价"]
        return _finalize_classification(
            base, indicators=indicators, funding_rate=funding_rate,
            open_interest=open_interest, data_issues=quality_reasons,
            confirmed_1h=confirmed, pullback_confirmed=pullback_confirmed,
        )
    if confirmed and pullback_confirmed:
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
        if not confirmed:
            base["reasons"].append("1小时收盘尚未确认关键位，等待触发")
            base["invalidations"] = ["1小时收盘重新跌回/升破 EMA20 与 EMA50 的确认区间"]
        else:
            base["reasons"].append("缺少15分钟回踩/反抽确认，等待确认后再判可开")
            base["invalidations"] = ["15分钟收盘收回触发区并守住结构位前不执行"]
    if volume is not None:
        base["reasons"].append(f"1小时量比 {volume:.2f}")
    return _finalize_classification(
        base, indicators=indicators, funding_rate=funding_rate,
        open_interest=open_interest, data_issues=quality_reasons,
        confirmed_1h=confirmed, pullback_confirmed=pullback_confirmed,
    )


def summarize_category_counts(signals: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    counts = {category: 0 for category in sorted(ALL_CATEGORIES)}
    for signal in signals:
        category = signal.get("category")
        if category in counts:
            counts[category] += 1
    return counts


def correlation_group(symbol: str) -> Optional[str]:
    base = symbol.upper()
    for suffix in ("USDT", "USDC", "BUSD", "FDUSD", "PERP"):
        if base.endswith(suffix):
            base = base[:-len(suffix)]
            break
    return CORRELATION_GROUPS.get(base)


def group_ready_signals(ready: Iterable[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Group same-direction correlated ready signals; strongest leads each group."""
    groups: Dict[tuple[str, str], List[Dict[str, Any]]] = {}
    for item in ready:
        group = correlation_group(str(item.get("symbol") or "")) or f"symbol:{item.get('symbol')}"
        groups.setdefault((group, str(item.get("direction") or "neutral")), []).append(item)
    result = []
    for items in groups.values():
        items.sort(key=lambda row: float(row.get("confidence") or 0.0), reverse=True)
        result.append(items)
    result.sort(key=lambda items: float(items[0].get("confidence") or 0.0), reverse=True)
    return result
