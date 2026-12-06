"""MirrorQuant MCP server.

Run inside the backend environment, for example:

    python -m app.mcp_server

The default transport is stdio.  The server is bound to one MirrorQuant user
through ``MQ_MCP_USER_ID`` (or ``--user-id``).  Trading writes remain disabled
unless ``MQ_MCP_ENABLE_WRITES=true`` (or ``--enable-writes``) is set, and each
trading write additionally requires ``confirm=true`` plus an idempotency key.

Opening a new position is a separate capability and remains disabled unless
``MQ_MCP_ENABLE_OPEN_POSITION=true`` (or ``--enable-open-position``) is also
set.  The open tool is limited to accounts #5/#7, requires an explicit
authorization reference, re-reads live state and the daily stop line, and
must verify TP/SL protection immediately after the fill.
"""

from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
import ipaddress
import json
import logging
import sys
from typing import Any, Literal, Optional

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import owner_filter, record_audit, require_owner_or_admin
from app.core.config import get_settings
from app.core.database import get_session_factory, init_db
from app.core.secret_mask import mask_sensitive_payload, redact_error_urls
from app.core.security import CredentialVault
from app.core.time_util import to_utc_iso
from app.core.version import get_app_version
from app.models.domain import AuditLog, CopyBinding, SystemConfig, TradingAccount, User
from app.services.adapters.factory import close_exchange_adapters
from app.services.engine.equity import account_equity_display, account_usdt_day_start, account_usdt_hwm
from app.services.engine.orchestrator import orchestrator
from app.services.engine.serialization import execution_lock
from app.services.open_position import open_position as open_position_service
from app.services.position_actions import (
    PositionActionError,
    cancel_position_tp_sl,
    close_position,
    preview_position_reduction,
    reduce_position,
    safe_error_detail,
    set_position_tp_sl,
)

logger = logging.getLogger(__name__)
PosSide = Literal["long", "short"]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)
WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)


