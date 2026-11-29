import os
import sys
import asyncio
import selectors
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

# Add app directory to sys.path
backend_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(backend_dir))

# Configure test environment variables BEFORE importing app config
os.environ["MQ_ENV"] = "test"
os.environ["MQ_ENABLE_BACKGROUND_ENGINE"] = "false"
# Unknown-exchange tests retain the legacy global direct-egress opt-in.
os.environ["MQ_ALLOW_DIRECT_EGRESS"] = "true"
os.environ["MQ_DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["MQ_MASTER_KEY"] = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
os.environ["MQ_JWT_SECRET"] = "TestJWTSecretKeyForTokenSigningAndValidation32!"
os.environ["MQ_BOOTSTRAP_TOKEN"] = "TestBootstrapAuthorizationSecretForSetupOnly!"

from app.core.database import get_db, init_db, reset_db_engine
from app.main import app
from app.services.adapters.factory import close_exchange_adapters
from app.services.lead_collector.binance_bapi import BinanceBapiCollector


class _OfflineSelector(selectors.DefaultSelector):
    """Poll thread completions when the offline shell blocks socket wakeup writes."""

    def select(self, timeout=None):
        return super().select(0.001 if timeout is None else min(timeout, 0.001))


class _OfflineEventLoopPolicy(asyncio.DefaultEventLoopPolicy):
    def new_event_loop(self):
        return asyncio.SelectorEventLoop(selector=_OfflineSelector())


@pytest.fixture(scope="session")
def event_loop_policy():
    if os.environ.get("CODEX_SANDBOX_OFFLINE") == "1":
        return _OfflineEventLoopPolicy()
    return asyncio.DefaultEventLoopPolicy()


@pytest.fixture(autouse=True)
async def setup_test_db():
    # 进程级元数据与连接池不跨测试共享。
    await close_exchange_adapters()
    await BinanceBapiCollector.close_clients()
    await reset_db_engine()
    await init_db()
    yield
    await close_exchange_adapters()
    await BinanceBapiCollector.close_clients()
    await reset_db_engine()


@pytest.fixture
async def async_client():
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"X-MQ-Bootstrap-Token": os.environ["MQ_BOOTSTRAP_TOKEN"]},
    ) as client:
        yield client


# Codex 沙箱会阻止 asyncio 自管道唤醒；仅在测试进程启用短周期轮询，
# 让 aiosqlite/线程回调能在没有跨线程唤醒的情况下继续运行。
import asyncio as _asyncio
from unittest.mock import patch as _patch


def pytest_configure(config):
    if os.environ.get("CODEX_SANDBOX_OFFLINE") == "1" or os.environ.get("MQ_TEST_POLL_WAKEUP") == "1":
        _asyncio.BaseEventLoop._run_once_original = _asyncio.BaseEventLoop._run_once
        _patch("asyncio.BaseEventLoop._run_once", _polling_run_once).start()


def _polling_run_once(self):
    # A normal iteration has ready callbacks to run. Only an otherwise idle
    # loop needs the short selector poll that compensates for a blocked
    # self-pipe wakeup in this sandbox.
    if not self._ready and self._selector is not None:
        events = self._selector.select(0.01)
        if events:
            self._process_events(events)
    _asyncio.BaseEventLoop._run_once_original(self)
