"""Public Binance USDT-M market data used by the opportunity scanner."""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote, urlencode

from app.services.proxy.manager import ProxyManager

FAPI_PRIMARY = "https://www.binance.com"
FAPI_FALLBACK = "https://fapi.binance.com"
COIN_POOL_SIZE = 5
EQUITY_POOL_SIZE = 30
TIMEFRAME_LIMIT = {"15m": 300, "1h": 220, "4h": 220, "1d": 60}
FALLBACK_EQUITY_SYMBOLS = (
    "NVDAUSDT", "TSLAUSDT", "AAPLUSDT", "MSFTUSDT", "AMZNUSDT", "METAUSDT",
    "GOOGLUSDT", "COINUSDT", "MSTRUSDT", "HOODUSDT", "MUUSDT", "AMDUSDT",
    "SOXLUSDT", "SOXSUSDT", "SNDKUSDT", "ANTUSDT", "QQQUSDT", "SPYUSDT",
    "TQQQUSDT", "SQQQUSDT", "INTCUSDT", "MRVLUSDT", "NBISUSDT", "CRWVUSDT",
    "SPCXUSDT", "CRCLUSDT", "KORUUSDT", "EWYUSDT", "DRAMUSDT", "SNXXUSDT",
    "SKHYUSDT", "MUUUSDT", "BEUSDT",
)


def _finite(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result == result and abs(result) != float("inf") else None


class MarketDataError(RuntimeError):
    pass


class BinanceMarketClient:
    """Small fail-closed public client; callers persist per-symbol errors."""

    exchange = "binance"

    def __init__(self, proxy_url: Optional[str] = None, timeout: float = 12.0):
        self.proxy_url = proxy_url
        self.timeout = timeout

    async def _get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        query = ""
        if params:
            query = "?" + urlencode({k: v for k, v in params.items() if v is not None})
        errors = []
        async with ProxyManager.build_client(proxy_url=self.proxy_url, timeout=self.timeout, exchange=self.exchange) as client:
            for base in (FAPI_PRIMARY, FAPI_FALLBACK):
                try:
                    response = await asyncio.wait_for(client.get(base + path + query), timeout=self.timeout)
                    if response.status_code == 200:
                        return response.json()
                    errors.append(f"HTTP {response.status_code}")
                except asyncio.TimeoutError:
                    errors.append("timeout")
                except Exception as exc:
                    errors.append(type(exc).__name__)
        raise MarketDataError("Binance public data unavailable: " + ", ".join(errors[:3]))

    async def exchange_info(self) -> List[Dict[str, Any]]:
        payload = await self._get("/fapi/v1/exchangeInfo")
        symbols = payload.get("symbols") if isinstance(payload, dict) else None
        if not isinstance(symbols, list):
            raise MarketDataError("Binance exchangeInfo payload is invalid")
        return [item for item in symbols if isinstance(item, dict)]

    async def tickers_24h(self) -> List[Dict[str, Any]]:
        payload = await self._get("/fapi/v1/ticker/24hr")
        if not isinstance(payload, list):
            raise MarketDataError("Binance 24h ticker payload is invalid")
        return [item for item in payload if isinstance(item, dict)]

    async def klines(self, symbol: str, interval: str, limit: int) -> List[Dict[str, float]]:
        if interval not in TIMEFRAME_LIMIT:
            raise MarketDataError("Unsupported kline interval")
        # The rule layer needs EMA200 on 4h; never let a caller request less.
        limit = max(int(limit), 220 if interval == "4h" else 1)
        rows = await self._get("/fapi/v1/klines", {"symbol": symbol, "interval": interval, "limit": limit})
        if not isinstance(rows, list):
            raise MarketDataError("Binance kline payload is invalid")
        result = []
        now_ms = time.time() * 1000
        for row in rows:
            try:
                close_time = int(row[6])
                # Only closed candles are eligible; Binance marks the current candle's close in the future.
                if close_time >= now_ms:
                    continue
                result.append({"ot": int(row[0]), "o": float(row[1]), "h": float(row[2]),
                               "l": float(row[3]), "c": float(row[4]), "v": float(row[5]), "ct": close_time})
            except (IndexError, TypeError, ValueError):
                continue
        return result

    async def premium_index(self, symbol: Optional[str] = None) -> Any:
        return await self._get("/fapi/v1/premiumIndex", {"symbol": symbol} if symbol else None)

    async def open_interest(self, symbol: str) -> Optional[float]:
        try:
            payload = await self._get("/fapi/v1/openInterest", {"symbol": symbol})
            return _finite(payload.get("openInterest")) if isinstance(payload, dict) else None
        except MarketDataError:
            return None

    async def funding_rate(self, symbol: str) -> Optional[float]:
        try:
            payload = await self.premium_index(symbol)
            if isinstance(payload, dict):
                return _finite(payload.get("lastFundingRate"))
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict) and item.get("symbol") == symbol:
                        return _finite(item.get("lastFundingRate"))
        except MarketDataError:
            return None
        return None


