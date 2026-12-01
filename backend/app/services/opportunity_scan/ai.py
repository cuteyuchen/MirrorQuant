"""OpenAI-compatible AI judgement with strict numeric immutability."""
from __future__ import annotations

import asyncio
import json
import math
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlsplit

import httpx

from app.services.proxy.manager import ProxyManager

NUMERIC_FIELDS = ("price", "trigger_price", "stop_price", "target1", "target2", "rr", "suggested_notional", "worst_loss")
ALLOWED_DIRECTIONS = {"long", "short", "neutral"}
SYSTEM_PROMPT = (
    "You are a risk-aware trading opportunity reviewer. Return JSON only. "
    "You may give a directional opinion, confidence from 0 to 1, concise reasons, invalidation conditions, "
    "and risk notes. Never change or restate different price, stop, target, RR, notional, or worst-loss values; "
    "those are computed by deterministic code."
)


class AIError(RuntimeError):
    pass


def _valid_base_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("AI base URL must be an HTTP(S) URL without userinfo")
    return value.strip().rstrip("/")


def _finite(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _numbers_match(left: Any, right: Any) -> bool:
    a, b = _finite(left), _finite(right)
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= max(1e-8, abs(b) * 1e-6)


def _extract_json(text: str) -> Dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise AIError("AI response is not a JSON object")
    try:
        value = json.loads(text[start:end + 1])
    except (ValueError, TypeError) as exc:
        raise AIError("AI response JSON is invalid") from exc
    if not isinstance(value, dict):
        raise AIError("AI response must be a JSON object")
    return value


def validate_ai_item(item: Any, system: Dict[str, Any]) -> Dict[str, Any]:
    """Reject a judgement if it conflicts with deterministic numbers or shape."""
    if not isinstance(item, dict):
        raise AIError("AI item must be an object")
    direction = item.get("direction")
    if direction not in ALLOWED_DIRECTIONS:
        raise AIError("AI direction is invalid")
    confidence = _finite(item.get("confidence"))
    if confidence is None or not 0.0 <= confidence <= 1.0:
        raise AIError("AI confidence must be between 0 and 1")
    reasons = item.get("reasons", [])
    invalidations = item.get("invalidations", [])
    risk_notes = item.get("risk_notes", [])
    for name, value in (("reasons", reasons), ("invalidations", invalidations), ("risk_notes", risk_notes)):
        if not isinstance(value, list) or not all(isinstance(entry, str) for entry in value):
            raise AIError(f"AI {name} must be a string array")
    for key in NUMERIC_FIELDS:
        if key in item and not _numbers_match(item.get(key), system.get(key)):
            raise AIError(f"AI changed deterministic field {key}")
    return {
        "direction": direction,
        "confidence": round(confidence, 4),
        "reasons": [entry[:500] for entry in reasons][:8],
        "invalidations": [entry[:500] for entry in invalidations][:8],
        "riskNotes": [entry[:500] for entry in risk_notes][:8],
    }


def validate_ai_response(payload: Any, system_signals: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    if not isinstance(payload, dict):
        raise AIError("AI payload must be an object")
    items = payload.get("items")
    if not isinstance(items, list):
        raise AIError("AI payload must contain an items array")
    by_symbol = {str(signal.get("symbol")).upper(): signal for signal in system_signals}
    accepted: Dict[str, Dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").upper()
        system = by_symbol.get(symbol)
        if not system:
            continue
        try:
            accepted[symbol] = validate_ai_item(item, system)
        except AIError:
            # Invalid individual judgement is discarded; the rule signal remains.
            continue
    return accepted


def build_prompt(signals: Iterable[Dict[str, Any]], experience_rules: Iterable[str] = ()) -> str:
    compact = []
    for signal in signals:
        compact.append({
            "symbol": signal.get("symbol"), "asset_class": signal.get("asset_class"),
            "category": signal.get("category"), "direction": signal.get("direction"),
            "price": signal.get("price"), "trigger_price": signal.get("trigger_price"),
            "stop_price": signal.get("stop_price"), "target1": signal.get("target1"),
            "target2": signal.get("target2"), "rr": signal.get("rr"),
            "suggested_notional": signal.get("suggested_notional"), "worst_loss": signal.get("worst_loss"),
            "confidence": signal.get("confidence"), "execution_score": signal.get("execution_score"),
            "data_quality": signal.get("data_quality"), "data_reliability": signal.get("data_reliability"),
            "data_issues": signal.get("data_issues"), "analysis": signal.get("analysis"),
            "reasons": signal.get("reasons"), "correlation_hint": signal.get("correlation_hint"),
        })
    rules = list(experience_rules)
    return (
        SYSTEM_PROMPT + "\n\n"
        + ("Active experience rules:\n" + "\n".join(f"- {rule}" for rule in rules) + "\n\n" if rules else "")
        + "Review these deterministic candidates:\n" + json.dumps(compact, ensure_ascii=False)
        + "\n\nReturn {\"items\":[{\"symbol\":\"...\",\"direction\":\"long|short|neutral\","
          "\"confidence\":0.0,\"reasons\":[\"...\"],\"invalidations\":[\"...\"],\"risk_notes\":[\"...\"]}]}. "
          "Do not include any other numeric trading plan."
    )


async def request_ai(
    *,
    base_url: str,
    model: str,
    api_key: str,
    signals: List[Dict[str, Any]],
    experience_rules: Iterable[str],
    timeout_sec: float,
) -> Dict[str, Dict[str, Any]]:
    url = _valid_base_url(base_url)
    endpoint = url + ("/chat/completions" if url.endswith("/v1") else "/v1/chat/completions")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(signals, experience_rules)},
        ],
    }
    async with ProxyManager.build_client(timeout=timeout_sec, exchange=None) as client:
        try:
            response = await asyncio.wait_for(client.post(endpoint, headers=headers, json=body), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            raise AIError("AI request timed out") from exc
        except Exception as exc:
            raise AIError(f"AI request failed ({type(exc).__name__})") from exc
    if not 200 <= response.status_code < 300:
        raise AIError(f"AI request failed (HTTP {response.status_code})")
    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AIError("AI response envelope is invalid") from exc
    parsed = _extract_json(content if isinstance(content, str) else json.dumps(content))
    return validate_ai_response(parsed, signals)


async def test_connection(*, base_url: str, model: str, api_key: str, timeout_sec: float = 15.0) -> Dict[str, Any]:
    url = _valid_base_url(base_url)
    endpoint = url + ("/models" if url.endswith("/v1") else "/v1/models")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with ProxyManager.build_client(timeout=timeout_sec, exchange=None) as client:
        try:
            response = await asyncio.wait_for(client.get(endpoint, headers=headers), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            raise AIError("AI connection test timed out") from exc
        except Exception as exc:
            raise AIError(f"AI connection test failed ({type(exc).__name__})") from exc
    if not 200 <= response.status_code < 300:
        raise AIError(f"AI connection test failed (HTTP {response.status_code})")
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    models = payload.get("data") if isinstance(payload, dict) else None
    available = [str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")] if isinstance(models, list) else []
    return {"ok": True, "modelConfigured": bool(model), "modelAvailable": (model in available) if available else None}
