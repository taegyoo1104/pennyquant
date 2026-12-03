"""종료 시 실제 매수 취소 확인을 모의 HTTP로 검증한다."""
from decimal import Decimal

import pytest

from test_live_strategy_execution import buy, live_setup, quote, submit_buy

pytestmark = pytest.mark.asyncio


def complete_cancel(env):
    original = env.transport.cancel_order

    async def cancel(cid):
        result = await original(cid)
        oid = env.transport.orders[cid]['order_id']
        env.market.details[oid]['status'] = 'CANCELED'
        return result

    env.transport.cancel_order = cancel


async def test_shutdown_cancels_unsent_buy_without_post(live_setup):
    env = live_setup
    await env.worker.poll_once()
    order = env.portfolio.submit_buy_with_quote(buy(), quote(), env.clock())
    assert await env.worker.shutdown_buys(timeout_seconds=1)
    assert order.status == 'cancelled'
    assert env.market.posts == []
    assert not env.transport.armed


async def test_shutdown_posts_cancel_and_confirms_original_order(live_setup):
    env = live_setup
    order = await submit_buy(env)
    complete_cancel(env)
    assert await env.worker.shutdown_buys(timeout_seconds=1)
    assert order.status == 'cancelled'
    assert len(env.market.posts) == 2
    assert env.market.posts[-1][0].endswith('/cancel')
    assert not env.portfolio.fills


async def test_shutdown_preserves_partial_fills_and_reports_residual(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED')
    complete_cancel(env)
    assert not await env.worker.shutdown_buys(timeout_seconds=1)
    assert env.portfolio.positions['AAPL'].qty == Decimal('.3')
    assert env.portfolio.orders['buy-1'].status == 'cancelled'
    assert len(env.portfolio.fills) == 1


async def test_shutdown_timeout_does_not_fabricate_cancel_confirmation(live_setup):
    env = live_setup
    order = await submit_buy(env)
    assert not await env.worker.shutdown_buys(timeout_seconds=.02)
    assert order.status == 'cancel_pending'
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert env.portfolio.blockers == ['shutdown_confirmation_timeout']
    assert len(env.market.posts) == 2


async def test_own_cancel_operation_in_open_list_is_not_external_order(live_setup):
    env = live_setup
    order = await submit_buy(env)
    env.portfolio.cancel_order(order.client_id, env.clock())
    await env.worker.poll_once()
    original = env.market.orders

    async def opened(status):
        result = await original(status)
        result['orders'].append({'orderId': 'cancel-broker-1'})
        return result

    env.market.orders = opened
    await env.worker.poll_once()
    assert 'external_open_order' not in env.transport.state['halt_reasons']
    assert order.status == 'cancel_pending'
    assert len(env.market.posts) == 2