class MirrorQuantMCPTools:
    """Database-backed MCP tool implementation.

    The class is separate from the MCP registration layer so tests can inject
    a fake tool object and exercise the real MCP protocol in memory.
    """

    def __init__(
        self,
        *,
        user_id: Optional[int] = None,
        enable_writes: Optional[bool] = None,
        enable_open_position: Optional[bool] = None,
        session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    ):
        settings = get_settings()
        self.user_id = settings.mcp_user_id if user_id is None else user_id
        self.enable_writes = settings.mcp_enable_writes if enable_writes is None else enable_writes
        self.enable_open_position = (
            settings.mcp_enable_open_position if enable_open_position is None else enable_open_position
        )
        self.session_factory = session_factory or get_session_factory()

    async def startup(self) -> None:
        if self.user_id <= 0:
            raise RuntimeError("MQ_MCP_USER_ID must be set to a MirrorQuant user id")
        settings = get_settings()
        settings.resolved_master_key()
        await init_db()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            vault = CredentialVault()
            accounts = list(
                (
                    await db.scalars(
                        select(TradingAccount).where(
                            TradingAccount.owner_user_id == user.id,
                            TradingAccount.deleted_at.is_(None),
                        )
                    )
                ).all()
            )
            for account in accounts:
                if account.encrypted_credentials:
                    vault.decrypt_dict(account.encrypted_credentials)

    async def shutdown(self) -> None:
        await close_exchange_adapters()

    async def _require_user(self, db: AsyncSession) -> User:
        user = await db.scalar(
            select(User).where(
                User.id == self.user_id,
                User.is_active == True,  # noqa: E712 - SQLAlchemy boolean comparison
                User.deleted_at.is_(None),
            )
        )
        if user is None:
            raise ToolError("Configured MCP user is missing or inactive")
        return user

    def _require_write_access(self) -> None:
        if not self.enable_writes:
            raise ToolError("MCP writes are disabled; set MQ_MCP_ENABLE_WRITES=true to enable them")

    def _require_open_position_access(self) -> None:
        self._require_write_access()
        if not self.enable_open_position:
            raise ToolError(
                "MCP open-position channel is disabled; set MQ_MCP_ENABLE_OPEN_POSITION=true to enable it"
            )

    async def _read_account(self, db: AsyncSession, user: User, account_id: int) -> TradingAccount:
        account = await db.get(TradingAccount, account_id)
        if account is None or account.deleted_at is not None:
            raise ToolError("Account not found")
        try:
            require_owner_or_admin(user, account.owner_user_id)
        except Exception as exc:
            raise ToolError("Account not found") from exc
        return account

    @staticmethod
    def _account_summary(account: TradingAccount) -> dict[str, Any]:
        return {
            "id": account.id,
            "ownerUserId": account.owner_user_id,
            "name": account.name,
            "exchange": account.exchange,
            "environment": account.environment,
            "isEnabled": account.is_enabled,
            "marginMode": account.margin_mode,
            "positionMode": account.position_mode,
            **{key: round(value, 2) for key, value in account_equity_display(account).items()},
            "hwmEquity": round(account_usdt_hwm(account), 2),
            "dayStartEquity": round(account_usdt_day_start(account), 2),
            "totalNotional": round(account.total_notional, 2),
            "unrealizedPnl": round(account.unrealized_pnl, 2),
            "lastSyncAt": to_utc_iso(account.last_sync_at),
            "lastError": redact_error_urls(account.last_error) if account.last_error else None,
            "status": account.status,
        }

    async def health(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            await db.execute(text("SELECT 1"))
            user = await self._require_user(db)
        return {
            "ok": True,
            "app": get_settings().app_name,
            "version": get_app_version(),
            "userId": user.id,
            "username": user.username,
            "writesEnabled": self.enable_writes,
            "openPositionEnabled": self.enable_open_position,
        }

    async def system_status(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            account_count = await db.scalar(
                select(func.count(TradingAccount.id)).where(
                    TradingAccount.deleted_at.is_(None),
                    owner_filter(user, TradingAccount.owner_user_id),
                )
            )
            binding_count = await db.scalar(
                select(func.count(CopyBinding.id)).where(
                    CopyBinding.deleted_at.is_(None),
                    owner_filter(user, CopyBinding.owner_user_id),
                )
            )
            enabled_bindings = await db.scalar(
                select(func.count(CopyBinding.id)).where(
                    CopyBinding.deleted_at.is_(None),
                    CopyBinding.is_enabled == True,  # noqa: E712
                    owner_filter(user, CopyBinding.owner_user_id),
                )
            )
            kill_row = await db.get(SystemConfig, "global_kill_switch")
            try:
                global_kill_switch = json.loads(kill_row.value_json) if kill_row else False
            except (TypeError, ValueError):
                global_kill_switch = False
        return {
            "ok": True,
            "version": get_app_version(),
            "writesEnabled": self.enable_writes,
            "openPositionEnabled": self.enable_open_position,
            "globalKillSwitch": bool(global_kill_switch),
            "accountCount": int(account_count or 0),
            "bindingCount": int(binding_count or 0),
            "enabledBindingCount": int(enabled_bindings or 0),
        }

    async def list_accounts(self) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            rows = list(
                (
                    await db.scalars(
                        select(TradingAccount)
                        .where(
                            TradingAccount.deleted_at.is_(None),
                            owner_filter(user, TradingAccount.owner_user_id),
                        )
                        .order_by(TradingAccount.id)
                    )
                ).all()
            )
        return {"items": [self._account_summary(account) for account in rows]}

    async def get_account_positions(self, account_id: int) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            account = await self._read_account(db, user, account_id)
            positions: list[Any] = []
            if account.positions_json:
                try:
                    parsed = json.loads(account.positions_json)
                    positions = parsed if isinstance(parsed, list) else []
                except (TypeError, ValueError):
                    positions = []
            return {
                "account": self._account_summary(account),
                "positions": mask_sensitive_payload(positions),
                "source": "snapshot",
                "lastSyncAt": to_utc_iso(account.last_sync_at),
            }

    async def get_live_positions(self, account_id: int) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            account = await self._read_account(db, user, account_id)
            async with execution_lock():
                try:
                    adapter = await orchestrator.account_adapter(db, account)
                    positions = await adapter.get_live_positions()
                except Exception as exc:
                    raise ToolError("Unable to read live positions") from exc
            return {
                "accountId": account.id,
                "positions": mask_sensitive_payload([position.to_dict() for position in positions]),
                "source": "live",
            }

    async def get_open_orders(self, account_id: int, inst_id: Optional[str] = None) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            account = await self._read_account(db, user, account_id)
            async with execution_lock():
                try:
                    adapter = await orchestrator.account_adapter(db, account)
                    orders = await adapter.get_open_orders_normalized()
                except Exception as exc:
                    raise ToolError("Unable to read live open orders") from exc
            if inst_id:
                orders = [order for order in orders if order.inst_id == inst_id]
            return {
                "accountId": account.id,
                "items": [order.to_dict() for order in orders],
                "source": "live",
            }

    async def list_bindings(self, account_id: Optional[int] = None) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            if account_id is not None:
                await self._read_account(db, user, account_id)
            stmt = select(CopyBinding).where(
                CopyBinding.deleted_at.is_(None),
                owner_filter(user, CopyBinding.owner_user_id),
            )
            if account_id is not None:
                stmt = stmt.where(CopyBinding.account_id == account_id)
            rows = list((await db.scalars(stmt.order_by(CopyBinding.id))).all())

        def parse_list(raw: str) -> list[Any]:
            try:
                parsed = json.loads(raw or "[]")
                return parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                return []

        return {
            "items": [
                {
                    "id": row.id,
                    "name": row.name,
                    "leadId": row.lead_id,
                    "accountId": row.account_id,
                    "isEnabled": row.is_enabled,
                    "circuitBreakerTripped": row.circuit_breaker_tripped,
                    "circuitBreakerReason": redact_error_urls(row.circuit_breaker_reason)
                    if row.circuit_breaker_reason
                    else None,
                    "symbolWhitelist": parse_list(row.symbol_whitelist_json),
                    "symbolBlacklist": parse_list(row.symbol_blacklist_json),
                }
                for row in rows
            ]
        }

    async def preview_position_reduction(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        close_all: bool = False,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await preview_position_reduction(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                close_all=close_all,
                expected_quantity=expected_quantity,
            )

    async def reduce_position(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        close_all: bool = False,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_write_access()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await reduce_position(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                close_all=close_all,
                expected_quantity=expected_quantity,
                confirm=confirm,
                idempotency_key=idempotency_key,
                require_idempotency_key=True,
                source="mcp",
                audit_action="MCP_REDUCE_ACCOUNT_POSITION",
            )

    async def close_position(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_write_access()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await close_position(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                expected_quantity=expected_quantity,
                confirm=confirm,
                idempotency_key=idempotency_key,
                require_idempotency_key=True,
                source="mcp",
                audit_action="MCP_CLOSE_ACCOUNT_POSITION",
            )

    async def set_position_tp_sl(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        tp_px: Optional[str] = None,
        sl_px: Optional[str] = None,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        self._require_write_access()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await set_position_tp_sl(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                tp_px=tp_px,
                sl_px=sl_px,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                expected_quantity=expected_quantity,
                confirm=confirm,
                idempotency_key=idempotency_key,
                require_idempotency_key=True,
                source="mcp",
                audit_action="MCP_SET_ACCOUNT_POSITION_TP_SL",
            )

    async def cancel_position_tp_sl(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require_write_access()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await cancel_position_tp_sl(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                confirm=confirm,
                idempotency_key=idempotency_key,
                require_idempotency_key=True,
                source="mcp",
                audit_action="MCP_CANCEL_ACCOUNT_POSITION_TP_SL",
            )

    async def open_position(
        self,
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        notional_usd: str,
        reference_price: str,
        stop_price: str,
        target_price: str,
        worst_loss_usd: str,
        roundtrip_cost_ratio: str,
        authorization_ref: str,
        confirm: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        self._require_open_position_access()
        async with self.session_factory() as db:
            user = await self._require_user(db)
            return await open_position_service(
                db,
                user,
                account_id,
                inst_id=inst_id,
                pos_side=pos_side,
                notional_usd=notional_usd,
                reference_price=reference_price,
                stop_price=stop_price,
                target_price=target_price,
                worst_loss_usd=worst_loss_usd,
                roundtrip_cost_ratio=roundtrip_cost_ratio,
                authorization_ref=authorization_ref,
                confirm=confirm,
                idempotency_key=idempotency_key,
            )

    async def sync_account(self, account_id: int, confirm: bool) -> dict[str, Any]:
        self._require_write_access()
        if confirm is not True:
            raise ToolError("confirm must be true for a position write")
        async with self.session_factory() as db:
            user = await self._require_user(db)
            account = await self._read_account(db, user, account_id)
            if account.owner_user_id != user.id:
                raise ToolError("Account not found")
            result = await orchestrator.sync_account(db, account)
            await db.refresh(account)
            payload = mask_sensitive_payload({"item": self._account_summary(account), **result})
            await record_audit(
                db,
                "MCP_SYNC_ACCOUNT",
                "account",
                str(account_id),
                json.dumps(
                    {"source": "mcp", "status": "ok" if result.get("ok") is True else "failed"},
                    separators=(",", ":"),
                ),
                user,
                None,
            )
            await db.commit()
            return payload

    async def list_audit_logs(
        self,
        limit: int = 100,
        action: Optional[str] = None,
    ) -> dict[str, Any]:
        bounded_limit = min(max(int(limit), 1), 500)
        async with self.session_factory() as db:
            user = await self._require_user(db)
            stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(bounded_limit)
            if user.role != "admin":
                stmt = stmt.where(AuditLog.user_id == user.id)
            if action:
                stmt = stmt.where(AuditLog.action == action)
            rows = list((await db.scalars(stmt)).all())
        return {
            "items": [
                {
                    "id": row.id,
                    "username": row.username,
                    "action": row.action,
                    "resourceType": row.resource_type,
                    "resourceId": row.resource_id,
                    "details": redact_error_urls(row.details),
                    "createdAt": to_utc_iso(row.created_at),
                }
                for row in rows
            ]
        }


def _tool_error(exc: Exception) -> ToolError:
    if isinstance(exc, ToolError):
        return exc
    if isinstance(exc, PositionActionError):
        return ToolError(exc.detail)
    logger.warning("MCP tool failed (%s)", type(exc).__name__)
    return ToolError(safe_error_detail(exc))


def create_mcp_server(tools: Optional[MirrorQuantMCPTools] = None) -> MCPServer:
    tool_impl = tools or MirrorQuantMCPTools()

    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        await tool_impl.startup()
        try:
            yield {}
        finally:
            await tool_impl.shutdown()

    mcp = MCPServer(
        "MirrorQuant",
        version=get_app_version(),
        instructions=(
            "MirrorQuant operator tools. Preview a reduction before writing. "
            "Trading writes require confirm=true and a unique idempotencyKey. "
            "Reduce/close/TP-SL writes are reduce-only. Opening a new position "
            "uses open_position only when the separate open-position channel is "
            "enabled; it requires authorizationRef, live-state and daily stop-line "
            "checks, and verified TP/SL protection after fill."
        ),
        lifespan=lifespan,
    )

    @mcp.tool(annotations=READ_ONLY)
    async def mirrorquant_health() -> dict[str, Any]:
        """Check MirrorQuant database connectivity, version, bound user, and write enablement."""
        try:
            return await tool_impl.health()
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def get_system_status() -> dict[str, Any]:
        """Return version, kill-switch state, visible account/binding counts, and write enablement."""
        try:
            return await tool_impl.system_status()
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def list_accounts() -> dict[str, Any]:
        """List trading accounts visible to the bound MirrorQuant user, without credentials."""
        try:
            return await tool_impl.list_accounts()
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def get_account_positions(account_id: int) -> dict[str, Any]:
        """Return the last synchronized account snapshot and positions for one account."""
        try:
            return await tool_impl.get_account_positions(account_id)
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def get_live_positions(account_id: int) -> dict[str, Any]:
        """Read live exchange positions for one account."""
        try:
            return await tool_impl.get_live_positions(account_id)
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def get_open_orders(account_id: int, inst_id: Optional[str] = None) -> dict[str, Any]:
        """Read live normalized open orders, optionally filtered by instrument."""
        try:
            return await tool_impl.get_open_orders(account_id, inst_id)
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def list_bindings(account_id: Optional[int] = None) -> dict[str, Any]:
        """List copy-trading bindings visible to the bound user."""
        try:
            return await tool_impl.list_bindings(account_id)
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def preview_position_reduction(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        close_all: bool = False,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        """Preview a reduce-only market reduction without submitting an order.

        Provide exactly one of quantity, notional_usd, fraction, or close_all.
        Decimal values are strings to avoid binary floating-point sizing.
        """
        try:
            return await tool_impl.preview_position_reduction(
                account_id,
                inst_id,
                pos_side,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                close_all=close_all,
                expected_quantity=expected_quantity,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def reduce_position(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        close_all: bool = False,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        """Submit a market reduce-only reduction for an existing position.

        Requires confirm=true and a unique idempotency_key. Provide exactly
        one of quantity, notional_usd, fraction, or close_all. This tool
        cannot open or increase a position.
        """
        try:
            return await tool_impl.reduce_position(
                account_id,
                inst_id,
                pos_side,
                confirm,
                idempotency_key,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                close_all=close_all,
                expected_quantity=expected_quantity,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def close_position(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        """Close the full live position with a market reduce-only order.

        Requires confirm=true and a unique idempotency_key.
        """
        try:
            return await tool_impl.close_position(
                account_id,
                inst_id,
                pos_side,
                confirm,
                idempotency_key,
                expected_quantity=expected_quantity,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def set_position_tp_sl(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
        tp_px: Optional[str] = None,
        sl_px: Optional[str] = None,
        quantity: Optional[str] = None,
        notional_usd: Optional[str] = None,
        fraction: Optional[str] = None,
        expected_quantity: Optional[str] = None,
    ) -> dict[str, Any]:
        """Place protective TP/SL orders for an existing position.

        Requires confirm=true and a unique idempotency_key. Without a size
        selector, protection covers the full live quantity.
        """
        try:
            return await tool_impl.set_position_tp_sl(
                account_id,
                inst_id,
                pos_side,
                confirm,
                idempotency_key,
                tp_px=tp_px,
                sl_px=sl_px,
                quantity=quantity,
                notional_usd=notional_usd,
                fraction=fraction,
                expected_quantity=expected_quantity,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def cancel_position_tp_sl(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        confirm: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Cancel protective TP/SL orders for one instrument and position side.

        Requires confirm=true and a unique idempotency_key. Cancelling can
        leave the position unprotected; read open orders first.
        """
        try:
            return await tool_impl.cancel_position_tp_sl(
                account_id,
                inst_id,
                pos_side,
                confirm,
                idempotency_key,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def open_position(
        account_id: int,
        inst_id: str,
        pos_side: PosSide,
        notional_usd: str,
        reference_price: str,
        stop_price: str,
        target_price: str,
        worst_loss_usd: str,
        roundtrip_cost_ratio: str,
        authorization_ref: str,
        confirm: bool,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Open one new market position with immediate verified TP/SL.

        Disabled unless writes and the separate open-position channel are
        enabled. Only accounts #5/#7 are eligible. Requires authorization_ref,
        confirm=true, a unique idempotency_key, structural stop/target, and a
        worst-loss value consistent with notional, stop distance, and cost.
        """
        try:
            return await tool_impl.open_position(
                account_id,
                inst_id,
                pos_side,
                notional_usd,
                reference_price,
                stop_price,
                target_price,
                worst_loss_usd,
                roundtrip_cost_ratio,
                authorization_ref,
                confirm,
                idempotency_key,
            )
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=WRITE)
    async def sync_account(account_id: int, confirm: bool) -> dict[str, Any]:
        """Refresh one account snapshot from the exchange. Requires confirm=true."""
        try:
            return await tool_impl.sync_account(account_id, confirm)
        except Exception as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(annotations=READ_ONLY)
    async def list_audit_logs(limit: int = 100, action: Optional[str] = None) -> dict[str, Any]:
        """List recent audit records visible to the bound user."""
        try:
            return await tool_impl.list_audit_logs(limit, action)
        except Exception as exc:
            raise _tool_error(exc) from exc

    return mcp


def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Run the MirrorQuant MCP server")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--user-id", type=int, default=None)
    parser.add_argument("--enable-writes", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument("--enable-open-position", action=argparse.BooleanOptionalAction, default=None)
    parser.add_argument(
        "--allow-remote-http",
        action="store_true",
        help="Allow streamable HTTP on a non-loopback host; put authenticated TLS in front of it",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    if args.transport == "streamable-http" and not _is_loopback(args.host) and not args.allow_remote_http:
        parser.error("streamable HTTP on a non-loopback host requires --allow-remote-http")

    tools = MirrorQuantMCPTools(
        user_id=args.user_id,
        enable_writes=args.enable_writes,
        enable_open_position=args.enable_open_position,
    )
    server = create_mcp_server(tools)
    if args.transport == "stdio":
        server.run(transport="stdio")
    else:
        server.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
