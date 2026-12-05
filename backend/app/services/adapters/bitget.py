from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from decimal import Decimal
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from app.services.adapters.base import (
    AccountRiskInfo,
    BalanceInfo,
    BaseExchangeAdapter,
    CashflowEntry,
    DatasetCapability,
    DatasetPage,
    ExchangeAPIError,
    ExchangePosition,
    InstrumentSpec,
    OpenOrderEntry,
    OrderBook,
    OrderHistoryEntry,
    OrderResult,
    TradeFill,
    api_error,
    make_dedupe_key,
    safe_decimal,
    safe_optional_float,
)
from app.services.proxy.manager import ProxyManager


class BitgetAdapter(BaseExchangeAdapter):
    """Async Bitget V2 USDT-M Futures REST API adapter (Live & Demo)."""

    exchange = "bitget"
    BASE_URL = "https://api.bitget.com"

    def __init__(
        self,
        credentials: Dict[str, str],
        environment: str = "demo",
        proxy_url: Optional[str] = None,
        margin_mode: str = "cross",
        position_mode: str = "hedge",
        timeout: float = 12.0,
    ):
        super().__init__(credentials, environment, proxy_url, margin_mode, position_mode, timeout)
        self.api_key = credentials.get("api_key", "").strip()
        self.secret_key = credentials.get("secret_key", "").strip()
        self.passphrase = credentials.get("passphrase", "").strip()
        self.is_demo = environment == "demo"
        self.product_type = "SUSDT-FUTURES" if self.is_demo else "USDT-FUTURES"

    def _sign(self, timestamp_ms: str, method: str, request_path: str, body_str: str = "") -> str:
        msg = f"{timestamp_ms}{method.upper()}{request_path}{body_str}"
        mac = hmac.new(
            self.secret_key.encode("utf-8"),
            msg.encode("utf-8"),
            hashlib.sha256,
        )
        return base64.b64encode(mac.digest()).decode("utf-8")

    async def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        auth: bool = True,
        retries: int = 3,
    ) -> Any:
        self._check_rate_limit(auth)  # 私有冷却不得串扰其他账户。
        method = method.upper()
        # A mutation may already have reached the exchange when its response is lost.
        attempts = max(1, retries) if method == "GET" else 1
        clean_params = [(k, v) for k, v in sorted((params or {}).items()) if v is not None]
        query_str = urlencode(clean_params)
        request_path = path + (f"?{query_str}" if query_str else "")
        url = f"{self.BASE_URL}{request_path}"
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""

        last_err: Optional[Exception] = None
        async with self.request_client(auth) as client:
            for attempt in range(attempts):
                headers: Dict[str, str] = {
                    "Content-Type": "application/json",
                    "locale": "en-US",
                    "User-Agent": "MirrorQuant/1.0",
                }
                if self.is_demo:
                    headers["paptrading"] = "1"
                if auth:
                    ts = str(int(time.time() * 1000) + self._time_offset_ms)
                    headers["ACCESS-KEY"] = self.api_key
                    headers["ACCESS-SIGN"] = self._sign(ts, method, request_path, body_str)
                    headers["ACCESS-TIMESTAMP"] = ts
                    headers["ACCESS-PASSPHRASE"] = self.passphrase

                try:
                    if method == "GET":
                        resp = await client.get(url, headers=headers)
                    elif method == "POST":
                        resp = await client.post(url, headers=headers, content=body_str)
                    else:
                        raise ValueError(f"Unsupported HTTP method: {method}")

                    if resp.status_code == 429:
                        self._note_rate_limit(resp, auth)
                    # 错误响应也要解析业务码，无法解析时保留未知结果。
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        raise ExchangeAPIError("bitget", "AMBIGUOUS", "Malformed API response")
                    code = str(payload.get("code", ""))
                    if not 200 <= resp.status_code < 300 or code != "00000":
                        if code == "429":
                            self._note_rate_limit(resp, auth)
                        raise api_error("bitget", code, payload.get("msg", ""), payload, resp.status_code)
                    return payload.get("data")
                except ExchangeAPIError:
                    raise
                except Exception as exc:
                    last_err = exc
                    if attempt < attempts - 1:
                        await asyncio.sleep(0.5 * (attempt + 1))
                    else:
                        raise
        raise RuntimeError(f"Bitget request failed ({path}): {last_err}")

    def resolve_symbol(
        self,
        lead_symbol: str,
        instruments: Dict[str, InstrumentSpec],
        symbol_map: Optional[Dict[str, str]] = None,
    ) -> tuple[str, bool]:
        if symbol_map and lead_symbol in symbol_map:
            inst_id = symbol_map[lead_symbol]
        else:
            inst_id = lead_symbol
        return inst_id, self._symbol_matches(lead_symbol, inst_id, instruments)

    async def sync_time(self) -> int:
        sent_ms = time.time() * 1000
        data = await self._request("GET", "/api/v2/public/time", auth=False, retries=1)
        if not isinstance(data, dict) or not data.get("serverTime"):
            raise RuntimeError("Missing Bitget server time")
        return self._calibrate_time(int(data["serverTime"]), sent_ms)

    async def test_connection(self) -> Dict[str, Any]:
        bal = await self.get_usdt_balance()
        positions = await self.get_positions()
        return {
            "ok": True,
            "exchange": "bitget",
            "environment": self.environment,
            "productType": self.product_type,
            "posMode": self.position_mode,
            "usdtEquity": bal.eq,
            "availEquity": bal.avail_eq,
            "openPositions": len(positions),
        }

    async def get_usdt_balance(self) -> BalanceInfo:
        data = await self._request(
            "GET",
            "/api/v2/mix/account/accounts",
            params={"productType": self.product_type},
        )
        for acct in data or []:
            if str(acct.get("marginCoin") or "").upper() in ("USDT", "SUSDT"):
                raw_eq = acct.get("accountEquity")
                eq = float(raw_eq if raw_eq not in (None, "") else acct.get("usdtEquity") or 0)
                # An explicit zero or unknown availability is never replaced by equity.
                raw_avail = acct.get("crossedMaxAvailable") if self.margin_mode == "cross" else acct.get("available")
                avail = float(raw_avail) if raw_avail not in (None, "") else 0.0
                upl = float(acct.get("unrealizedPL") or 0.0)
                cash = eq - upl
                return BalanceInfo(eq=eq, avail_eq=avail, cash_bal=cash, upl=upl, raw=acct)
        return BalanceInfo(eq=0.0, avail_eq=0.0, cash_bal=0.0, upl=0.0)

    async def get_positions(self) -> List[ExchangePosition]:
        margin_coin = "SUSDT" if self.is_demo else "USDT"
        data = await self._request(
            "GET",
            "/api/v2/mix/position/all-position",
            params={"productType": self.product_type, "marginCoin": margin_coin},
        )
        positions: List[ExchangePosition] = []
        for p in data or []:
            sz = float(p.get("total") or 0.0)
            if sz <= 0:
                continue
            sym = str(p.get("symbol") or "")
            hold_side = str(p.get("holdSide") or "").lower()
            hold_side = {"buy": "long", "sell": "short"}.get(hold_side, hold_side)
            if hold_side not in ("long", "short"):
                raise ValueError("Unknown Bitget position direction")
            avg_px = float(p.get("openPriceAvg") or 0.0)
            mark_px = float(p.get("markPrice") or avg_px)
            notional = abs(sz * mark_px)
            upl = float(p.get("unrealizedPL") or 0.0)
            lever = float(p.get("leverage") or 1.0)
            margin_usd = float(p.get("marginSize") or p.get("margin") or 0.0)
            if margin_usd <= 0 and notional > 0 and lever > 0:
                margin_usd = notional / lever
            mgn_mode = "isolated" if str(p.get("marginMode") or "").lower() == "isolated" else "cross"
            liq_price = safe_optional_float(p.get("liquidationPrice"), positive_only=True)
            init_margin = safe_optional_float(p.get("marginSize") or p.get("margin"))
            break_even = safe_optional_float(p.get("breakEvenPrice"), positive_only=True)
            pos_mr = safe_optional_float(p.get("marginRatio"))
            iso_wallet = safe_optional_float(p.get("marginSize")) if mgn_mode == "isolated" else None
            positions.append(
                ExchangePosition(
                    inst_id=sym,
                    symbol=sym,
                    pos_side=hold_side,
                    mgn_mode=mgn_mode,
                    pos=abs(sz),
                    avail_pos=abs(float(p["available"])) if p.get("available") not in (None, "") else 0.0,
                    avg_px=avg_px,
                    cur_px=mark_px,
                    upl=upl,
                    upl_ratio=(upl / margin_usd) if margin_usd > 0 else 0.0,
                    notional_usd=notional,
                    lever=lever,
                    c_time=int(p.get("cTime") or 0),
                    u_time=int(p.get("uTime") or 0),
                    margin_usd=margin_usd,
                    liquidation_price=liq_price,
                    initial_margin=init_margin,
                    break_even_price=break_even,
                    margin_ratio=pos_mr,
                    isolated_wallet=iso_wallet,
                )
            )
        return positions

    async def get_instruments(self, force_refresh: bool = False) -> Dict[str, InstrumentSpec]:
        cached = self._cached_instruments(force_refresh)
        if cached is not None:
            return cached
        data = await self._request("GET", "/api/v2/mix/market/contracts", params={"productType": self.product_type}, auth=False)
        result: Dict[str, InstrumentSpec] = {}
        for item in data or []:
            if item.get("symbolStatus") != "normal" or item.get("symbolType") != "perpetual":
                continue
            try:
                sym = item["symbol"]
                if item["quoteCoin"] not in ("USDT", "SUSDT"):
                    continue
                tick_sz = Decimal(str(item["priceEndStep"])) * Decimal("10") ** -int(item["pricePlace"])
                result[sym] = InstrumentSpec(
                    inst_id=sym, ct_val=Decimal("1"), min_sz=Decimal(str(item["minTradeNum"])),
                    lot_sz=Decimal(str(item["sizeMultiplier"])), tick_sz=tick_sz,
                    max_sz=Decimal(str(item["maxOrderQty"])), market_max_sz=Decimal(str(item["maxMarketOrderQty"])),
                    max_lvr=float(item["maxLever"]), min_notional=Decimal(str(item["minTradeUSDT"])),
                    settle_ccy="USDT", base_ccy=item["baseCoin"],
                )
            except (ValueError, KeyError, ArithmeticError, TypeError):
                continue
        return self._cache_instruments(result)

    async def get_orderbook(self, inst_id: str, depth: int = 5) -> OrderBook:
        if not 1 <= depth <= 50:
            raise ValueError("Invalid requested book depth")
        wire_depth = next(n for n in (1, 5, 15, 50) if n >= depth)
        data = await self._request("GET", "/api/v2/mix/market/merge-depth", params={
            "productType": self.product_type, "symbol": inst_id, "limit": str(wire_depth)
        }, auth=False)
        book = data if isinstance(data, dict) else {}
        return OrderBook(
            bids=[[float(x[0]), float(x[1])] for x in book.get("bids", [])[:depth]],
            asks=[[float(x[0]), float(x[1])] for x in book.get("asks", [])[:depth]],
        )

    async def ensure_leverage(self, inst_id: str, lever: int, pos_side: str = "long", mgn_mode: str = "cross") -> bool:
        self._assert_supported_entry_mode(mgn_mode)
        params = {"symbol": inst_id, "productType": self.product_type, "marginCoin": "SUSDT" if self.is_demo else "USDT"}
        account = await self._request("GET", "/api/v2/mix/account/account", params=params)
        if not account or account.get("posMode") != "hedge_mode" or account.get("marginMode") != "crossed":
            raise ExchangeAPIError(self.exchange, "UNSUPPORTED_MODE", "Bitget symbol must already use hedge and cross margin")
        body = dict(params, leverage=str(lever))
        try:
            await self._request("POST", "/api/v2/mix/account/set-leverage", body=body)
        except ExchangeAPIError:
            return False
        account = await self._request("GET", "/api/v2/mix/account/account", params=params)
        return bool(account) and float(account.get("crossedMarginLeverage") or 0) == lever

    async def get_max_leverage(self, inst_id: str, target_notional: Any) -> int:
        rows = await self._request("GET", "/api/v2/mix/market/query-position-lever", params={
            "productType": self.product_type, "symbol": inst_id
        }, auth=False)
        for tier in sorted(rows or [], key=lambda row: Decimal(str(row["endUnit"]))):
            if Decimal(str(tier["startUnit"])) <= Decimal(str(target_notional)) <= Decimal(str(tier["endUnit"])):
                return int(float(tier["leverage"]))
        raise ValueError("Target exposure exceeds qualified Bitget tiers")

    async def place_order(
        self,
        inst_id: str,
        side: str,
        pos_side: str,
        ord_type: str,
        sz: str,
        px: Optional[str] = None,
        cl_ord_id: Optional[str] = None,
        reduce_only: bool = False,
        td_mode: str = "cross",
    ) -> OrderResult:
        await self.validate_order(inst_id, ord_type, sz, px, reduce_only)
        ot = ord_type.lower()
        bg_margin_mode = "isolated" if td_mode == "isolated" else "crossed"
        body: Dict[str, Any] = {
            "symbol": inst_id,
            "productType": self.product_type,
            "marginMode": bg_margin_mode,
            "marginCoin": "SUSDT" if self.is_demo else "USDT",
            "size": str(sz),
            "orderType": "market" if ot == "market" else "limit",
        }
        if self.position_mode == "hedge":
            # Bitget V2 hedge mode: side = position direction (buy=long, sell=short), tradeSide = open/close
            body["side"] = "buy" if pos_side.lower() == "long" else "sell"
            body["tradeSide"] = "close" if reduce_only else "open"
        else:
            body["side"] = side.lower()
            if reduce_only:
                body["reduceOnly"] = "YES"

        if ot == "ioc":
            body["force"] = "ioc"
            if px is not None:
                body["price"] = str(px)
        elif ot == "limit":
            body["force"] = "gtc"
            if px is not None:
                body["price"] = str(px)

        if cl_ord_id:
            body["clientOid"] = cl_ord_id[:32]

        res = await self._request("POST", "/api/v2/mix/order/place-order", body=body)
        data = res if isinstance(res, dict) else {}
        return OrderResult(
            ord_id=str(data.get("orderId") or ""),
            cl_ord_id=str(data.get("clientOid") or cl_ord_id or ""),
            raw=data,
        )

    async def cancel_order(self, inst_id: str, cl_ord_id: str) -> None:
        """撤销一笔普通挂单；撤单结果以随后的查单为准，失败时抛 ExchangeAPIError。"""
        await self._request("POST", "/api/v2/mix/order/cancel-order", body={
            "symbol": inst_id, "productType": self.product_type,
            "marginCoin": "SUSDT" if self.is_demo else "USDT", "clientOid": cl_ord_id})

    async def get_order(
        self,
        inst_id: str,
        ord_id: Optional[str] = None,
        cl_ord_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        params: Dict[str, Any] = {"productType": self.product_type, "symbol": inst_id}
        if ord_id:
            params["orderId"] = ord_id
        if cl_ord_id:
            params["clientOid"] = cl_ord_id
        try:
            row = await self._request("GET", "/api/v2/mix/order/detail", params=params)
        except ExchangeAPIError as exc:
            if str(exc.code) in ("40768", "40762"):
                return None
            raise
        if not row:
            return None
        if not isinstance(row, dict):
            raise ValueError("Malformed Bitget order lookup response")
        return {
            "ordId": row.get("orderId"),
            "clOrdId": row.get("clientOid"),
            "accFillSz": float(row["baseVolume"]) if row.get("baseVolume") not in (None, "") else None,
            "avgPx": float(row.get("priceAvg") or 0.0),
            "state": row.get("state"),
            "raw": row,
        }

    async def get_open_orders(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        queries = [("/api/v2/mix/order/orders-pending", {})]
        queries.extend(("/api/v2/mix/order/orders-plan-pending", {"planType": kind})
                       for kind in ("normal_plan", "profit_loss", "track_plan"))
        for path, extra in queries:
            result = await self._request("GET", path, params={
                "productType": self.product_type, "limit": 100, **extra,
            })
            page = (result or {}).get("entrustedList")
            if not isinstance(page, list):
                raise ValueError("Incomplete Bitget pending-order inventory")
            # A full page cannot prove absence of additional orders. Fail closed
            # until this venue's page boundary is explicitly reconciled.
            if len(page) >= 100:
                raise ValueError("Bitget pending-order inventory exceeds one qualified page")
            rows.extend(page)
        return rows

    async def place_tp_sl(
        self,
        inst_id: str,
        pos_side: str,
        sz: str,
        tp_px: Optional[str] = None,
        sl_px: Optional[str] = None,
        td_mode: str = "cross",
        close_position: bool = False,
    ) -> Dict[str, Any]:
        if not tp_px and not sl_px:
            return {"ok": False, "details": "No TP/SL trigger price specified"}
        margin_coin = "SUSDT" if self.is_demo else "USDT"
        out: Dict[str, Any] = {"ok": True, "tpOrderId": None, "slOrderId": None}

        async def _submit_plan(plan_type: str, trig_px: str) -> str:
            body: Dict[str, Any] = {
                "marginCoin": margin_coin,
                "productType": self.product_type,
                "symbol": inst_id,
                "planType": plan_type,
                "triggerPrice": str(trig_px),
                "triggerType": "mark_price",
                "holdSide": pos_side.lower() if self.position_mode == "hedge" else ("buy" if pos_side.lower() == "long" else "sell"),
                "size": str(sz),
            }
            res = await self._request("POST", "/api/v2/mix/order/place-tpsl-order", body=body)
            order_id = str((res or {}).get("orderId") or "")
            if not order_id:
                raise ExchangeAPIError(self.exchange, "AMBIGUOUS", "Missing protective order identity")
            return order_id

        if tp_px:
            out["tpOrderId"] = await _submit_plan("pos_profit", tp_px)
        if sl_px:
            out["slOrderId"] = await _submit_plan("pos_loss", sl_px)
        return out

    async def cancel_tp_sl(self, inst_id: str, pos_side: Optional[str] = None) -> bool:
        try:
            pending = await self._request(
                "GET",
                "/api/v2/mix/order/orders-plan-pending",
                params={"productType": self.product_type, "symbol": inst_id, "planType": "profit_loss"},
            )
            items = (pending or {}).get("entrustedList") or []
            ids = [
                {"orderId": x["orderId"]}
                for x in items
                if x.get("orderId") and (not pos_side or str(x.get("posSide") or "").lower() == pos_side.lower())
            ]
            if ids:
                await self._request(
                    "POST",
                    "/api/v2/mix/order/cancel-plan-order",
                    body={
                        "productType": self.product_type,
                        "symbol": inst_id,
                        "marginCoin": "SUSDT" if self.is_demo else "USDT",
                        "orderIdList": ids[:20],
                    },
                )
                return True
            return False
        except Exception:
            return False

    @staticmethod
    def _bitget_pos_side(row: Dict[str, Any]) -> str:
        raw = str(row.get("posSide") or row.get("holdSide") or "").lower()
        if raw in ("long", "buy"):
            return "LONG"
        if raw in ("short", "sell"):
            return "SHORT"
        return "BOTH"

    def get_dataset_capabilities(self) -> Dict[str, DatasetCapability]:
        return {
            "equity": DatasetCapability("equity", True, True),
            "open_orders": DatasetCapability("open_orders", True, True),
            "cashflow": DatasetCapability("cashflow", True, False, retention_days=90, note="Bitget mix account bill retains ~90 days"),
            "fills": DatasetCapability("fills", True, False, retention_days=90, note="Bitget mix fill history retains ~90 days"),
            "orders": DatasetCapability("orders", True, False, retention_days=90, note="Bitget mix order history retains ~90 days"),
            "force_orders": DatasetCapability("force_orders", False, False, note="Not supported separately on Bitget"),
            "commission_rates": DatasetCapability("commission_rates", False, False, note="Not supported separately on Bitget"),
            "daily_snapshots": DatasetCapability("daily_snapshots", False, False, note="Not supported on Bitget"),
        }

    async def get_account_risk_snapshot(self) -> AccountRiskInfo:
        data = await self._request("GET", "/api/v2/mix/account/accounts", params={"productType": self.product_type})
        asset_balances: Dict[str, Dict[str, Optional[Decimal]]] = {}
        usdt_row: Dict[str, Any] = {}
        for acct in data or []:
            if not isinstance(acct, dict):
                continue
            ccy = str(acct.get("marginCoin") or "").upper()
            if not ccy:
                continue
            eq = safe_decimal(acct.get("accountEquity") if acct.get("accountEquity") not in (None, "") else acct.get("usdtEquity"))
            avail = safe_decimal(acct.get("crossedMaxAvailable") if self.margin_mode == "cross" else acct.get("available"))
            upl = safe_decimal(acct.get("unrealizedPL"))
            wb = (eq - upl) if (eq is not None and upl is not None) else eq
            im = safe_decimal(acct.get("locked"))
            norm = "USDT" if ccy in ("USDT", "SUSDT") else ccy
            if norm == "USDT":
                usdt_row = acct
            asset_balances[norm] = {
                "equity": eq, "available": avail, "wallet": wb,
                "upl": upl, "initialMargin": im, "maintenanceMargin": None,
            }
        u_info = asset_balances.get("USDT") or {}
        mr = safe_decimal(usdt_row.get("crossedRiskRate") or usdt_row.get("riskRate"))
        return AccountRiskInfo(
            currency="USDT",
            equity=u_info.get("equity"),
            available_balance=u_info.get("available"),
            wallet_balance=u_info.get("wallet"),
            unrealized_pnl=u_info.get("upl"),
            initial_margin=u_info.get("initialMargin"),
            maintenance_margin=None,
            margin_ratio=mr,
            margin_ratio_source="exchange" if mr is not None else None,
            dual_side_position=(self.position_mode == "hedge"),
            asset_balances=asset_balances,
        )

    async def get_open_orders_normalized(self) -> List[OpenOrderEntry]:
        rows = await self.get_open_orders()
        entries: List[OpenOrderEntry] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").upper()
            oid = str(row.get("orderId") or row.get("clientOid") or "")
            plan_type = str(row.get("planType") or "").lower()
            side = str(row.get("side") or "").upper()
            pos_side = self._bitget_pos_side(row)
            created_ms = int(row["cTime"]) if row.get("cTime") else None
            updated_ms = int(row["uTime"]) if row.get("uTime") else created_ms
            qty = safe_decimal(row.get("size"))
            if not plan_type:
                lmt = safe_decimal(row.get("price"))
                entries.append(OpenOrderEntry(
                    exchange="bitget", order_id=oid, client_order_id=row.get("clientOid"),
                    algo_id=None, category="ordinary", symbol=sym, inst_id=sym,
                    side=side, position_side=pos_side,
                    order_type=str(row.get("orderType") or "LIMIT").upper(),
                    status=str(row.get("status") or row.get("state") or "NEW").upper(),
                    qty=qty, filled_qty=safe_decimal(row.get("baseVolume")),
                    limit_price=lmt if lmt and lmt > 0 else None, trigger_price=None,
                    reduce_only=(str(row.get("tradeSide") or "").lower() == "close") if row.get("tradeSide") else None,
                    close_position=False, working_type=None,
                    created_at_ms=created_ms, updated_at_ms=updated_ms,
                ))
                continue
            tp_px = safe_decimal(row.get("stopSurplusTriggerPrice"))
            sl_px = safe_decimal(row.get("stopLossTriggerPrice"))
            if plan_type == "profit_loss" and tp_px and tp_px > 0 and sl_px and sl_px > 0:
                entries.append(OpenOrderEntry(
                    exchange="bitget", order_id=f"{oid}:tp", client_order_id=row.get("clientOid"),
                    algo_id=oid, category="take_profit", symbol=sym, inst_id=sym,
                    side=side, position_side=pos_side, order_type="PROFIT_LOSS",
                    status=str(row.get("planStatus") or "live").upper(), qty=qty, filled_qty=None,
                    limit_price=None, trigger_price=tp_px, reduce_only=True,
                    close_position=False, working_type=row.get("triggerType"),
                    created_at_ms=created_ms, updated_at_ms=updated_ms,
                ))
                entries.append(OpenOrderEntry(
                    exchange="bitget", order_id=f"{oid}:sl", client_order_id=row.get("clientOid"),
                    algo_id=oid, category="stop_loss", symbol=sym, inst_id=sym,
                    side=side, position_side=pos_side, order_type="PROFIT_LOSS",
                    status=str(row.get("planStatus") or "live").upper(), qty=qty, filled_qty=None,
                    limit_price=None, trigger_price=sl_px, reduce_only=True,
                    close_position=False, working_type=row.get("triggerType"),
                    created_at_ms=created_ms, updated_at_ms=updated_ms,
                ))
                continue
            if plan_type in ("pos_profit", "profit_plan") or (tp_px and tp_px > 0):
                category = "take_profit"
                trig = tp_px or safe_decimal(row.get("triggerPrice"))
            elif plan_type in ("pos_loss", "loss_plan") or (sl_px and sl_px > 0):
                category = "stop_loss"
                trig = sl_px or safe_decimal(row.get("triggerPrice"))
            elif plan_type == "track_plan":
                category = "trailing_stop"
                trig = safe_decimal(row.get("triggerPrice"))
            else:
                category = "conditional"
                trig = safe_decimal(row.get("triggerPrice"))
            lmt = safe_decimal(row.get("executePrice"))
            entries.append(OpenOrderEntry(
                exchange="bitget", order_id=oid, client_order_id=row.get("clientOid"),
                algo_id=oid, category=category, symbol=sym, inst_id=sym,
                side=side, position_side=pos_side, order_type=plan_type.upper(),
                status=str(row.get("planStatus") or "live").upper(), qty=qty, filled_qty=None,
                limit_price=lmt if lmt and lmt > 0 else None,
                trigger_price=trig if trig and trig > 0 else None,
                reduce_only=(str(row.get("tradeSide") or "").lower() == "close") if row.get("tradeSide") else None,
                close_position=False, working_type=row.get("triggerType"),
                created_at_ms=created_ms, updated_at_ms=updated_ms,
            ))
        return entries

    async def get_cashflow_history(
        self, start_ms: int, end_ms: int, cursor: Optional[Dict[str, Any]] = None
    ) -> DatasetPage:
        margin_coin = "SUSDT" if self.is_demo else "USDT"
        items: List[CashflowEntry] = []
        seen: set[str] = set()
        id_less: Optional[str] = None
        seen_cursors: set[str] = set()
        complete = True
        while True:
            params: Dict[str, Any] = {
                "productType": self.product_type, "marginCoin": margin_coin,
                "startTime": str(start_ms), "endTime": str(end_ms), "limit": "100",
            }
            if id_less:
                params["idLessThan"] = id_less
            res = await self._request("GET", "/api/v2/mix/account/bill", params=params)
            bills = (res or {}).get("bills") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            if not isinstance(bills, list):
                raise ValueError("Malformed Bitget account bill response")
            for row in bills:
                if not isinstance(row, dict):
                    continue
                bid = str(row.get("billId") or "").strip() or None
                ts = int(row.get("cTime") or 0)
                amt = safe_decimal(row.get("amount"))
                fee = safe_decimal(row.get("fee"))
                ccy = "USDT" if str(row.get("coin") or margin_coin).upper() == "SUSDT" else str(row.get("coin") or "USDT").upper()
                raw_type = str(row.get("businessType") or "UNKNOWN").upper()
                if amt is None or ts <= 0:
                    continue
                if "TRANSFER" in raw_type:
                    category = "TRANSFER_IN" if amt >= 0 else "TRANSFER_OUT"
                elif "FUND" in raw_type:
                    category = "FUNDING_FEE"
                elif "CLOSE" in raw_type or "PROFIT" in raw_type:
                    category = "REALIZED_PNL"
                else:
                    category = "UNKNOWN"
                sym = str(row.get("symbol") or "").upper() or None
                dkey = make_dedupe_key("bitget", bid, raw_type, ccy, sym, ts, str(amt))
                if dkey not in seen:
                    seen.add(dkey)
                    items.append(CashflowEntry(
                        exchange="bitget", external_id=bid, dedupe_key=dkey,
                        asset=ccy, raw_type=raw_type, category=category,
                        signed_amount=amt, symbol=sym, occurred_at_ms=ts,
                        source="exchange_bill", metadata={"fee": str(fee) if fee is not None else None},
                    ))
            end_id = (res or {}).get("endId") if isinstance(res, dict) else None
            if len(bills) < 100 or not end_id:
                break
            if end_id in seen_cursors:
                complete = False
                break
            seen_cursors.add(end_id)
            id_less = str(end_id)
        items.sort(key=lambda i: (i.occurred_at_ms, i.dedupe_key))
        return DatasetPage(items=items, complete=complete, coverage_start_ms=start_ms, coverage_end_ms=end_ms)

    async def get_trade_fills(
        self, symbols: List[str], start_ms: int, end_ms: int, cursor: Optional[Dict[str, Any]] = None
    ) -> DatasetPage:
        items: List[TradeFill] = []
        seen: set[str] = set()
        id_less: Optional[str] = None
        seen_cursors: set[str] = set()
        complete = True
        while True:
            params: Dict[str, Any] = {
                "productType": self.product_type,
                "startTime": str(start_ms), "endTime": str(end_ms), "limit": "100",
            }
            if id_less:
                params["idLessThan"] = id_less
            res = await self._request("GET", "/api/v2/mix/order/fill-history", params=params)
            rows = (res or {}).get("fillList") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            if not isinstance(rows, list):
                raise ValueError("Malformed Bitget fill-history response")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").upper()
                qty = safe_decimal(row.get("baseVolume"))
                px = safe_decimal(row.get("price"))
                ts = int(row.get("cTime") or 0)
                if not sym or qty is None or px is None or qty <= 0 or ts <= 0:
                    continue
                fid = str(row.get("tradeId") or "") or make_dedupe_key(sym, row.get("orderId"), ts, str(qty), str(px))
                if fid in seen:
                    continue
                seen.add(fid)
                fee_det = (row.get("feeDetail") or [{}])[0] if isinstance(row.get("feeDetail"), list) and row.get("feeDetail") else {}
                raw_fee = safe_decimal(fee_det.get("totalFee") or row.get("fee"))
                comm = abs(raw_fee) if raw_fee is not None else None
                ccy = str(fee_det.get("feeCoin") or "USDT").upper()
                if ccy == "SUSDT":
                    ccy = "USDT"
                items.append(TradeFill(
                    exchange="bitget", exchange_fill_id=fid,
                    exchange_order_id=str(row.get("orderId") or "") or None,
                    client_order_id=None, symbol=sym, inst_id=sym,
                    side=str(row.get("side") or "").upper(),
                    position_side=self._bitget_pos_side(row),
                    qty=qty, price=px, quote_qty=safe_decimal(row.get("quoteVolume")) or (qty * px),
                    realized_pnl=safe_decimal(row.get("profit")),
                    commission_amount=comm, commission_asset=ccy,
                    maker=(str(row.get("tradeScope") or "").lower() == "maker") if row.get("tradeScope") else None,
                    occurred_at_ms=ts, metadata={"tradeSide": row.get("tradeSide")},
                ))
            end_id = (res or {}).get("endId") if isinstance(res, dict) else None
            if len(rows) < 100 or not end_id:
                break
            if end_id in seen_cursors:
                complete = False
                break
            seen_cursors.add(end_id)
            id_less = str(end_id)
        items.sort(key=lambda i: (i.occurred_at_ms, i.exchange_fill_id))
        return DatasetPage(items=items, complete=complete, coverage_start_ms=start_ms, coverage_end_ms=end_ms)

    async def get_order_history(
        self, start_ms: int, end_ms: int, cursor: Optional[Dict[str, Any]] = None, symbols: Optional[List[str]] = None
    ) -> DatasetPage:
        items: List[OrderHistoryEntry] = []
        seen: set[str] = set()
        id_less: Optional[str] = None
        seen_cursors: set[str] = set()
        complete = True
        while True:
            params: Dict[str, Any] = {
                "productType": self.product_type,
                "startTime": str(start_ms), "endTime": str(end_ms), "limit": "100",
            }
            if id_less:
                params["idLessThan"] = id_less
            res = await self._request("GET", "/api/v2/mix/order/orders-history", params=params)
            rows = (res or {}).get("entrustedList") if isinstance(res, dict) else (res if isinstance(res, list) else [])
            if not isinstance(rows, list):
                raise ValueError("Malformed Bitget orders-history response")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                oid = str(row.get("orderId") or "").strip()
                sym = str(row.get("symbol") or "").upper()
                if not oid or not sym:
                    continue
                dkey = f"order:{oid}"
                if dkey in seen:
                    continue
                seen.add(dkey)
                c_ms = int(row.get("cTime") or row.get("uTime") or 0)
                u_ms = int(row.get("uTime") or c_ms)
                lmt = safe_decimal(row.get("price"))
                avg = safe_decimal(row.get("priceAvg"))
                items.append(OrderHistoryEntry(
                    exchange="bitget", dedupe_key=dkey, exchange_order_id=oid,
                    client_order_id=str(row.get("clientOid") or "") or None,
                    algo_id=None, client_algo_id=None, category="ordinary",
                    symbol=sym, inst_id=sym,
                    side=str(row.get("side") or "").upper(),
                    position_side=self._bitget_pos_side(row),
                    order_type=str(row.get("orderType") or "LIMIT").upper(),
                    status=str(row.get("state") or "UNKNOWN").upper(),
                    qty=safe_decimal(row.get("size")),
                    filled_qty=safe_decimal(row.get("baseVolume")),
                    avg_price=avg if avg and avg > 0 else None,
                    limit_price=lmt if lmt and lmt > 0 else None,
                    trigger_price=None,
                    reduce_only=(str(row.get("tradeSide") or "").lower() == "close") if row.get("tradeSide") else None,
                    close_position=False, working_type=None,
                    created_at_ms=c_ms, updated_at_ms=u_ms, metadata={},
                ))
            end_id = (res or {}).get("endId") if isinstance(res, dict) else None
            if len(rows) < 100 or not end_id:
                break
            if end_id in seen_cursors:
                complete = False
                break
            seen_cursors.add(end_id)
            id_less = str(end_id)
        items.sort(key=lambda i: (i.updated_at_ms, i.dedupe_key))
        return DatasetPage(items=items, complete=complete, coverage_start_ms=start_ms, coverage_end_ms=end_ms)
