"""Causal-order regressions use fake adapters, persisted state and no sink I/O."""
import asyncio
import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.database import get_session_factory
from app.core.security import CredentialVault
from app.models.domain import BindingPositionProgress, BindingDelivery, BindingSourceProgress, CopyBinding, ExecutionRecord, LeadSource, OrderIntent, PositionAllocation, TradingAccount
from app.services.adapters.base import ExchangePosition
from app.services.engine.router import CopyRouter
from app.services.lead_collector.binance_bapi import group_orders_into_batches, order_dedup_key
from test_auto_follow_hidden_positions import workflow as hidden_workflow, fixed_clock, hidden_snapshot, opening_order, NOW_MS
from test_router_remediations import trading
from test_independent_lifecycle_regressions import prepare_simulation


@pytest.fixture
async def workflow(hidden_workflow):
    async def positions():
        quantity = sum((Decimal(call.kwargs['sz']) for call in hidden_workflow.adapter.place_order.await_args_list), Decimal('0'))
        return [ExchangePosition('BTCUSDT', 'BTCUSDT', 'long', 'cross', float(quantity), float(quantity),
            100, 0, 0, float(quantity * 100), 10)] if quantity else []
    hidden_workflow.adapter.get_positions.side_effect = positions
    return hidden_workflow


@pytest.mark.parametrize('arrival', ['chronological', 'reverse'])
async def test_same_batch_reductions_with_trustworthy_order_finish_at_one(trading, monkeypatch, arrival):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for opening in range(4):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '2')
    simulation.history[-1]['orderId'] = 'zz-earlier'
    simulation.event('SELL', '1')
    simulation.history[-1]['orderId'] = 'aa-later'
    if arrival == 'reverse':
        simulation.history[-2:] = list(reversed(simulation.history[-2:]))
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    assert Decimal(own.owned_qty_exact) == 1 and simulation.physical == 6 and other.owned_qty_exact == '2'
    assert [Decimal(order['quantity']) for order in simulation.orders.values()] == [1, 1, 1, 1, 2, 1]
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    assert state.source_remaining_qty == '1' and state.review_reason is None
    async with get_session_factory()() as restarted:
        lead = await restarted.get(LeadSource, trading.lead.id)
        for replay in range(2):
            await CopyRouter(engine.router.vault).process_lead_events(restarted, lead,
                list(json.loads(lead.orders_store_json).values()), [], json.loads(lead.snapshot_json), [])
        assert len((await restarted.scalars(select(OrderIntent))).all()) == 6
    assert len(simulation.orders) == 6


async def test_overlapping_close_intervals_follow_by_completion_time(trading, monkeypatch):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for opening in range(4):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '2')
    simulation.event('SELL', '1')
    # 两笔减仓的订单存续区间重叠、完成时刻不同：同向减仓在库存上可交换，
    # 快照库存校验能证明合计减仓量，不应再被顺序证据拦截。
    simulation.history[-2]['orderTime'] = simulation.now - 1500
    simulation.history[-2]['orderUpdateTime'] = simulation.now - 1000
    simulation.history[-1]['orderTime'] = simulation.now - 1200
    simulation.history[-1]['orderUpdateTime'] = simulation.now - 500
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    assert Decimal(own.owned_qty_exact) == 1 and simulation.physical == 6 and other.owned_qty_exact == '2'
    assert [Decimal(order['quantity']) for order in simulation.orders.values()] == [1, 1, 1, 1, 2, 1]
    assert state.source_remaining_qty == '1' and state.review_reason is None
    assert not (await trading.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.status == 'BLOCKED_SOURCE_ORDERING'))).all()


