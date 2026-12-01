"""Opportunity scan orchestration: rules, AI enrichment, persistence, outcomes, scheduling."""
from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import DEFAULT_SYSTEM_CONFIG, get_session_factory
from app.core.security import CredentialVault
from app.models.domain import (
    AISettings, AccountOpenOrderSnapshot, CopyBinding, ExperienceRule, OpportunityScan, OpportunitySignal, ProxyNode,
    SignalOutcome, SystemConfig, TradingAccount, UserPreference, utcnow,
)
from app.services.engine.equity import account_equity_display
from app.services.notifier.service import NotificationService
from app.services.opportunity_scan import ai
from app.services.opportunity_scan.market import (
    BinanceMarketClient, COIN_POOL_SIZE, EQUITY_POOL_SIZE, collect_market_context, select_symbol_pool,
)
from app.services.opportunity_scan.outcomes import HORIZONS, derive_experience_rules, evaluate_signal
from app.services.opportunity_scan.rules import (
    CATEGORY_EXCLUDED, CATEGORY_HOLD, CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH,
    CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT, OPPORTUNITY_CATEGORIES, READY_CATEGORIES,
    classify, compute_indicators, funding_assessment, group_ready_signals, summarize_category_counts,
)
from app.services.proxy.manager import ProxyManager

