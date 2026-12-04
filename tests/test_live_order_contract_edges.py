"""실계좌 없이 주문 API의 취소 경합과 숫자 직렬화 계약을 검증한다."""
from decimal import Decimal
import json
import re

import httpx
import pytest

from sessionquant.collectors.common import DataQualityError
from sessionquant.live.broker import FractionalLiveBroker, FractionalRequest
from sessionquant.live.portfolio import LiveOrderWorker, LivePortfolioBroker, broker_id

from test_live_strategy_execution import live_setup, quote, sell, submit_buy


async def install_cancel_response(env, response_for_order):
    """취소 POST만 바꾸고 나머지는 기존 모의 거래소를 사용한다."""
    await env.market.client.aclose()

    def handle(request):
        if not request.url.path.endswith('/cancel'):
            return env.market.handle(request)
        env.market.posts.append((request.url.path, json.loads(request.content)))
        return response_for_order(request.url.path.split('/')[-2])

    env.market.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))


async def request_cancel(env, cid):
    env.portfolio.cancel_order(cid, env.clock(), reason='operator_cancel')
    try:
        await env.worker.poll_once()
    except httpx.HTTPStatusError as exc:
        # 응답 시점에 409를 전달해도 후속 원주문 상세 조회로 경합을 해결해야 한다.
        assert exc.response.status_code == 409


def cancel_posts(env):
    return [path for path, _ in env.market.posts if path.endswith('/cancel')]


def restore_worker(env):
    env.transport = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True,
                                        max_positions=3, clock=env.clock)
    env.portfolio = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    env.worker = LiveOrderWorker(env.portfolio, env.transport,
                                eligibility_verifier=lambda symbol, now: True, clock=env.clock)


@pytest.mark.parametrize('error_code,terminal_status,quantity', [
    ('already-filled', 'FILLED', '1'),
    ('already-canceled', 'CANCELED', '0'),
])
async def test_terminal_cancel_race_recovers_after_confirmed_order_and_holdings(
        live_setup, error_code, terminal_status, quantity):
    env = live_setup
    await submit_buy(env)

    def race(oid):
        if quantity != '0':
            env.market.fill(oid, qty=quantity, status=terminal_status)
        else:
            env.market.details[oid]['status'] = terminal_status
        return httpx.Response(409, json={'error': {'code': error_code}})

    await install_cancel_response(env, race)
    await request_cancel(env, 'buy-1')
    for _ in range(2):
        await env.worker.poll_once()
        assert env.transport.orders[broker_id('buy-1')]['status'] == terminal_status
        assert env.transport.reconciled and env.portfolio.ready
        assert 'unknown_cancel' not in env.transport.state['halt_reasons']
    assert len(cancel_posts(env)) == 1
    assert 'buy-1' not in env.portfolio.cancel_requests
    if quantity != '0':
        assert env.portfolio.positions['AAPL'].qty == Decimal(quantity)
        env.portfolio.submit_sell_with_quote(sell(), quote(), env.clock())
        await env.worker.poll_once()
        assert env.market.posts[-1][1]['side'] == 'SELL'
    else:
        assert not env.portfolio.positions
        assert env.portfolio.reserved_cash == 0


async def test_resolved_cancel_does_not_clear_another_orders_unknown_cancel(live_setup):
    env = live_setup
    await submit_buy(env, 'buy-1', 'AAPL')
    await submit_buy(env, 'buy-2', 'MSFT')

    def response(oid):
        code = 'already-processing'
        if oid == 'broker-1':
            env.market.details[oid]['status'] = 'CANCELED'
            code = 'already-canceled'
        return httpx.Response(409, json={'error': {'code': code}})

    await install_cancel_response(env, response)
    await request_cancel(env, 'buy-1')
    await env.worker.poll_once()
    assert env.transport.reconciled
    await request_cancel(env, 'buy-2')
    for _ in range(2):
        await env.worker.poll_once()
        assert env.transport.orders[broker_id('buy-1')]['status'] == 'CANCELED'
        assert env.transport.orders[broker_id('buy-2')]['status'] == 'PENDING'
        assert 'unknown_cancel' in env.transport.state['halt_reasons']
        assert not env.transport.reconciled and not env.portfolio.ready
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert cancel_posts(env) == ['/api/v1/orders/broker-1/cancel', '/api/v1/orders/broker-2/cancel']


async def test_cancel_processing_conflict_stays_unresolved_without_resend(live_setup):
    env = live_setup
    await submit_buy(env)
    await install_cancel_response(env, lambda oid: httpx.Response(
        409, json={'error': {'code': 'already-processing'}}))
    await request_cancel(env, 'buy-1')
    for _ in range(2):
        await env.worker.poll_once()
        await env.transport.cancel_order(broker_id('buy-1'))
        assert 'unknown_cancel' in env.transport.state['halt_reasons']
        assert not env.transport.reconciled and not env.portfolio.ready
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert env.transport.orders[broker_id('buy-1')]['status'] == 'PENDING'
    assert len(cancel_posts(env)) == 1