@pytest.mark.parametrize('timestamp_kind', ['equal', 'missing', 'zero', 'future', 'reversed_update', 'malformed', 'boolean'])
async def test_unprovable_ordering_blocks_before_any_mutation(workflow, timestamp_kind):
    snapshot = hidden_snapshot()
    snapshot['openPositions'][0]['qty'] = 2
    snapshot['openPositions'][0]['qtyExact'] = '2'
    first = opening_order()
    second = {**opening_order(), 'orderId': 'another-event'}
    if timestamp_kind == 'missing':
        first['orderTime'] = first['orderUpdateTime'] = None
    elif timestamp_kind == 'zero':
        first['orderTime'] = first['orderUpdateTime'] = 0
    elif timestamp_kind == 'future':
        first['orderTime'] = first['orderUpdateTime'] = NOW_MS + 1
    elif timestamp_kind == 'reversed_update':
        first['orderUpdateTime'] = first['orderTime'] - 1
    elif timestamp_kind == 'malformed':
        first['orderTime'] = first['orderUpdateTime'] = 'invalid'
    elif timestamp_kind == 'boolean':
        first['orderTime'] = first['orderUpdateTime'] = True
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    for router in (workflow.router, CopyRouter(CredentialVault())):
        await router.process_lead_events(workflow.db, workflow.lead, [second, first], [], snapshot, [workflow.proxy])
    workflow.adapter.place_order.assert_not_awaited()
    state = await workflow.db.get(BindingPositionProgress, (workflow.binding.id, 'BTCUSDT', 'LONG'))
    assert state.review_reason
    deliveries = (await workflow.db.scalars(select(BindingDelivery))).all()
    assert len(deliveries) == 2 and all(row.exit_progress == 'REVIEW_REQUIRED' for row in deliveries)
    assert not (await workflow.db.scalars(select(OrderIntent))).all()
    blocked = (await workflow.db.scalars(select(ExecutionRecord))).all()
    assert len(blocked) == 2 and all(row.status == 'BLOCKED_SOURCE_ORDERING' for row in blocked)


async def test_concurrent_intake_and_restart_do_not_duplicate(workflow):
    snapshot = hidden_snapshot()
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    async def intake():
        async with get_session_factory()() as session:
            lead = await session.get(LeadSource, workflow.lead.id)
            await CopyRouter(CredentialVault()).process_lead_events(session, lead, [opening_order()], [], snapshot, [workflow.proxy])
    await asyncio.gather(intake(), intake())
    await intake()
    workflow.adapter.place_order.assert_awaited_once()
    assert len((await workflow.db.scalars(select(OrderIntent))).all()) == 1
    assert len((await workflow.db.scalars(select(BindingDelivery))).all()) == 1
    assert len((await workflow.db.scalars(select(ExecutionRecord))).all()) == 1


async def test_partial_source_fill_requires_strictly_new_evidence(workflow):
    snapshot = hidden_snapshot()
    source = opening_order()
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [source], [], snapshot, [workflow.proxy])
    snapshot['openPositions'][0].update(qty=2, qtyExact='2')
    source['executedQty'] = '2'
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await CopyRouter(CredentialVault()).process_lead_events(workflow.db, workflow.lead, [source], [], snapshot, [workflow.proxy])
    workflow.adapter.place_order.assert_awaited_once()
    state = await workflow.db.get(BindingPositionProgress, (workflow.binding.id, 'BTCUSDT', 'LONG'))
    assert state.review_reason and 'equal' in state.review_reason.lower()
    assert len((await workflow.db.scalars(select(OrderIntent))).all()) == 1


async def test_partial_source_fill_with_new_timestamp_is_incremental_and_replay_safe(workflow):
    snapshot = hidden_snapshot()
    source = opening_order()
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [source], [], snapshot, [workflow.proxy])
    snapshot['openPositions'][0].update(qty=2, qtyExact='2')
    source['executedQty'] = '2'
    source['orderUpdateTime'] += 500
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    for router in (workflow.router, CopyRouter(CredentialVault())):
        await router.process_lead_events(workflow.db, workflow.lead, [source], [], snapshot, [workflow.proxy])
    assert workflow.adapter.place_order.await_count == 2
    own = await workflow.db.scalar(select(PositionAllocation))
    assert Decimal(own.owned_qty_exact) == 2
    state = await workflow.db.get(BindingPositionProgress, (workflow.binding.id, 'BTCUSDT', 'LONG'))
    assert state.source_remaining_qty == '2' and state.review_reason is None
    assert len((await workflow.db.scalars(select(OrderIntent))).all()) == 2