def is_equity_contract(item: Dict[str, Any]) -> bool:
    contract_type = str(item.get("contractType") or "").upper()
    underlying = str(item.get("underlyingType") or "").upper()
    return underlying == "EQUITY" or "TRADIFI" in contract_type or "EQUITY" in contract_type


def select_symbol_pool(info: Iterable[Dict[str, Any]], tickers: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Top COIN_POOL_SIZE coin and top EQUITY_POOL_SIZE equity USDT perpetuals by 24h quote volume."""
    ticker_map = {str(t.get("symbol") or "").upper(): t for t in tickers}
    rows = []
    for item in info:
        symbol = str(item.get("symbol") or "").upper()
        if not symbol.endswith("USDT"):
            continue
        if item.get("quoteAsset") != "USDT" or item.get("status") not in (None, "TRADING"):
            continue
        contract_type = str(item.get("contractType") or "").upper()
        if contract_type and contract_type != "PERPETUAL" and "TRADIFI" not in contract_type:
            continue
        ticker = ticker_map.get(symbol)
        volume = _finite(ticker.get("quoteVolume")) if ticker else None
        if volume is None:
            continue
        rows.append({"symbol": symbol, "asset_class": "EQUITY" if is_equity_contract(item) else "COIN",
                     "quote_volume": volume})
    coins = sorted((r for r in rows if r["asset_class"] == "COIN"), key=lambda r: r["quote_volume"], reverse=True)[:COIN_POOL_SIZE]
    equities = sorted((r for r in rows if r["asset_class"] == "EQUITY"), key=lambda r: r["quote_volume"], reverse=True)[:EQUITY_POOL_SIZE]
    if not equities:
        # 分类字段缺失时使用内置美股合约名单兜底；成交额缺失的标的仍会单独排除并记录原因。
        existing = {r["symbol"] for r in rows}
        for symbol in FALLBACK_EQUITY_SYMBOLS:
            if symbol in existing and not any(r["symbol"] == symbol for r in coins):
                equities.append({"symbol": symbol, "asset_class": "EQUITY", "quote_volume": 0.0})
            if len(equities) >= EQUITY_POOL_SIZE:
                break
    return coins + equities


async def collect_market_context(
    client: BinanceMarketClient,
    symbol: str,
    *,
    include_15m: bool = True,
) -> Dict[str, Any]:
    intervals = ["1h", "4h", "1d"] + (["15m"] if include_15m else [])
    tasks = {interval: client.klines(symbol, interval, TIMEFRAME_LIMIT[interval]) for interval in intervals}
    tasks["funding"] = client.funding_rate(symbol)
    tasks["open_interest"] = client.open_interest(symbol)
    values = await asyncio.gather(*tasks.values(), return_exceptions=True)
    result: Dict[str, Any] = {}
    for key, value in zip(tasks.keys(), values):
        if isinstance(value, BaseException):
            if key in ("funding", "open_interest"):
                result[key] = None
            else:
                raise MarketDataError(f"{key} data failed ({type(value).__name__})") from value
        else:
            result[key] = value
    return result
