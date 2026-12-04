"""조건주문 사전 조회는 신규 매수만 막고 확인된 잔량의 매도를 방해하지 않는다."""
import asyncio
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from sessionquant.collectors.common import CapabilityUnavailable, DataQualityError
from sessionquant.collectors.toss_market import TossMarketClient
from sessionquant.live.broker import FractionalRequest

from test_live_strategy_execution import live_setup, quote, sell, submit_buy


async def test_conditional_client_sends_only_account_get_with_cursor():
    async with httpx.AsyncClient() as client:
        market = TossMarketClient(account_seq=7, client=client)
        calls = []

        async def readonly(path, **kwargs):
            calls.append((path, kwargs))
            return {'conditionalOrders': [], 'hasNext': False}

        market._get = readonly
        await market.conditional_orders('OPEN', cursor='next-page', limit=100)
        assert calls == [('/api/v1/conditional-orders', {
            'params': {'status': 'OPEN', 'limit': 100, 'cursor': 'next-page'}, 'account': True})]
        for kwargs in ({'status': 'INVALID'}, {'limit': 101}, {'cursor': ''}):
            with pytest.raises(ValueError):
                await market.conditional_orders(**kwargs)
        assert len(calls) == 1


async def test_open_conditional_order_blocks_new_buy_without_cancelling_it(live_setup):
    env = live_setup
    calls = []

    async def pending(status, **kwargs):
        calls.append((status, kwargs))
        return {'conditionalOrders': [{'conditionalOrderId': 'external-app-order'}],
                'hasNext': True, 'nextCursor': 'more-external-orders'}

    env.market.conditional_orders = pending
    await env.worker.poll_once()
    assert env.transport.reconciled
    assert env.transport.entry_blockers == ['external_conditional_order']
    assert not env.portfolio.ready
    with pytest.raises(CapabilityUnavailable, match='조건주문'):
        await env.transport.submit_order(FractionalRequest('blocked-buy', 'AAPL', 'BUY', amount=Decimal('20')),
                                         buy_cap=Decimal('20'), eligibility_verified=True)
    assert len(calls) == 1
    assert not env.market.posts


@pytest.mark.parametrize('problem', [None, {}, {'conditionalOrders': {}, 'hasNext': False},
    {'conditionalOrders': [], 'hasNext': 'false'},
    {'conditionalOrders': [{}], 'hasNext': False},
    {'conditionalOrders': [], 'hasNext': True, 'nextCursor': None},
    {'conditionalOrders': [], 'hasNext': False, 'nextCursor': 'unexpected'}])
async def test_malformed_or_failed_conditional_read_is_not_an_empty_account(live_setup, problem):
    env = live_setup

    async def invalid(status, **kwargs):
        if problem is None:
            raise httpx.ReadTimeout('test-only timeout')
        return problem

    env.market.conditional_orders = invalid
    await env.worker.poll_once()
    assert env.transport.reconciled
    assert env.transport.entry_blockers == ['conditional_orders_unverified']
    assert not env.portfolio.ready
    assert not env.market.posts


async def test_empty_pages_must_reach_a_confirmed_end_before_readiness(live_setup):
    env = live_setup
    seen = []

    async def pages(status, *, cursor=None, limit=100):
        seen.append(cursor)
        if cursor is None:
            return {'conditionalOrders': [], 'hasNext': True, 'nextCursor': 'page-2'}
        return {'conditionalOrders': [], 'hasNext': False, 'nextCursor': None}

    env.market.conditional_orders = pages
    await env.worker.poll_once()
    assert seen == [None, 'page-2']
    assert env.transport.entry_blockers == []
    assert env.portfolio.ready


@pytest.mark.parametrize('repeat', [False, True])
async def test_conditional_pagination_is_bounded_and_repeated_cursors_block(live_setup, repeat):
    env = live_setup
    seen = []

    async def endless(status, *, cursor=None, limit=100):
        seen.append(cursor)
        return {'conditionalOrders': [], 'hasNext': True,
                'nextCursor': 'same' if repeat else 'page-' + str(len(seen))}

    env.market.conditional_orders = endless
    await env.worker.poll_once()
    assert len(seen) == (2 if repeat else 5)
    assert env.transport.entry_blockers == ['conditional_orders_unverified']
    assert not env.portfolio.ready


@pytest.mark.parametrize('failure', [False, True])
async def test_confirmed_owned_sell_remains_available_with_conditional_entry_blocker(live_setup, failure):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()

    async def blocked(status, **kwargs):
        if failure:
            raise httpx.ReadTimeout('test-only timeout')
        return {'conditionalOrders': [{'conditionalOrderId': 'external-app-order'}], 'hasNext': False}

    env.market.conditional_orders = blocked
    env.transport._conditional_attempted_at = None
    await env.worker.poll_once()
    assert not env.portfolio.ready and env.transport.reconciled
    env.portfolio.submit_sell_with_quote(sell(), quote(), env.clock())
    await env.worker.poll_once()
    assert env.market.posts[-1][1]['side'] == 'SELL'
    assert env.market.posts[-1][1]['quantity'] == '1'


async def test_cleared_conditional_orders_reenable_only_the_entry_check(live_setup):
    env = live_setup
    original = env.market.conditional_orders

    async def pending(status, **kwargs):
        return {'conditionalOrders': [{'conditionalOrderId': 'external-app-order'}], 'hasNext': False}

    env.market.conditional_orders = pending
    await env.worker.poll_once()
    assert not env.portfolio.ready
    env.market.conditional_orders = original
    env.transport._conditional_attempted_at = None
    await env.worker.poll_once()
    assert env.portfolio.ready and not env.transport.entry_blockers
    assert not env.market.posts


async def test_slow_conditional_check_never_delays_confirmed_owned_sell_and_is_closed(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def slow(status, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    env.market.conditional_orders = slow
    env.transport._conditional_attempted_at = None
    env.transport._conditional_checked_at = None
    try:
        await asyncio.wait_for(env.worker.poll_once(), timeout=1)
        assert entered.is_set()
        assert env.transport.reconciled and not env.portfolio.ready
        env.portfolio.submit_sell_with_quote(sell(), quote(), env.clock())
        await asyncio.wait_for(env.worker.poll_once(), timeout=1)
        assert env.market.posts[-1][1]['side'] == 'SELL'
        assert not stopped.is_set()
    finally:
        await env.transport.close_entry_checks()
    assert stopped.is_set()
    assert env.transport._conditional_task is None


async def test_old_conditional_clear_is_not_reused_after_freshness_limit(live_setup):
    env = live_setup
    await env.worker.poll_once()
    assert env.transport.state['entry_blockers'] == []
    assert env.transport.entry_blockers == []
    env.current[0] += timedelta(seconds=30)
    assert env.transport.entry_blockers == ['conditional_orders_unverified']


@pytest.mark.parametrize('which', ['holdings', 'orders'])
async def test_malformed_empty_general_account_lists_cannot_pass_reconciliation(live_setup, which):
    env = live_setup

    async def invalid(*args):
        return {'items': {}} if which == 'holdings' else {'orders': {}, 'hasNext': False}

    setattr(env.market, which, invalid)
    with pytest.raises(DataQualityError):
        await env.transport.reconcile()
    assert not env.transport.reconciled
    assert not env.market.posts