async def test_binding_ordering_state_is_isolated(workflow):
    snapshot = hidden_snapshot()
    workflow.lead.snapshot_json = json.dumps(snapshot)
    second_account = TradingAccount(name='second fake follower', exchange=workflow.account.exchange,
        api_key_masked='***', encrypted_credentials=workflow.account.encrypted_credentials,
        usdt_equity=1000, avail_equity=1000, hwm_equity=1000, day_start_equity=1000)
    workflow.db.add(second_account)
    await workflow.db.flush()
    second = CopyBinding(name='second fake binding', lead_id=workflow.lead.id,
        account_id=second_account.id, baseline_seeded=True)
    workflow.db.add(second)
    workflow.db.add(BindingPositionProgress(binding_id=workflow.binding.id, symbol='BTCUSDT',
        position_side='LONG', source_time_ms=NOW_MS + 4000, source_event_id='seeded-watermark'))
    # 审查结论是派生 verdict：用超前的顺序水位作证据让重算立起结论，
    # 而不是直接种一个无证据的结论；结论只应冻结本绑定本合约方向。
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [opening_order()], [], snapshot, [workflow.proxy])
    workflow.adapter.place_order.assert_awaited_once()
    own = await workflow.db.scalar(select(PositionAllocation))
    assert own.binding_id == second.id and Decimal(own.owned_qty_exact) == 1
    second_state = await workflow.db.get(BindingPositionProgress, (second.id, 'BTCUSDT', 'LONG'))
    assert second_state.review_reason is None and second_state.source_remaining_qty == '1'


async def test_partial_update_interval_overlapping_later_applied_event_follows_by_completion(workflow):
    snapshot = hidden_snapshot()
    first = opening_order()
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [first], [], snapshot, [workflow.proxy])
    second = {**opening_order(), 'orderId': 'later-open', 'orderTime': NOW_MS - 700, 'orderUpdateTime': NOW_MS - 700}
    snapshot['openPositions'][0].update(qty=2, qtyExact='2')
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [first, second], [], snapshot, [workflow.proxy])
    first['executedQty'] = '2'
    first['orderUpdateTime'] = NOW_MS - 500
    snapshot['openPositions'][0].update(qty=3, qtyExact='3')
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [first, second], [], snapshot, [workflow.proxy])
    assert workflow.adapter.place_order.await_count == 3
    own = await workflow.db.scalar(select(PositionAllocation))
    assert Decimal(own.owned_qty_exact) == 3
    state = await workflow.db.get(BindingPositionProgress, (workflow.binding.id, 'BTCUSDT', 'LONG'))
    assert state.review_reason is None and state.source_remaining_qty == '3'


async def test_overlapping_initial_order_intervals_follow_by_completion_time(workflow):
    snapshot = hidden_snapshot()
    snapshot['openPositions'][0].update(qty=2, qtyExact='2')
    earlier = opening_order()
    earlier['orderUpdateTime'] = NOW_MS - 500
    middle = {**opening_order(), 'orderId': 'middle', 'orderTime': NOW_MS - 700, 'orderUpdateTime': NOW_MS - 700}
    workflow.lead.snapshot_json = json.dumps(snapshot)
    await workflow.db.commit()
    await workflow.router.process_lead_events(workflow.db, workflow.lead, [earlier, middle], [], snapshot, [workflow.proxy])
    assert workflow.adapter.place_order.await_count == 2
    own = await workflow.db.scalar(select(PositionAllocation))
    assert Decimal(own.owned_qty_exact) == 2
    state = await workflow.db.get(BindingPositionProgress, (workflow.binding.id, 'BTCUSDT', 'LONG'))
    assert state.review_reason is None and state.source_remaining_qty == '2'


def _synthetic_order(order_id, side, qty, timestamp):
    return {
        'orderId': order_id,
        'symbol': 'BTCUSDT',
        'side': side,
        'positionSide': 'LONG',
        'type': 'MARKET',
        'orderTime': timestamp,
        'orderUpdateTime': timestamp,
        'executedQty': qty,
        'avgPrice': '100',
    }


