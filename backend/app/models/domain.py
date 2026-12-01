from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    event,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ExactDecimal(TypeDecorator):
    """Store exact Decimal values as Numeric(36, 18) on Postgres and exact strings on SQLite."""

    impl = String(64)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(Numeric(36, 18))
        return dialect.type_descriptor(String(64))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("Boolean is not a valid Decimal")
        try:
            dec = value if isinstance(value, Decimal) else Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid Decimal value: {value!r}") from exc
        if not dec.is_finite():
            raise ValueError(f"Non-finite Decimal value: {value!r}")
        if dialect.name == "postgresql":
            return dec
        rendered = format(dec, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        Index(
            "uq_users_username_active",
            "username",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    role: Mapped[str] = mapped_column(String(32), default="admin", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    totp_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    totp_pending_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    session_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Logical delete: set instead of removing the row so the audit ledger
    # and the user's follow history stay queryable.
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class InviteCode(Base):
    """One-time or multi-use invitation code for user registration.

    Registration is invite-only: there is no open sign-up. An admin creates
    codes (max_uses, optional expiry); each successful registration consumes
    one use. Revoked, expired, or exhausted codes are rejected.
    """
    __tablename__ = "invite_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    created_by_user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    max_uses: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    used_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class UserPreference(Base):
    __tablename__ = "user_preferences"

    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    notifications_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    risk_defaults_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class UserLeadSubscription(Base):
    __tablename__ = "user_lead_subscriptions"
    __table_args__ = (UniqueConstraint("user_id", "lead_id", name="uq_user_lead_subscription"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    lead_id: Mapped[int] = mapped_column(Integer, ForeignKey("lead_sources.id", ondelete="CASCADE"), nullable=False, index=True)
    channels_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class LoginAttemptGuard(Base):
    __tablename__ = "login_attempt_guards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    guard_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False, index=True)
    key_type: Mapped[str] = mapped_column(String(16), nullable=False)  # ip | user | user_ip
    key_value: Mapped[str] = mapped_column(String(128), nullable=False)
    fail_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_fail_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ip: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_username: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    alert_sent_level: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class ProxyNode(Base):
    __tablename__ = "proxy_nodes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(255), nullable=False)  # e.g. http://127.0.0.1:7890
    region: Mapped[str] = mapped_column(String(32), default="AUTO", nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_healthy: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class LeadSource(Base):
    __tablename__ = "lead_sources"
    __table_args__ = (
        Index(
            "uq_lead_platform_portfolio_active",
            "platform",
            "portfolio_id",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    platform: Mapped[str] = mapped_column(String(32), default="binance_bapi", nullable=False)
    portfolio_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    avatar_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    poll_interval_sec: Mapped[int] = mapped_column(Integer, default=15, nullable=False)
    proxy_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("proxy_nodes.id", ondelete="SET NULL"), nullable=True
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_public_dashboard: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 名额监控：开启后，引擎每轮比对 detail 的 currentCopyCount/maxCopyCount，
    # 满员 → 有空位的跳变只通知一次（见 orchestrator._check_copy_slot）。
    slot_watch_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    position_show: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    margin_balance: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    aum_amount: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    last_trade_time: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="idle", nullable=False)

    snapshot_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    orders_store_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    closed_cache_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    seen_order_keys_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    seen_closed_ids_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notification_config_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    bindings: Mapped[list["CopyBinding"]] = relationship(
        back_populates="lead", cascade="all, delete-orphan"
    )


class TradingAccount(Base):
    __tablename__ = "trading_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)  # okx | binance | bybit | bitget
    environment: Mapped[str] = mapped_column(String(16), default="demo", nullable=False)  # demo | live
    encrypted_credentials: Mapped[str] = mapped_column(Text, nullable=False)
    api_key_masked: Mapped[str] = mapped_column(String(64), nullable=False)
    proxy_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("proxy_nodes.id", ondelete="SET NULL"), nullable=True
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Logical delete: set instead of removing the row so the audit ledger survives.
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    margin_mode: Mapped[str] = mapped_column(String(16), default="cross", nullable=False)
    position_mode: Mapped[str] = mapped_column(String(16), default="hedge", nullable=False)

    usdt_equity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    avail_equity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    hwm_equity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    day_start_equity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    day_start_date: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    risk_equity_json: Mapped[Optional[str]] = mapped_column(Text, default="{}", nullable=True)
    clock_offset_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_notional: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    unrealized_pnl: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    positions_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    last_sync_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="idle", nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    bindings: Mapped[list["CopyBinding"]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )


class CopyBinding(Base):
    __tablename__ = "copy_bindings"
    __table_args__ = (
        Index(
            "uq_binding_lead_account_active",
            "lead_id",
            "account_id",
            unique=True,
            sqlite_where=text("deleted_at IS NULL"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    lead_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lead_sources.id", ondelete="CASCADE"), nullable=False
    )
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("trading_accounts.id", ondelete="CASCADE"), nullable=False
    )
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Logical delete: set instead of removing the row so the audit ledger survives.
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    enable_circuit_breaker: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    enable_leverage_cap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    risk_scale: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    max_total_leverage: Mapped[float] = mapped_column(Float, default=8.0, nullable=False)
    max_single_leverage: Mapped[float] = mapped_column(Float, default=4.0, nullable=False)
    max_instrument_leverage: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    max_drawdown_pct: Mapped[float] = mapped_column(Float, default=30.0, nullable=False)
    daily_max_loss_pct: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    max_slippage_pct: Mapped[Optional[float]] = mapped_column(Float, default=None, nullable=True)
    max_spread_pct: Mapped[float] = mapped_column(Float, default=0.3, nullable=False)
    ioc_offset_pct: Mapped[float] = mapped_column(Float, default=0.5, nullable=False)
    order_mode: Mapped[str] = mapped_column(String(32), default="ioc_then_market", nullable=False)
    # 开仓滑点超限时的处理：block=拦截不下单；limit=改挂限价单，超过有效期未成交自动撤单。
    # max_slippage_pct / slippage_action / limit_order_ttl_sec 为 None 时表示“未设置”，
    # 生效值回退到全局 risk_defaults；设置了则以跟单设置为准。
    slippage_action: Mapped[Optional[str]] = mapped_column(String(16), default=None, nullable=True)
    limit_order_ttl_sec: Mapped[Optional[int]] = mapped_column(Integer, default=None, nullable=True)

    tp_sl_mode: Mapped[str] = mapped_column(String(32), default="follow_lead", nullable=False)  # follow_lead | independent | hybrid_guard
    enable_stop_loss: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    stop_loss_pct: Mapped[float] = mapped_column(Float, default=5.0, nullable=False)
    enable_take_profit: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    take_profit_pct: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    enable_trailing_stop: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    trailing_callback_pct: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)
    hard_stop_loss_pct: Mapped[float] = mapped_column(Float, default=15.0, nullable=False)

    symbol_whitelist_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    symbol_blacklist_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    # 账户对账时自动把无跟单归属的品种加入黑名单；手动条目永不自动移除。
    auto_blacklist_manual: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    symbol_map_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)

    circuit_breaker_tripped: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    circuit_breaker_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    baseline_seeded: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 接入时认领与带单员持仓一致的已有仓位：敞口比率（名义金额/权益）相对差异在容差内即视为同一仓位。
    adopt_existing_positions: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    adopt_tolerance_pct: Mapped[float] = mapped_column(Float, default=10.0, nullable=False)
    # 认领评估只在基线期自动跑一次；评估失败（交易所不可达）时保持 False，下一轮重试。
    adoption_completed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 仅在价格优于带单员成本时建立存量仓位；评估完成持久化，避免重复建仓。
    build_better_entry_positions: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    better_entry_evaluated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    lead: Mapped["LeadSource"] = relationship(back_populates="bindings")
    account: Mapped["TradingAccount"] = relationship(back_populates="bindings")
    debts: Mapped[list["BindingDebt"]] = relationship(
        back_populates="binding", cascade="all, delete-orphan"
    )
    guards: Mapped[list["PositionGuardState"]] = relationship(
        back_populates="binding", cascade="all, delete-orphan"
    )
    allocations: Mapped[list["PositionAllocation"]] = relationship(
        back_populates="binding", cascade="all, delete-orphan"
    )


class PositionAllocation(Base):
    __tablename__ = "position_allocations"
    __table_args__ = (
        UniqueConstraint("binding_id", "inst_id", "pos_side", name="uq_pos_alloc_binding_inst_side"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), nullable=False)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pos_side: Mapped[str] = mapped_column(String(16), nullable=False)
    owned_qty: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    entry_cost: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    owned_qty_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    entry_cost_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    cycle_ratio_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    expected_qty_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    lead_qty_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # Generations keep old history/stop intents from closing a reopened allocation.
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    opened_at_ms: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    binding: Mapped["CopyBinding"] = relationship(back_populates="allocations")


class AutoBlacklistEntry(Base):
    """Durable marker for symbols this binding added to its blacklist automatically."""

    __tablename__ = "auto_blacklist_entries"
    __table_args__ = (
        UniqueConstraint("binding_id", "symbol", name="uq_auto_blacklist_binding_symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class BindingSourceProgress(Base):
    __tablename__ = "binding_source_progress"
    binding_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), primary_key=True)
    source_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    cumulative_qty: Mapped[str] = mapped_column(String(100), default="0", nullable=False)
    cumulative_notional: Mapped[str] = mapped_column(String(100), default="0", nullable=False)


class BindingDelivery(Base):
    __tablename__ = "binding_deliveries"
    binding_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), primary_key=True)
    source_event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    source_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="PENDING", nullable=False)
    exit_account_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    exit_inst_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    exit_pos_side: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    exit_allocation_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    exit_generation: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    exit_initial_owned_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exit_target_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exit_filled_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exit_remaining_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    exit_progress: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    exit_superseded_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)


class BindingPositionProgress(Base):
    __tablename__ = "binding_position_progress"
    binding_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), primary_key=True)
    symbol: Mapped[str] = mapped_column(String(64), primary_key=True)
    position_side: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_time_ms: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    cycle_tracked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source_remaining_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    review_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class OrderIntent(Base):
    __tablename__ = "order_intents"
    __table_args__ = (UniqueConstraint("binding_id", "source_event_id", name="uq_intent_binding_source"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    binding_id: Mapped[int] = mapped_column(Integer, ForeignKey("copy_bindings.id", ondelete="RESTRICT"), nullable=False)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pos_side: Mapped[str] = mapped_column(String(16), nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(100), nullable=False)
    delivery_event_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_qty: Mapped[str] = mapped_column(String(100), nullable=False)
    filled_qty: Mapped[str] = mapped_column(String(100), default="0", nullable=False)
    avg_px: Mapped[str] = mapped_column(String(100), default="0", nullable=False)
    reduce_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    target_usd: Mapped[str] = mapped_column(String(100), default="0", nullable=False)
    source_time_ms: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # 仅“滑点超限改挂限价单”使用：到期时间（毫秒）与委托价；为空表示普通即时订单。
    expires_at_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    limit_px: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # 下单定价（开仓 sizing 用的参考价）；待补金额按此结算，旧意图为空时回退成交均价。
    sizing_px: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    expected_delta_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    lead_delta_qty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    cycle_ratio_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # 终态账本及通知证据确认后不再逐轮扫描，历史缺口仍阻断投递。
    reporting_complete: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class PositionGuardState(Base):
    __tablename__ = "position_guard_states"
    __table_args__ = (
        UniqueConstraint("binding_id", "inst_id", "pos_side", name="uq_pos_guard_binding_inst_side"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), nullable=False
    )
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pos_side: Mapped[str] = mapped_column(String(16), nullable=False)  # long | short
    entry_px: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    peak_px: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    trough_px: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    binding: Mapped["CopyBinding"] = relationship(back_populates="guards")


class BindingDebt(Base):
    __tablename__ = "binding_debts"
    __table_args__ = (
        UniqueConstraint("binding_id", "symbol", "position_side", name="uq_debt_binding_sym_side"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("copy_bindings.id", ondelete="CASCADE"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    position_side: Mapped[str] = mapped_column(String(16), nullable=False)  # LONG | SHORT
    pending_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    pending_usd_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )

    binding: Mapped["CopyBinding"] = relationship(back_populates="debts")


class ExecutionRecord(Base):
    __tablename__ = "execution_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    binding_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("copy_bindings.id", ondelete="SET NULL"), nullable=True
    )
    lead_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    lead_name: Mapped[str] = mapped_column(String(120), nullable=False)
    account_name: Mapped[str] = mapped_column(String(120), nullable=False)

    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    position_side: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    notification_state: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)

    lead_qty: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    lead_price: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    lead_notional: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    my_qty: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    my_price: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    my_qty_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    my_price_exact: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    my_notional: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    slippage_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # 下单时实测的盘口价差（%）；平仓与历史记录不测，NULL 表示未知而非零价差。
    spread_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    delivery_event_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # NULL means not yet reconciled, not a fabricated zero cash flow.
    fee: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # positive charge, negative rebate
    funding: Mapped[Optional[float]] = mapped_column(Float, nullable=True)  # positive receipt, negative payment
    exchange_fill_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    details: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    # 冗余关联键只用于索引定位，证据仍核对原始 payload。
    execution_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    event_key: Mapped[Optional[str]] = mapped_column(String(160), nullable=True, index=True)
    # 带单源事件 ID：同一事件的执行结果与风控拦截通知在发送时合并/去重。
    merge_key: Mapped[Optional[str]] = mapped_column(String(160), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    owner_user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    lead_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    destination_type: Mapped[Optional[str]] = mapped_column(String(32), default="system", nullable=True, index=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # Expiring claims permit recovery after a worker dies during delivery.
    claimed_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


@event.listens_for(NotificationOutbox, "before_insert")
@event.listens_for(NotificationOutbox, "before_update")
def _index_notification_payload(_mapper, _connection, row) -> None:
    # 兼容旧调用方直接构造 payload，同时不把损坏 JSON 当作有效证据。
    try:
        payload = json.loads(row.payload)
        row.execution_id = payload.get("execution_id") if type(payload.get("execution_id")) is int else None
        row.event_key = payload.get("event_key") if isinstance(payload.get("event_key"), str) else None
        row.merge_key = payload.get("merge_key") if isinstance(payload.get("merge_key"), str) else None
        if row.owner_user_id is None and type(payload.get("owner_user_id")) is int:
            row.owner_user_id = payload["owner_user_id"]
        if row.lead_id is None and type(payload.get("lead_id")) is int:
            row.lead_id = payload["lead_id"]
        if row.destination_type is None and isinstance(payload.get("destination_type"), str):
            row.destination_type = payload["destination_type"]
    except (ValueError, TypeError, AttributeError):
        row.execution_id = row.event_key = row.merge_key = None


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    username: Mapped[str] = mapped_column(String(64), default="system", nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    details: Mapped[str] = mapped_column(Text, default="", nullable=False)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False, index=True
    )


class SystemConfig(Base):
    __tablename__ = "system_configs"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class AccountEquitySnapshot(Base):
    """Account equity & risk snapshot bucketed at raw (60s), hour, or day resolution."""

    __tablename__ = "account_equity_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "currency", "resolution", "bucket_start_ms", name="uq_acct_eq_snap_bucket"),
        Index("ix_acct_eq_snap_captured", "account_id", "currency", "captured_at_ms"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(16), default="USDT", nullable=False)
    captured_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bucket_start_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolution: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    equity: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    equity_min: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    equity_max: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    wallet_balance: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    available_balance: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    unrealized_pnl: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    total_notional: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    long_notional: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    short_notional: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    net_notional: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    initial_margin: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    maintenance_margin: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    margin_ratio: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    effective_leverage: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    position_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    open_order_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    balance_as_of_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    positions_as_of_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    data_quality: Mapped[str] = mapped_column(String(16), default="ok", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AccountCashflowEntry(Base):
    """Futures cashflow ledger (transfers, realized PnL, funding, commissions, rebates, etc.)."""

    __tablename__ = "account_cashflow_entries"
    __table_args__ = (
        Index(
            "uq_acct_cashflow_ext",
            "account_id",
            "exchange",
            "external_id",
            "raw_type",
            unique=True,
            sqlite_where=text("external_id IS NOT NULL"),
            postgresql_where=text("external_id IS NOT NULL"),
        ),
        UniqueConstraint("account_id", "exchange", "dedupe_key", name="uq_acct_cashflow_dedupe"),
        Index("ix_acct_cashflow_time", "account_id", "occurred_at_ms", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False)
    asset: Mapped[str] = mapped_column(String(32), nullable=False)
    raw_type: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    signed_amount: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    symbol: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    occurred_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source: Mapped[str] = mapped_column(String(32), default="exchange_income", nullable=False)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AccountTradeFill(Base):
    """Normalized exchange trade fills with system/manual attribution."""

    __tablename__ = "account_trade_fills"
    __table_args__ = (
        UniqueConstraint("account_id", "exchange", "exchange_fill_id", name="uq_acct_trade_fill"),
        Index("ix_acct_fill_time", "account_id", "occurred_at_ms", "id"),
        Index("ix_acct_fill_sym_time", "account_id", "symbol", "occurred_at_ms"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    exchange_fill_id: Mapped[str] = mapped_column(String(128), nullable=False)
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    client_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    position_side: Mapped[str] = mapped_column(String(16), nullable=False)
    qty: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    price: Mapped[Decimal] = mapped_column(ExactDecimal(), nullable=False)
    quote_qty: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    realized_pnl: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    commission_amount: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    commission_asset: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    maker: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    occurred_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_class: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    attribution_confidence: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    binding_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    execution_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AccountOrderHistory(Base):
    """Normalized ordinary, conditional, TP/SL, trailing-stop, and force-liquidation orders."""

    __tablename__ = "account_order_history"
    __table_args__ = (
        Index(
            "uq_acct_order_hist_order_id",
            "account_id",
            "exchange",
            "exchange_order_id",
            unique=True,
            sqlite_where=text("exchange_order_id IS NOT NULL"),
            postgresql_where=text("exchange_order_id IS NOT NULL"),
        ),
        Index(
            "uq_acct_order_hist_algo_id",
            "account_id",
            "exchange",
            "algo_id",
            unique=True,
            sqlite_where=text("algo_id IS NOT NULL"),
            postgresql_where=text("algo_id IS NOT NULL"),
        ),
        UniqueConstraint("account_id", "exchange", "dedupe_key", name="uq_acct_order_hist_dedupe"),
        Index("ix_acct_order_hist_time", "account_id", "updated_at_ms", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    exchange: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    exchange_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    client_order_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    algo_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    client_algo_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    category: Mapped[str] = mapped_column(String(32), default="ordinary", nullable=False)
    symbol: Mapped[str] = mapped_column(String(64), nullable=False)
    inst_id: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    position_side: Mapped[str] = mapped_column(String(16), nullable=False)
    order_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    qty: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    filled_qty: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    avg_price: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    limit_price: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    trigger_price: Mapped[Optional[Decimal]] = mapped_column(ExactDecimal(), nullable=True)
    reduce_only: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    close_position: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    working_type: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    source_class: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    binding_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    execution_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    intent_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AccountOpenOrderSnapshot(Base):
    """Last successfully fetched normalized open orders for an account."""

    __tablename__ = "account_open_order_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    fetched_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    order_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    orders_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class AccountDatasetSyncState(Base):
    """Per-account, per-dataset sync coverage, cursor, and error tracking."""

    __tablename__ = "account_dataset_sync_states"
    __table_args__ = (
        UniqueConstraint("account_id", "dataset", name="uq_acct_dataset_sync"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    dataset: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="unavailable", nullable=False)
    coverage_start_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    coverage_end_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    cursor_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_attempt_at_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_success_at_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    last_error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    last_error_message: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    record_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class AccountAlertState(Base):
    """Lifecycle tracking (first seen, last seen, resolved) for account-level alerts."""

    __tablename__ = "account_alert_states"
    __table_args__ = (
        UniqueConstraint("account_id", "code", "scope_key", name="uq_acct_alert_state"),
        Index("ix_acct_alert_active", "account_id", "status", "severity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    first_seen_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_seen_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    resolved_at_ms: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    message_key: Mapped[str] = mapped_column(String(128), nullable=False)
    params_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    evidence_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class OpportunityScan(Base):
    """One scheduled or manual opportunity-scan round."""

    __tablename__ = "opportunity_scans"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class OpportunitySignal(Base):
    __tablename__ = "opportunity_signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("opportunity_scans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    asset_class: Mapped[str] = mapped_column(String(16), default="COIN", nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), default="neutral", nullable=False)
    price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    trigger_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    stop_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    target1: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    target2: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    rr: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    suggested_notional: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    worst_loss: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    correlation_hint: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    system_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ai_status: Mapped[str] = mapped_column(String(24), default="disabled", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AISettings(Base):
    """Single-row OpenAI-compatible opportunity-analysis configuration."""

    __tablename__ = "ai_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    base_url: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    model: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    api_key_encrypted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    max_symbols: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    timeout_sec: Mapped[float] = mapped_column(Float, default=20.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class ExperienceRule(Base):
    """Candidate/active/retired lessons derived from signal outcomes."""

    __tablename__ = "experience_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="candidate", nullable=False)
    evidence_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )


class SignalOutcome(Base):
    __tablename__ = "signal_outcomes"
    __table_args__ = (
        UniqueConstraint("signal_id", "horizon_hours", name="uq_signal_outcome_horizon"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("opportunity_signals.id", ondelete="CASCADE"), nullable=False, index=True
    )
    horizon_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), default="neither", nullable=False)
    mfe_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mae_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