async def test_cancel_acknowledgement_cannot_reuse_original_order_id(live_setup):
    env = live_setup
    await submit_buy(env)
    await install_cancel_response(env, lambda oid: httpx.Response(
        200, json={'result': {'orderId': oid}}))
    env.portfolio.cancel_order('buy-1', env.clock(), reason='operator_cancel')
    with pytest.raises((ValueError, DataQualityError)):
        await env.worker.poll_once()
    item = env.transport.orders[broker_id('buy-1')]
    assert item['cancel_requested'] is True
    assert not item.get('cancel_id')
    for _ in range(2):
        await env.worker.poll_once()
        assert 'unknown_cancel' in env.transport.state['halt_reasons']
        assert not env.transport.reconciled and not env.portfolio.ready
    assert item['status'] == 'PENDING'
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert len(cancel_posts(env)) == 1


async def test_terminal_cancel_stays_blocked_until_holdings_match_after_restart(live_setup):
    env = live_setup
    await submit_buy(env)

    def race(oid):
        env.market.fill(oid, qty='1')
        return httpx.Response(409, json={'error': {'code': 'already-filled'}})

    await install_cancel_response(env, race)
    await request_cancel(env, 'buy-1')
    original_holdings = env.market.holdings

    async def holdings_before_fill():
        return {'items': []}

    env.market.holdings = holdings_before_fill
    await env.worker.poll_once()
    item = env.transport.orders[broker_id('buy-1')]
    assert item['status'] == 'FILLED'
    assert not item.get('cancel_resolved')
    assert {'unknown_cancel', 'holdings_mismatch'} <= set(env.transport.state['halt_reasons'])
    assert not env.transport.reconciled and not env.portfolio.ready

    restore_worker(env)
    env.market.holdings = original_holdings
    await env.worker.poll_once()
    assert env.transport.reconciled and env.portfolio.ready
    assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    assert not env.transport.state['halt_reasons']
    assert len(cancel_posts(env)) == 1


@pytest.mark.parametrize('legacy_state', [False, True])
async def test_restart_keeps_shared_cancel_issue_until_both_original_orders_finish(live_setup, legacy_state):
    env = live_setup
    await submit_buy(env, 'buy-1', 'AAPL')
    await submit_buy(env, 'buy-2', 'MSFT')
    await request_cancel(env, 'buy-1')
    await request_cancel(env, 'buy-2')
    env.market.cancel_details.clear()
    await env.worker.poll_once()
    assert 'cancel_confirmation_unresolved' in env.transport.state['halt_reasons']
    if legacy_state:
        state = env.repo.get_control(env.transport.state_key)
        for item in state['orders'].values():
            item.pop('cancel_issue', None)
        env.repo.set_control(env.transport.state_key, state)

    restore_worker(env)
    env.market.details['broker-1']['status'] = 'CANCELED'
    for _ in range(2):
        await env.worker.poll_once()
        assert env.portfolio.orders['buy-1'].status == 'cancelled'
        assert env.portfolio.orders['buy-2'].status == 'cancel_pending'
        assert 'cancel_confirmation_unresolved' in env.transport.state['halt_reasons']
        assert not env.transport.reconciled and not env.portfolio.ready
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert len(cancel_posts(env)) == 2

    env.market.details['broker-2']['status'] = 'CANCELED'
    await env.worker.poll_once()
    assert env.transport.reconciled and env.portfolio.ready
    assert not env.transport.state['halt_reasons']
    assert env.portfolio.reserved_cash == 0
    restore_worker(env)
    await env.worker.poll_once()
    assert env.transport.reconciled and env.portfolio.ready
    assert not env.transport.state['halt_reasons']
    assert len(cancel_posts(env)) == 2


@pytest.mark.parametrize('cancel_results', [
    ('missing', 'CANCEL_REJECTED'),
    ('CANCEL_REJECTED', 'missing'),
])
async def test_changed_cancel_failure_category_does_not_leave_orphaned_halt(live_setup, cancel_results):
    env = live_setup
    await submit_buy(env)
    await request_cancel(env, 'buy-1')
    cancel_id = env.transport.orders[broker_id('buy-1')]['cancel_id']
    detail = env.market.cancel_details[cancel_id]
    for result in cancel_results:
        if result == 'missing':
            env.market.cancel_details.pop(cancel_id, None)
        else:
            env.market.cancel_details[cancel_id] = {**detail, 'status': result}
        await env.worker.poll_once()
        assert not env.transport.reconciled and not env.portfolio.ready
        assert env.portfolio.reserved_cash >= Decimal('20')

    restore_worker(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    assert env.transport.reconciled and env.portfolio.ready
    assert not env.transport.state['halt_reasons']
    assert len(cancel_posts(env)) == 1


@pytest.mark.parametrize('side,field,value,max_scale', [
    ('BUY', 'orderAmount', '2E+1', 2),
    ('SELL', 'quantity', '1E+1', 6),
    ('SELL', 'quantity', '0.1000000', 6),
    ('SELL', 'quantity', '0.0000010', 6),
])
def test_valid_decimal_values_use_fixed_point_wire_format(side, field, value, max_scale):
    name = 'amount' if side == 'BUY' else 'quantity'
    request = FractionalRequest('format-test', 'AAPL', side, **{name: Decimal(value)})
    wire = request.payload()[field]
    assert re.fullmatch(r'\d+(\.\d+)?', wire)
    assert Decimal(wire) == Decimal(value)
    assert len(wire) <= 30
    assert len(wire.partition('.')[2]) <= max_scale