@pytest.mark.parametrize('arrival', ['separate', 'combined'])
async def test_late_reduction_and_same_timestamp_closes_execute_when_inventory_matches(trading, monkeypatch, arrival):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for _ in range(6):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '1')
    watermark_ms = simulation.history[-1]['orderUpdateTime']
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    assert state.source_time_ms == watermark_ms and state.source_remaining_qty == '5'

    # 迟到减仓在水位推进后到达（时间戳小于水位、晚于开仓完成时刻）
    simulation.now += 1000
    simulation.lead_qty -= Decimal('1')
    simulation.history.append(_synthetic_order('synthetic-lead-late-close', 'SELL', '1', watermark_ms - 200))
    if arrival == 'separate':
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
        await trading.db.refresh(state)
        # 迟到减仓执行后，顺序水位不得回退到更早时间戳。
        assert state.review_reason is None and state.source_time_ms == watermark_ms
        assert state.source_remaining_qty == '4'

    # 同刻两笔减仓随同一同步或下一同步到达
    simulation.now += 1000
    same_ms = simulation.now - 10
    simulation.lead_qty -= Decimal('3')
    simulation.history.extend([
        _synthetic_order('synthetic-lead-same-ms-1', 'SELL', '1', same_ms),
        _synthetic_order('synthetic-lead-same-ms-2', 'SELL', '2', same_ms),
    ])
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    await trading.db.refresh(state)
    assert state.review_reason is None and state.source_time_ms == same_ms
    assert state.source_remaining_qty == '1'
    assert Decimal(own.owned_qty_exact) == 1 and simulation.physical == 6 and other.owned_qty_exact == '2'
    placed = list(simulation.orders.values())
    assert [Decimal(order['quantity']) for order in placed[:8]] == [1] * 8
    assert sorted(Decimal(order['quantity']) for order in placed[8:]) == [1, 2]
    assert [order['side'] for order in placed[6:]] == ['SELL'] * 4
    assert not (await trading.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.status == 'BLOCKED_SOURCE_ORDERING'))).all()
    async with get_session_factory()() as restarted:
        lead = await restarted.get(LeadSource, trading.lead.id)
        for _ in range(2):
            await CopyRouter(engine.router.vault).process_lead_events(restarted, lead,
                list(json.loads(lead.orders_store_json).values()), [], json.loads(lead.snapshot_json), [])
        assert len((await restarted.scalars(select(OrderIntent))).all()) == 10
    assert len(simulation.orders) == 10


async def test_late_reduction_blocks_when_snapshot_inventory_conflicts(trading, monkeypatch):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for _ in range(4):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '1')
    watermark_ms = simulation.history[-1]['orderUpdateTime']
    await engine.sync_lead(trading.db, trading.lead, proxies=[])

    # 迟到减仓到达但快照持仓仍是 3（相当于该减仓已被水位库存计入，或快照对不上）
    simulation.now += 1000
    simulation.history.append(_synthetic_order('synthetic-lead-already-counted-late-close', 'SELL', '1', watermark_ms - 200))
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    assert state.review_reason == 'Snapshot inventory conflicts with persisted source inventory; missing causal events or target'
    assert Decimal(own.owned_qty_exact) == 3 and simulation.physical == 8 and other.owned_qty_exact == '2'
    assert len(simulation.orders) == 5
    blocked = (await trading.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.status == 'BLOCKED_SOURCE_ORDERING'))).all()
    assert len(blocked) == 1


@pytest.mark.parametrize('case', ['late_open', 'mixed_pending_with_late_close'])
async def test_late_open_and_mixed_open_close_still_block_ordering(trading, monkeypatch, case):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for _ in range(3):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '1')
    watermark_ms = simulation.history[-1]['orderUpdateTime']
    await engine.sync_lead(trading.db, trading.lead, proxies=[])

    simulation.now += 1000
    if case == 'late_open':
        # 即使快照库存刚好对上，迟到开仓仍会破坏周期归属，必须拦截。
        simulation.lead_qty += Decimal('1')
        simulation.history.append(_synthetic_order('synthetic-lead-late-open', 'BUY', '1', watermark_ms - 200))
    else:
        # 待处理同时存在开仓与迟到减仓时，即使净库存对上也必须拦截。
        simulation.history.extend([
            _synthetic_order('synthetic-lead-late-close-mixed', 'SELL', '1', watermark_ms - 200),
            _synthetic_order('synthetic-lead-newer-open-mixed', 'BUY', '1', simulation.now - 10),
        ])
    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    assert state.review_reason == 'Late or equal source event conflicts with persisted position ordering'
    assert Decimal(own.owned_qty_exact) == 2 and simulation.physical == 7 and other.owned_qty_exact == '2'
    assert len(simulation.orders) == 4
    blocked = (await trading.db.scalars(select(ExecutionRecord).where(
        ExecutionRecord.status == 'BLOCKED_SOURCE_ORDERING'))).all()
    assert len(blocked) == (1 if case == 'late_open' else 2)


