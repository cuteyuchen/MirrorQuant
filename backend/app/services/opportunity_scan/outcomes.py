"""Evaluate signal outcomes from 15-minute candles and derive candidate lessons."""
from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Sequence

HORIZONS = (24, 72)


def _finite(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def evaluate_signal(
    signal: Dict[str, Any],
    candles_15m: Sequence[Dict[str, float]],
    *,
    horizon_hours: int,
) -> Dict[str, Any]:
    """First-touch evaluation in chronological order; ties resolve to stop first."""
    direction = str(signal.get("direction") or "").lower()
    entry = _finite(signal.get("trigger_price") or signal.get("price"))
    stop = _finite(signal.get("stop_price"))
    target = _finite(signal.get("target1"))
    if direction not in ("long", "short") or not entry or not stop or not target:
        return {"horizon_hours": horizon_hours, "outcome": "neither", "mfe_pct": None, "mae_pct": None}
    start_ms = _finite(signal.get("created_at_ms"))
    horizon_ms = horizon_hours * 3600 * 1000
    rows = []
    for candle in candles_15m:
        opened = _finite(candle.get("ot"))
        if opened is None or (start_ms is not None and opened < start_ms):
            continue
        if start_ms is not None and opened >= start_ms + horizon_ms:
            break
        rows.append(candle)
    if not rows:
        return {"horizon_hours": horizon_hours, "outcome": "neither", "mfe_pct": None, "mae_pct": None}
    best = worst = 0.0
    outcome = "neither"
    for candle in rows:
        high, low = _finite(candle.get("h")), _finite(candle.get("l"))
        if high is None or low is None:
            continue
        if direction == "long":
            best = max(best, (high / entry - 1.0) * 100.0)
            worst = min(worst, (low / entry - 1.0) * 100.0)
            hit_stop, hit_target = low <= stop, high >= target
        else:
            best = max(best, (1.0 - low / entry) * 100.0)
            worst = min(worst, (1.0 - high / entry) * 100.0)
            hit_stop, hit_target = high >= stop, low <= target
        if hit_stop:
            outcome = "stop_first"
            break
        if hit_target:
            outcome = "target1_first"
            break
    return {"horizon_hours": horizon_hours, "outcome": outcome,
            "mfe_pct": round(best, 4), "mae_pct": round(worst, 4)}


def derive_experience_rules(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Create only candidate rules; hard risk parameters are never touched."""
    rows = list(rows)
    rules: List[Dict[str, Any]] = []
    def add(text: str, evidence: Dict[str, Any]) -> None:
        rules.append({"text": text, "status": "candidate", "evidence": evidence})
    for category in sorted({str(row.get("category")) for row in rows if row.get("category")}):
        group = [row for row in rows if row.get("category") == category and row.get("outcome") in ("target1_first", "stop_first")]
        if len(group) < 4:
            continue
        wins = sum(1 for row in group if row.get("outcome") == "target1_first")
        rate = wins / len(group)
        if rate < 0.4:
            add(f"{category} 信号近 {len(group)} 次评估胜率 {rate:.0%}，下次出现时降低仓位或等待更强确认",
                {"category": category, "samples": len(group), "winRate": round(rate, 4)})
        elif rate > 0.65:
            add(f"{category} 信号近 {len(group)} 次评估胜率 {rate:.0%}，可优先关注同类结构",
                {"category": category, "samples": len(group), "winRate": round(rate, 4)})
    high_funding = [row for row in rows if row.get("funding_rate") is not None
                    and abs(float(row["funding_rate"])) > 0.003 and row.get("direction") == "long"
                    and row.get("outcome") in ("target1_first", "stop_first")]
    if len(high_funding) >= 4:
        wins = sum(1 for row in high_funding if row.get("outcome") == "target1_first")
        rate = wins / len(high_funding)
        if rate < 0.45:
            add(f"资金费率过高时多单近 {len(high_funding)} 次评估胜率 {rate:.0%}，建议避开该类追多",
                {"condition": "high_funding_long", "samples": len(high_funding), "winRate": round(rate, 4)})
    return rules
