"""실제 수수료 미확정과 주문 누적 비용의 범위를 저장 결과로 구분한다."""
from decimal import Decimal

import pytest

from test_live_strategy_execution import live_setup, submit_buy

pytestmark = pytest.mark.asyncio


async def test_pending_fee_zero_is_not_reported_as_confirmed_free(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee=None, tax=None)
    await env.worker.poll_once()
    row = env.repo.all('executions')[0]
    identity = row['id']
    assert row['fees_final'] is False
    assert row['commission'] is None and row['tax'] is None
    assert Decimal(row['fee']) == 0
    assert row['broker_order_id'] == 'broker-1'
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee='0.02', tax='0')
    await env.worker.poll_once()
    rows = env.repo.all('executions')
    assert len(rows) == 1 and rows[0]['id'] == identity
    assert rows[0]['fees_final'] is True
    assert rows[0]['commission'] == '0.02' and rows[0]['tax'] == '0'
    assert rows[0]['fee_components_scope'] == 'broker_order_cumulative'
    assert Decimal(rows[0]['fee']) == Decimal('.02')


async def test_partial_fill_fee_components_are_explicitly_order_cumulative(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee='0.01')
    await env.worker.poll_once()
    env.market.fill('broker-1', qty='1', fee='0.03', tax='0.01')
    await env.worker.poll_once()
    rows = env.repo.all('executions')
    assert len(rows) == 2
    assert sum((Decimal(row['fee']) for row in rows), Decimal(0)) == Decimal('.04')
    assert all(row['fee_components_scope'] == 'broker_order_cumulative' for row in rows)
    assert all(row['fees_final'] is True and row['commission'] == '0.03' and row['tax'] == '0.01'
               for row in rows)


async def test_confirmed_zero_fee_is_distinct_from_unknown(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1', fee='0', tax='0')
    await env.worker.poll_once()
    row = env.repo.all('executions')[0]
    assert row['fees_final'] is True
    assert row['commission'] == '0' and row['tax'] == '0'
    assert Decimal(row['fee']) == 0