async def test_parked_equal_watermark_and_same_ms_closes_recover_when_inventory_matches(trading, monkeypatch):
    simulation, engine, other = await prepare_simulation(trading, monkeypatch)
    for _ in range(5):
        simulation.event('BUY')
        await engine.sync_lead(trading.db, trading.lead, proxies=[])
    simulation.event('SELL', '1')
    watermark_ms = simulation.history[-1]['orderUpdateTime']
    await engine.sync_lead(trading.db, trading.lead, proxies=[])

    # 模拟线上升级前的冻结现场：已有水位、待处理全是 SELL（含与水位同刻的一笔及另外两笔同刻减仓），
    # 投递挂在 REVIEW_REQUIRED 且 review_reason 已立起。
    simulation.now += 1000
    same_ms = simulation.now - 10
    parked_orders = [
        _synthetic_order('synthetic-lead-equal-wm-close', 'SELL', '1', watermark_ms),
        _synthetic_order('synthetic-lead-parked-same-1', 'SELL', '1', same_ms),
        _synthetic_order('synthetic-lead-parked-same-2', 'SELL', '1', same_ms),
    ]
    simulation.lead_qty -= Decimal('3')
    simulation.history.extend(parked_orders)
    for raw in parked_orders:
        source_key = order_dedup_key(raw)
        event_id = f"{source_key}:{Decimal(raw['executedQty'])}"
        batch = group_orders_into_batches([raw])[0]
        batch.update(
            qty=raw['executedQty'],
            qtyExact=raw['executedQty'],
            notional=str(Decimal(raw['executedQty']) * Decimal(raw['avgPrice'])),
            notionalExact=str(Decimal(raw['executedQty']) * Decimal(raw['avgPrice'])),
            avgPrice=raw['avgPrice'],
            _event_id=event_id,
            _source_time_ms=raw['orderUpdateTime'],
            _source_start_ms=raw['orderTime'],
            _source_key=source_key,
        )
        trading.db.add(BindingSourceProgress(
            binding_id=trading.binding.id, source_key=source_key,
            cumulative_qty=raw['executedQty'],
            cumulative_notional=str(Decimal(raw['executedQty']) * Decimal(raw['avgPrice'])),
        ))
        trading.db.add(BindingDelivery(
            binding_id=trading.binding.id, source_event_id=event_id,
            source_sequence=raw['orderUpdateTime'], payload_json=json.dumps(batch),
            state='PENDING', exit_progress='REVIEW_REQUIRED',
        ))
    state = await trading.db.get(BindingPositionProgress, (trading.binding.id, 'BTCUSDT', 'LONG'))
    state.review_reason = 'Late or equal source event conflicts with persisted position ordering'
    await trading.db.commit()

    await engine.sync_lead(trading.db, trading.lead, proxies=[])
    own = await trading.db.scalar(select(PositionAllocation).where(PositionAllocation.binding_id == trading.binding.id))
    await trading.db.refresh(state)
    assert state.review_reason is None and state.source_time_ms == same_ms
    assert state.source_remaining_qty == '1'
    assert Decimal(own.owned_qty_exact) == 1 and simulation.physical == 6 and other.owned_qty_exact == '2'
    assert len(simulation.orders) == 9
    assert [order['side'] for order in list(simulation.orders.values())[6:]] == ['SELL'] * 3
    deliveries = (await trading.db.scalars(select(BindingDelivery))).all()
    assert all(row.state == 'APPLIED' for row in deliveries)