logger = logging.getLogger("mirrorquant.opportunity_scan")
_scan_lock = asyncio.Lock()
NOTIFY_DEDUP_HOURS = 24
NOTIFY_TRIGGER_CHANGE_PCT = 1.0


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _json(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return default
    return value


def _round(value: Any, digits: int = 8) -> Optional[float]:
    result = _number(value)
    return round(result, digits) if result is not None else None


def _signal_created_ms(signal: OpportunitySignal) -> int:
    created = signal.created_at
    if created is None:
        return 0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return int(created.timestamp() * 1000)


def _symbol_key(value: Any) -> str:
    text = str(value or "").upper().replace("-", "").replace("_", "")
    return text


def _position_side(position: Dict[str, Any]) -> Optional[str]:
    side = str(position.get("posSide") or position.get("positionSide") or "").lower()
    if side in ("long", "short"):
        return side
    qty = _number(position.get("pos") or position.get("qty"))
    if qty is not None and qty != 0:
        return "long" if qty > 0 else "short"
    return None


async def get_ai_settings(db: AsyncSession) -> AISettings:
    row = await db.scalar(select(AISettings).order_by(AISettings.id).limit(1))
    if row is None:
        row = AISettings(enabled=False, base_url="", model="", max_symbols=8, timeout_sec=20.0)
        db.add(row)
        await db.flush()
    return row


async def serialize_ai_settings(db: AsyncSession) -> Dict[str, Any]:
    row = await get_ai_settings(db)
    configured = bool(row.api_key_encrypted)
    masked = ""
    if configured:
        try:
            masked = CredentialVault().mask_secret(CredentialVault().decrypt_string(row.api_key_encrypted))
        except Exception:
            masked = "••••"
    return {
        "enabled": row.enabled, "baseUrl": row.base_url, "model": row.model,
        "apiKeyMasked": masked, "apiKeyConfigured": configured,
        "maxSymbols": row.max_symbols, "timeoutSec": row.timeout_sec,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


async def save_ai_settings(db: AsyncSession, payload: Dict[str, Any]) -> AISettings:
    row = await get_ai_settings(db)
    vault = CredentialVault()
    # Pydantic model_dump() includes every declared field; only keys that were
    # explicitly sent may change stored state. Never let an omitted API key
    # clear a previously saved secret.
    if payload.get("enabled") is not None:
        row.enabled = bool(payload["enabled"])
    if payload.get("base_url") is not None:
        row.base_url = str(payload["base_url"]).strip()[:500]
    if payload.get("model") is not None:
        row.model = str(payload["model"]).strip()[:160]
    if payload.get("max_symbols") is not None:
        row.max_symbols = max(1, min(int(payload["max_symbols"]), 30))
    if payload.get("timeout_sec") is not None:
        row.timeout_sec = max(3.0, min(float(payload["timeout_sec"]), 120.0))
    key = payload.get("api_key")
    if isinstance(key, str) and key.strip() and key.strip() != "••••":
        row.api_key_encrypted = vault.encrypt_string(key.strip())
    if payload.get("clear_api_key") is True:
        row.api_key_encrypted = None
    row.updated_at = utcnow()
    await db.flush()
    return row


async def _account_context(db: AsyncSession, owner_user_id: Optional[int] = None) -> Dict[str, Any]:
    bound_accounts = select(CopyBinding.account_id).where(
        CopyBinding.is_enabled.is_(True), CopyBinding.deleted_at.is_(None),
    )
    stmt = select(TradingAccount).where(
        TradingAccount.deleted_at.is_(None), TradingAccount.is_enabled.is_(True),
        TradingAccount.id.in_(bound_accounts),
    )
    if owner_user_id is not None:
        stmt = stmt.where(TradingAccount.owner_user_id == owner_user_id)
    accounts = list((await db.scalars(stmt.order_by(TradingAccount.id))).all())
    positions: Dict[str, Dict[str, Any]] = {}
    open_orders: Dict[str, int] = {}
    equity = 0.0
    seen_accounts: set[tuple[str, str]] = set()
    for account in accounts:
        equity += float(account_equity_display(account).get("usdtEquity") or 0.0)
        snap = await db.scalar(select(AccountOpenOrderSnapshot).where(
            AccountOpenOrderSnapshot.account_id == account.id))
        for order in _json(snap.orders_json, []) if snap and snap.complete else []:
            if not isinstance(order, dict):
                continue
            symbol = _symbol_key(order.get("instId") or order.get("symbol"))
            if symbol:
                open_orders[symbol] = open_orders.get(symbol, 0) + 1
        for position in _json(account.positions_json, []) or []:
            if not isinstance(position, dict):
                continue
            symbol = _symbol_key(position.get("symbol") or position.get("instId"))
            side = _position_side(position)
            # 同一用户可能有多账户；同一标的多空并存时不能只保留第一边，
            # 否则会把反向持仓误判成“持有现有仓”。键里带方向，扫描时任一方向都算已持有。
            key = (symbol, side)
            if symbol and side and key not in seen_accounts:
                seen_accounts.add(key)
                positions.setdefault(symbol, {"sides": [], "accountId": account.id, "symbol": symbol,
                                              "avgPrice": _number(position.get("avgPx")), "qty": _number(position.get("pos"))})
                positions[symbol]["sides"].append(side)
    return {"equity": equity, "positions": positions, "open_orders": open_orders, "accounts": len(accounts)}


async def _notification_config(db: AsyncSession) -> Dict[str, Any]:
    pref = await db.scalar(select(UserPreference).order_by(UserPreference.user_id).limit(1))
    if pref and pref.notifications_json:
        value = _json(pref.notifications_json, {})
        if isinstance(value, dict):
            return {**DEFAULT_SYSTEM_CONFIG["notifications"], **value}
    row = await db.scalar(select(SystemConfig).where(SystemConfig.key == "notifications"))
    value = _json(row.value_json, {}) if row else {}
    return {**DEFAULT_SYSTEM_CONFIG["notifications"], **(value if isinstance(value, dict) else {})}


async def _proxy_url(db: AsyncSession) -> Optional[str]:
    nodes = list((await db.scalars(select(ProxyNode).order_by(ProxyNode.priority))).all())
    try:
        return ProxyManager.select_proxy_url(nodes, exchange="binance")
    except Exception:
        return None


def _signal_row(signal: Dict[str, Any], scan_id: int) -> OpportunitySignal:
    return OpportunitySignal(
        scan_id=scan_id, symbol=signal["symbol"], asset_class=signal.get("asset_class") or "COIN",
        category=signal.get("category") or CATEGORY_EXCLUDED, direction=signal.get("direction") or "neutral",
        price=signal.get("price"), trigger_price=signal.get("trigger_price"), stop_price=signal.get("stop_price"),
        target1=signal.get("target1"), target2=signal.get("target2"), rr=signal.get("rr"),
        suggested_notional=signal.get("suggested_notional"), worst_loss=signal.get("worst_loss"),
        confidence=signal.get("confidence"), correlation_hint=signal.get("correlation_hint"),
        system_json=json.dumps(signal, ensure_ascii=False, default=str),
        ai_status=signal.get("ai_status") or "disabled",
    )


def _last_candle_age_minutes(candles: List[Dict[str, Any]], scan_ms: int, interval_ms: int = 3600_000) -> Optional[float]:
    if not candles:
        return None
    last = candles[-1]
    close_ms = _number(last.get("ct"))
    if close_ms is None:
        open_ms = _number(last.get("ot"))
        if open_ms is None:
            return None
        close_ms = open_ms + interval_ms
    return round(max(0.0, (scan_ms - close_ms) / 60_000.0), 1)


def _apply_data_checks(result: Dict[str, Any], data: Dict[str, Any], scan_ms: int) -> None:
    c15 = data.get("15m") or []
    c1 = data.get("1h") or []
    c4 = data.get("4h") or []
    c1d = data.get("1d") or []
    age_1h = _last_candle_age_minutes(c1, scan_ms)
    funding_ok = data.get("funding") is not None
    oi_ok = data.get("open_interest") is not None
    result["data_checks"] = {
        "counts": {"15m": len(c15), "1h": len(c1), "4h": len(c4), "1d": len(c1d)},
        "last_1h_age_minutes": age_1h,
        "funding_fetched": funding_ok,
        "open_interest_fetched": oi_ok,
    }
    if result.get("data_quality") == "error":
        result["data_reliability"] = 0
        return

    reliability = int(result.get("data_reliability") if result.get("data_reliability") is not None else 100)
    issues = list(result.get("data_issues") or [])
    if len(c1) < 60:
        issues.append(f"1小时已收线数量不足（{len(c1)} 根，建议不少于 60 根）")
        reliability -= 30
    if age_1h is None:
        issues.append("1小时已收线时间缺失")
        reliability -= 25
    elif age_1h > 90:
        issues.append(f"1小时最新收线已过旧（距扫描约 {age_1h:.0f} 分钟）")
        reliability -= 30 if age_1h > 180 else 25
    if len(c4) < 50:
        issues.append(f"4小时已收线数量不足（{len(c4)} 根）")
        reliability -= 20
    if len(c15) < 20:
        issues.append(f"15分钟已收线数量不足（{len(c15)} 根）")
        reliability -= 10
    if not funding_ok:
        issues.append("未取得资金费率")
        reliability -= 5
    if not oi_ok:
        issues.append("未取得持仓量")
        reliability -= 5
    result["data_issues"] = list(dict.fromkeys(issues))
    result["data_reliability"] = max(1, min(100, reliability))


def _default_execution_score(category: str, confidence: Optional[float], quality: str) -> int:
    if quality == "error":
        return 0
    if category in READY_CATEGORIES:
        conf = max(0.0, min(1.0, confidence if confidence is not None else 0.7))
        return int(max(70, min(100, round(70 + (conf - 0.5) * 60))))
    if category in (CATEGORY_WAIT_LONG, CATEGORY_WAIT_SHORT):
        conf = max(0.0, min(1.0, confidence if confidence is not None else 0.45))
        return int(max(40, min(69, round(40 + conf * 40))))
    if category in (CATEGORY_PULLBACK_WATCH, CATEGORY_REBOUND_WATCH):
        conf = max(0.0, min(1.0, confidence if confidence is not None else 0.3))
        return int(max(20, min(39, round(20 + conf * 35))))
    if category == CATEGORY_HOLD:
        return 15 if quality == "ok" else 10
    return 5 if quality == "suspect" else 10


def _default_data_reliability(quality: str) -> int:
    if quality == "error":
        return 0
    if quality == "suspect":
        return 50
    return 100


def _default_data_issues(quality: str, reasons: List[str]) -> List[str]:
    if quality == "error":
        return list(reasons) if reasons else ["历史记录数据失败"]
    if quality == "suspect":
        return [r for r in reasons if any(w in r for w in ("跳变", "资金费率", "失真", "异常"))] or ["历史记录数据存在异常"]
    return []


def _normalize_analysis(raw_analysis: Any, system: Dict[str, Any], direction: str) -> Dict[str, Any]:
    bias_default = "up" if direction == "long" else "down" if direction == "short" else "neutral"
    rate = _number(system.get("funding_rate"))
    oi = _number(system.get("open_interest"))
    default = {
        "technical": {
            "bias_4h": bias_default,
            "bias_1h": "neutral",
            "rsi_1h": None,
            "rsi_4h": None,
            "macd_hist_1h": None,
            "macd_hist_4h": None,
            "volume_ratio_1h": None,
            "summary": "历史记录缺少完整技术分析明细。",
        },
        "funding": {
            "rate": rate,
            "open_interest": oi,
            "assessment": funding_assessment(rate),
        },
        "sentiment": {
            "score": 0,
            "label": "中性",
            "summary": "历史记录缺少指标合成情绪明细。",
        },
    }
    if not isinstance(raw_analysis, dict):
        return default
    return {
        "technical": {**default["technical"], **(raw_analysis["technical"] if isinstance(raw_analysis.get("technical"), dict) else {})},
        "funding": {**default["funding"], **(raw_analysis["funding"] if isinstance(raw_analysis.get("funding"), dict) else {})},
        "sentiment": {**default["sentiment"], **(raw_analysis["sentiment"] if isinstance(raw_analysis.get("sentiment"), dict) else {})},
    }


def serialize_signal(row: OpportunitySignal) -> Dict[str, Any]:
    raw_system = _json(row.system_json, {})
    system = raw_system if isinstance(raw_system, dict) else {}
    ai_value = _json(row.ai_json, None)
    price = row.price if row.price is not None else system.get("price")
    quality = system.get("data_quality") or "ok"
    reasons = list(system.get("reasons") or [])
    if price is None and quality == "error" and not any("数据拉取失败" in reason for reason in reasons):
        reasons.append("数据拉取失败，未能取得现价")
    category = row.category or system.get("category") or CATEGORY_EXCLUDED
    direction = row.direction or system.get("direction") or "neutral"
    confidence = row.confidence if row.confidence is not None else _number(system.get("confidence"))
    raw_exec_score = _number(system.get("execution_score"))
    execution_score = (
        int(max(0, min(100, round(raw_exec_score))))
        if raw_exec_score is not None
        else _default_execution_score(category, confidence, quality)
    )
    raw_reliability = _number(system.get("data_reliability"))
    data_reliability = (
        int(max(0, min(100, round(raw_reliability))))
        if raw_reliability is not None
        else _default_data_reliability(quality)
    )
    raw_issues = system.get("data_issues")
    data_issues = (
        [str(item) for item in raw_issues if item is not None]
        if isinstance(raw_issues, list)
        else _default_data_issues(quality, reasons)
    )
    raw_is_opp = system.get("is_opportunity")
    is_opportunity = raw_is_opp if isinstance(raw_is_opp, bool) else (category in OPPORTUNITY_CATEGORIES)
    analysis = _normalize_analysis(system.get("analysis"), system, direction)
    return {
        "id": row.id, "symbol": row.symbol, "assetClass": row.asset_class, "category": category,
        "direction": direction, "price": price, "triggerPrice": row.trigger_price,
        "stopPrice": row.stop_price, "target1": row.target1, "target2": row.target2, "rr": row.rr,
        "suggestedNotional": row.suggested_notional, "worstLoss": row.worst_loss,
        "confidence": confidence, "correlationHint": row.correlation_hint,
        "system": system, "ai": ai_value, "aiStatus": row.ai_status,
        "reasons": reasons, "invalidations": system.get("invalidations") or [],
        "riskNotes": system.get("risk_notes") or [], "dataQuality": quality,
        "executionScore": execution_score, "dataReliability": data_reliability,
        "dataIssues": data_issues, "analysis": analysis, "isOpportunity": is_opportunity,
    }


def serialize_scan(scan: OpportunityScan, signals: Iterable[OpportunitySignal]) -> Dict[str, Any]:
    items = [serialize_signal(row) for row in signals]
    summary = _json(scan.summary_json, {}) or {}
    if "opportunities" not in summary:
        counts = summary.get("counts") or {}
        summary["opportunities"] = sum(int(counts.get(name) or 0) for name in OPPORTUNITY_CATEGORIES)
    return {
        "id": scan.id, "createdAt": scan.created_at.isoformat() if scan.created_at else None,
        "trigger": scan.trigger, "status": scan.status,
        "summary": summary, "error": scan.error, "signals": items,
    }


async def run_scan(
    db: AsyncSession,
    *,
    trigger: str = "manual",
    owner_user_id: Optional[int] = None,
    market: Optional[BinanceMarketClient] = None,
    now: Optional[datetime] = None,
) -> OpportunityScan:
    """Run one round. Individual symbol failures are persisted, never fatal."""
    async with _scan_lock:
        created = now or utcnow()
        scan = OpportunityScan(created_at=created, trigger=trigger, status="running")
        db.add(scan)
        await db.flush()
        try:
            account = await _account_context(db, owner_user_id)
            proxy_url = await _proxy_url(db)
            client = market or BinanceMarketClient(proxy_url=proxy_url)
            try:
                info = await client.exchange_info()
                tickers = await client.tickers_24h()
            except Exception as exc:
                scan.status = "failed"
                scan.error = f"Market data unavailable: {type(exc).__name__}"
                scan.summary_json = json.dumps({
                    "counts": summarize_category_counts([]), "total": 0, "ready": 0, "opportunities": 0,
                    "equity": account["equity"], "suspect": 0, "errors": 0, "dataIssues": 0,
                    "pool": {"coin": COIN_POOL_SIZE, "equity": EQUITY_POOL_SIZE},
                }, ensure_ascii=False)
                await db.commit()
                return scan
            pool = select_symbol_pool(info, tickers)
            semaphore = asyncio.Semaphore(4)
            scan_dt = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
            scan_ms = int(scan_dt.timestamp() * 1000)

            async def one(entry: Dict[str, Any]) -> Dict[str, Any]:
                symbol = entry["symbol"]
                key = _symbol_key(symbol)
                held = account["positions"].get(key)
                pending_orders = account["open_orders"].get(key, 0)
                async with semaphore:
                    try:
                        data = await collect_market_context(client, symbol, include_15m=True)
                        indicators = compute_indicators(data["4h"], data["1h"], data.get("15m"))
                        result = classify(
                            symbol=symbol, asset_class=entry["asset_class"], indicators=indicators,
                            candles_1h=data["1h"], equity=account["equity"],
                            held_side=held["sides"][0] if held else None, funding_rate=data.get("funding"),
                        )
                        oi_value = _round(data.get("open_interest"), 4)
                        result["funding_rate"] = data.get("funding")
                        result["open_interest"] = oi_value
                        analysis = result.get("analysis")
                        if isinstance(analysis, dict) and isinstance(analysis.get("funding"), dict):
                            analysis["funding"]["open_interest"] = oi_value
                        _apply_data_checks(result, data, scan_ms)
                        result["account_context"] = held
                        result["open_orders"] = pending_orders
                        if pending_orders:
                            result["risk_notes"] = list(result.get("risk_notes") or []) + [
                                f"账户已有 {pending_orders} 笔该标的挂单，执行前先核对是否重复暴露",
                            ]
                    except Exception as exc:
                        detail = str(exc).strip() or type(exc).__name__
                        result = classify(
                            symbol=symbol, asset_class=entry["asset_class"], indicators={}, candles_1h=[],
                            api_error=type(exc).__name__, data_error=detail,
                        )
                        result["funding_rate"] = None
                        result["open_interest"] = None
                        result["data_checks"] = {
                            "counts": {"15m": 0, "1h": 0, "4h": 0, "1d": 0},
                            "last_1h_age_minutes": None,
                            "funding_fetched": False,
                            "open_interest_fetched": False,
                        }
                result["ai_status"] = "disabled"
                return result

            results = await asyncio.gather(*(one(entry) for entry in pool))
            results = [item for item in results if item]
            ai_row = await get_ai_settings(db)
            ai_status = "disabled"
            ai_map: Dict[str, Dict[str, Any]] = {}
            reviewed_symbols: set[str] = set()
            skipped_symbols: set[str] = set()
            if ai_row.enabled:
                all_candidates = [r for r in results if r.get("is_opportunity")]
                all_candidates.sort(
                    key=lambda item: (item.get("execution_score") or 0, item.get("confidence") or 0.0),
                    reverse=True,
                )
                candidates = all_candidates[:ai_row.max_symbols]
                reviewed_symbols = {str(r["symbol"]).upper() for r in candidates}
                skipped_symbols = {str(r["symbol"]).upper() for r in all_candidates[ai_row.max_symbols:]}
                if candidates and not (ai_row.base_url and ai_row.model):
                    ai_status = "unavailable"
                elif candidates:
                    try:
                        api_key = CredentialVault().decrypt_string(ai_row.api_key_encrypted) if ai_row.api_key_encrypted else ""
                        active_rules = list((await db.scalars(select(ExperienceRule).where(
                            ExperienceRule.status == "active").order_by(ExperienceRule.id))).all())
                        ai_map = await ai.request_ai(
                            base_url=ai_row.base_url, model=ai_row.model, api_key=api_key,
                            signals=candidates, experience_rules=[r.text for r in active_rules],
                            timeout_sec=ai_row.timeout_sec,
                        )
                        ai_status = "ok"
                    except Exception as exc:
                        ai_status = "unavailable"
                        logger.warning("Opportunity AI unavailable: %s", type(exc).__name__)
                else:
                    ai_status = "no_candidates"
            for result in results:
                symbol_key = str(result["symbol"]).upper()
                judgement = ai_map.get(symbol_key)
                if judgement:
                    result["ai_status"] = "ok"
                    result["ai"] = judgement
                elif not ai_row.enabled:
                    result["ai_status"] = "disabled"
                elif symbol_key in skipped_symbols:
                    result["ai_status"] = "not_reviewed"
                elif symbol_key in reviewed_symbols:
                    result["ai_status"] = "unavailable" if ai_status == "unavailable" else "rejected"
                else:
                    result["ai_status"] = "unavailable" if ai_status == "unavailable" else "disabled"
            for result in results:
                row = _signal_row(result, scan.id)
                judgement = result.get("ai")
                if judgement:
                    row.ai_json = json.dumps(judgement, ensure_ascii=False)
                db.add(row)
            counts = summarize_category_counts(results)
            ready = [r for r in results if r["category"] in READY_CATEGORIES]
            opportunities = [r for r in results if r.get("is_opportunity")]
            summary = {
                "counts": counts, "total": len(results), "ready": len(ready),
                "opportunities": len(opportunities),
                "equity": round(account["equity"], 2), "aiStatus": ai_status,
                "suspect": sum(1 for r in results if r.get("data_quality") == "suspect"),
                "errors": sum(1 for r in results if r.get("data_quality") == "error"),
                "dataIssues": sum(1 for r in results if (r.get("data_reliability") if r.get("data_reliability") is not None else 100) < 100),
                "pool": {"coin": COIN_POOL_SIZE, "equity": EQUITY_POOL_SIZE},
            }
            scan.summary_json = json.dumps(summary, ensure_ascii=False)
            scan.status = "ok" if not summary["errors"] else "partial"
            await db.commit()
            if ready:
                await _notify_ready(db, ready, scan_id=scan.id)
            return scan
        except Exception as exc:
            await db.rollback()
            # The scan row was rolled back; persist a minimal failed row for visibility.
            failed = OpportunityScan(created_at=created, trigger=trigger, status="failed",
                                     error=f"Scan failed: {type(exc).__name__}")
            db.add(failed)
            await db.commit()
            logger.exception("Opportunity scan failed")
            return failed


def _trigger_changed(current: Any, previous: Any) -> bool:
    current_price = _number(current)
    previous_price = _number(previous)
    if current_price is None or current_price <= 0:
        return False
    if previous_price is None or previous_price <= 0:
        return True
    return abs(current_price / previous_price - 1.0) > NOTIFY_TRIGGER_CHANGE_PCT / 100.0


async def _should_notify(db: AsyncSession, item: Dict[str, Any], scan_id: int, cutoff: datetime) -> bool:
    """Only re-alert a ready symbol/direction after 24h or a >1% trigger move."""
    previous = await db.scalar(
        select(OpportunitySignal)
        .where(
            OpportunitySignal.symbol == item["symbol"],
            OpportunitySignal.direction == item["direction"],
            OpportunitySignal.category.in_(READY_CATEGORIES),
            OpportunitySignal.scan_id != scan_id,
            OpportunitySignal.created_at >= cutoff,
        )
        .order_by(desc(OpportunitySignal.created_at), desc(OpportunitySignal.id))
        .limit(1)
    )
    if previous is None:
        return True
    return _trigger_changed(item.get("trigger_price"), previous.trigger_price)


def _ready_message(groups: List[List[Dict[str, Any]]]) -> str:
    lines = ["📡 MirrorQuant 机会扫描"]
    for group in groups:
        lead = group[0]
        direction = "做多" if lead["direction"] == "long" else "做空"
        lines.append(f"{lead['symbol']} {direction} ｜ 触发 {lead['trigger_price']} ｜ 止损 {lead['stop_price']} "
                     f"｜ 目标1 {lead['target1']} ｜ 盈亏比 {lead['rr']}")
        if len(group) > 1:
            related = "、".join(f"{row['symbol']}（触发 {row['trigger_price']}）" for row in group[1:])
            total_worst = sum(float(row.get("worst_loss") or 0.0) for row in group)
            lines.append(f"同方向相关：{related}；该组合计最坏亏损 {total_worst:.2f}")
            hint = lead.get("correlation_hint")
            if hint:
                lines.append(f"相关性提示：{hint}")
    return "\n".join(lines)


async def _notify_ready(db: AsyncSession, ready: List[Dict[str, Any]], *, scan_id: int) -> None:
    try:
        cfg = await _notification_config(db)
        if not any(cfg.get(f"{channel}_enabled") for channel in ("webhook", "telegram", "wecom", "dingtalk", "outbox")):
            return
        cutoff = utcnow() - timedelta(hours=NOTIFY_DEDUP_HOURS)
        fresh = [item for item in ready if await _should_notify(db, item, scan_id, cutoff)]
        if not fresh:
            return
        groups = group_ready_signals(fresh)
        await NotificationService.dispatch(cfg, title="机会扫描：发现可开信号", message=_ready_message(groups),
                                           event_type="opportunity_scan")
    except Exception:
        logger.warning("Opportunity scan notification failed", exc_info=True)


async def get_latest_scan(db: AsyncSession) -> Optional[Dict[str, Any]]:
    scan = await db.scalar(select(OpportunityScan).order_by(desc(OpportunityScan.created_at), desc(OpportunityScan.id)).limit(1))
    if not scan:
        return None
    signals = list((await db.scalars(select(OpportunitySignal).where(OpportunitySignal.scan_id == scan.id)
                                    .order_by(OpportunitySignal.id))).all())
    return serialize_scan(scan, signals)


async def get_history(db: AsyncSession, limit: int = 30) -> List[Dict[str, Any]]:
    scans = list((await db.scalars(select(OpportunityScan).order_by(
        desc(OpportunityScan.created_at), desc(OpportunityScan.id)).limit(max(1, min(limit, 100))))).all())
    return [serialize_scan(scan, []) for scan in scans]


async def evaluate_outcomes(db: AsyncSession, *, market: Optional[BinanceMarketClient] = None,
                            now: Optional[datetime] = None) -> Dict[str, int]:
    now = now or utcnow()
    now_ms = int(now.timestamp() * 1000)
    existing = {(row.signal_id, row.horizon_hours) for row in (await db.scalars(select(SignalOutcome))).all()}
    signals = list((await db.scalars(select(OpportunitySignal).order_by(OpportunitySignal.id))).all())
    evaluated = 0
    rows_for_rules: List[Dict[str, Any]] = []
    client = market
    for signal in signals:
        created_ms = _signal_created_ms(signal)
        if not created_ms:
            continue
        system = _json(signal.system_json, {}) or {}
        for horizon in HORIZONS:
            if (signal.id, horizon) in existing:
                continue
            if now_ms < created_ms + horizon * 3600 * 1000:
                continue
            if client is None:
                client = BinanceMarketClient()
            try:
                candles = await client.klines(signal.symbol, "15m", 500)
            except Exception:
                continue
            result = evaluate_signal({**system, "created_at_ms": created_ms}, candles, horizon_hours=horizon)
            db.add(SignalOutcome(signal_id=signal.id, horizon_hours=horizon, outcome=result["outcome"],
                                 mfe_pct=result["mfe_pct"], mae_pct=result["mae_pct"], evaluated_at=now))
            rows_for_rules.append({**system, **result, "category": signal.category, "direction": signal.direction,
                                   "funding_rate": system.get("funding_rate")})
            evaluated += 1
    if evaluated:
        await db.flush()
        existing_rules = {r.text for r in (await db.scalars(select(ExperienceRule))).all()}
        for rule in derive_experience_rules(rows_for_rules):
            if rule["text"] not in existing_rules:
                db.add(ExperienceRule(text=rule["text"], status="candidate",
                                      evidence_json=json.dumps(rule["evidence"], ensure_ascii=False)))
        await db.commit()
    return {"evaluated": evaluated}


def _next_scan_at(now: datetime) -> datetime:
    # 每小时 02 分，UTC；页面展示本地时间。
    base = now.replace(minute=2, second=0, microsecond=0)
    if base <= now:
        base += timedelta(hours=1)
    return base


class OpportunityScanScheduler:
    def __init__(self):
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._last_scan: Optional[datetime] = None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="mirrorquant-opportunity-scan")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while self._running:
            try:
                now = utcnow()
                due = _next_scan_at(now)
                await asyncio.sleep(max(1.0, (due - now).total_seconds()))
                if not self._running:
                    break
                factory = get_session_factory()
                async with factory() as db:
                    await run_scan(db, trigger="scheduled")
                self._last_scan = due
                try:
                    async with factory() as db:
                        await evaluate_outcomes(db)
                except Exception:
                    logger.warning("Opportunity outcome evaluation failed", exc_info=True)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Opportunity scan scheduler tick failed")
                await asyncio.sleep(60)


opportunity_scheduler = OpportunityScanScheduler()
