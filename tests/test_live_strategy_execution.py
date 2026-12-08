"""실제 네트워크 없이 실주문 장부·접수·누적 체결의 연결을 검사한다."""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest

from sessionquant.database.repository import Repository
from sessionquant.live.broker import FractionalLiveBroker, FractionalRequest
from sessionquant.live.portfolio import LivePortfolioBroker, LiveOrderWorker, broker_id
from sessionquant.models import Quote
from sessionquant.portfolio.models import OrderIntent, PortfolioSettings


NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)


class FakeExecutionMarket:
    """응답 시나리오만 제공하며 접수만으로 체결이나 보유를 만들지 않는다."""

    def __init__(self, clock):
        self.account_seq = 7
        self.clock = clock
        self.cash = '100'
        self.details = {}
        self.cancel_details = {}
        self.posts = []
        self.gets = []
        self.failure = None
        self.before_post = None
        self.external_positions = {}
        self.limiter = SimpleNamespace(wait=self.wait)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def wait(self):
        pass

    async def access_token(self):
        return 'TEST_TOKEN'

    async def accounts(self):
        return [{'accountSeq': self.account_seq, 'accountType': 'BROKERAGE'}]

    async def transactions_page(self, **kwargs):
        return {'transactions': [], 'hasNext': False, 'nextCursor': None}

    def quantities(self):
        values = {key: Decimal(value) for key, value in self.external_positions.items()}
        for row in self.details.values():
            sign = 1 if row['side'] == 'BUY' else -1
            values[row['symbol']] = values.get(row['symbol'], Decimal(0)) + sign * Decimal(row['execution']['filledQuantity'])
        return {key: value for key, value in values.items() if value}

    async def holdings(self):
        return {'items': [{'symbol': symbol, 'quantity': str(qty), 'marketCountry': 'US', 'currency': 'USD'}
                          for symbol, qty in self.quantities().items()]}

    async def orders(self, status):
        return {'orders': [{'orderId': oid} for oid, row in self.details.items()
                           if row['status'] not in {'FILLED', 'CANCELED', 'REJECTED'}], 'hasNext': False}

    async def conditional_orders(self, status, *, cursor=None, limit=100):
        return {'conditionalOrders': [], 'hasNext': False, 'nextCursor': None}

    async def _get(self, path, **kwargs):
        self.gets.append(path)
        if path == '/api/v1/buying-power':
            return {'currency': 'USD', 'cashBuyingPower': self.cash}
        if path == '/api/v1/sellable-quantity':
            return {'sellableQuantity': str(self.quantities().get(kwargs['params']['symbol'], Decimal(0)))}
        order_id = path.rsplit('/', 1)[1]
        return copy.deepcopy((self.cancel_details if order_id in self.cancel_details else self.details)[order_id])

    def handle(self, request):
        payload = json.loads(request.content)
        if self.before_post:
            self.before_post(request, payload)
        self.posts.append((request.url.path, payload))
        if self.failure == 'timeout':
            raise httpx.ReadTimeout('접수 결과를 확인하지 못한 모의 장애', request=request)
        if self.failure == 'server':
            return httpx.Response(503)
        if self.failure == 'rejected':
            return httpx.Response(422, json={'error': {'code': 'TEST_REJECTED'}})
        if request.url.path.endswith('/cancel'):
            oid = request.url.path.split('/')[-2]
            self.details[oid]['status'] = 'PENDING_CANCEL'
            cancel_id = 'cancel-' + oid
            self.cancel_details[cancel_id] = {
                **copy.deepcopy(self.details[oid]), 'orderId': cancel_id,
                'status': 'PENDING',
                'execution': {'filledQuantity': '0', 'filledAmount': '0', 'averageFilledPrice': None,
                              'commission': None, 'tax': None, 'filledAt': None},
            }
            return httpx.Response(200, json={'result': {'orderId': cancel_id}})
        oid = 'broker-' + str(len(self.details) + 1)
        self.details[oid] = {
            **payload, 'orderId': oid, 'currency': 'USD', 'status': 'PENDING',
            'execution': {'filledQuantity': '0', 'filledAmount': '0', 'averageFilledPrice': None,
                          'commission': None, 'tax': None, 'filledAt': None},
        }
        return httpx.Response(200, json={'result': {'orderId': oid, 'clientOrderId': payload['clientOrderId']}})

    def fill(self, oid, *, qty, price='20', status='FILLED', fee='0.01', tax='0'):
        row = self.details[oid]
        row['status'] = status
        row['execution'] = {
            'filledQuantity': str(qty), 'filledAmount': str(Decimal(qty) * Decimal(price)),
            'averageFilledPrice': str(price), 'commission': fee, 'tax': tax,
            'filledAt': self.clock().isoformat(),
        }


@pytest.fixture
async def live_setup(tmp_path):
    current = [NOW]
    clock = lambda: current[0]
    repo = Repository(tmp_path / 'live-strategy.db', backend='sqlite')
    repo.set_control('trade_control_state', {
        'mode': 'live', 'running': True, 'draining': False, 'armed': True,
        'run_id': 'test-live-run', 'account_seq': 7,
    })
    settings = PortfolioSettings(max_positions=3, preferred_positions=3)
    market = FakeExecutionMarket(clock)
    transport = FractionalLiveBroker(market, repo, armed=True, multi_strategy=True, max_positions=3, clock=clock)
    portfolio = LivePortfolioBroker(settings, repo, 7, clock=clock)
    worker = LiveOrderWorker(portfolio, transport, eligibility_verifier=lambda symbol, now: True, clock=clock)
    yield SimpleNamespace(repo=repo, market=market, transport=transport, portfolio=portfolio,
                          worker=worker, settings=settings, clock=clock, current=current)
    await market.client.aclose()
    repo.close()


def quote(now=NOW, symbol='AAPL', price=20):
    return Quote(symbol, now, now, price, price, 1000, 1000, True, False, 'NASDAQ')


def buy(cid='buy-1', symbol='AAPL', amount='20', now=NOW):
    return OrderIntent(cid, symbol, 'buy', now, Decimal('20'), amount=Decimal(amount),
                       stop_price=Decimal('19.8'), expected_price=Decimal('20'), reference_bid=Decimal('20'),
                       strategy='pullback_simple', reason='confirmed_rebound')


def sell(cid='sell-1', qty='1', now=NOW):
    return OrderIntent(cid, 'AAPL', 'sell', now, Decimal('20'), qty=Decimal(qty),
                       expected_price=Decimal('20'), strategy='pullback_simple', reason='stop_loss')


async def submit_buy(env, cid='buy-1', symbol='AAPL', amount='20'):
    await env.worker.poll_once()
    order = env.portfolio.submit_buy_with_quote(buy(cid, symbol, amount, env.clock()),
                                               quote(env.clock(), symbol), env.clock())
    await env.worker.poll_once()
    return order


async def test_quotes_and_passage_of_time_never_fabricate_acceptance_or_fill(live_setup):
    env = live_setup
    await env.worker.poll_once()
    order = env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    for offset in (1, 2, 30):
        now = NOW + timedelta(seconds=offset)
        env.portfolio.process_quote(quote(now), now)
        env.portfolio.expire_orders(now)
    assert not env.market.posts
    assert not env.portfolio.fills
    assert not env.portfolio.positions
    assert order.filled_qty == 0
    assert order.accepted_at is None


async def test_order_is_durable_before_http_and_acceptance_does_not_book_fill(live_setup):
    env = live_setup
    observed = []
    def before_post(request, payload):
        saved = env.repo.get_control('live_portfolio_v1')
        observed.append(saved)
        assert saved is not None
        assert 'buy-1' in json.dumps(saved)
        raw = env.repo.get_control('fractional_strategy_v1')['orders'][payload['clientOrderId']]
        assert raw['status'] == 'SUBMITTING'
    env.market.before_post = before_post
    order = await submit_buy(env)
    assert observed and len(env.market.posts) == 1
    assert order.status in {'accepted', 'submitted'}
    assert not env.portfolio.positions and not env.portfolio.fills
    assert order.filled_qty == 0
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert env.repo.all('executions') == []


async def test_failed_durable_submission_write_prevents_http_post(live_setup, monkeypatch):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    set_control = env.repo.set_control
    def fail_submission_checkpoint(key, value, *args, **kwargs):
        if key == 'fractional_strategy_v1' and any(
                row.get('status') == 'SUBMITTING' for row in value.get('orders', {}).values()):
            raise RuntimeError('모의 저장 공간 장애')
        return set_control(key, value, *args, **kwargs)
    monkeypatch.setattr(env.repo, 'set_control', fail_submission_checkpoint)
    with pytest.raises(RuntimeError):
        await env.worker.poll_once()
    assert not env.market.posts
    assert env.portfolio.orders['buy-1'].filled_qty == 0
    assert not env.portfolio.positions


async def test_actual_partial_fills_and_fee_corrections_are_not_double_counted(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee=None, tax=None)
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.3')
    assert env.portfolio.orders['buy-1'].filled_notional == Decimal('6')
    count = len(env.repo.all('executions'))
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.3')
    assert len(env.repo.all('executions')) == count
    env.market.fill('broker-1', qty='1', fee='0.02')
    await env.worker.poll_once()
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    assert env.portfolio.orders['buy-1'].filled_notional == Decimal('20')
    assert env.portfolio.orders['buy-1'].fee == Decimal('.02')
    before = (env.portfolio.cash, env.portfolio.realized_pnl)
    env.market.fill('broker-1', qty='1', fee='0.03')
    await env.worker.poll_once()
    assert env.portfolio.orders['buy-1'].fee == Decimal('.03')
    assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    assert env.portfolio.cash == before[0] - Decimal('.01')
    assert sum((Decimal(str(row['qty'])) for row in env.repo.all('executions')), Decimal(0)) == Decimal('1')


async def test_unchanged_order_polls_do_not_rewrite_trade_history(live_setup, monkeypatch):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1', fee='.02')
    await env.worker.poll_once()
    writes = []
    record = env.repo.record
    def track_history(kind, row, *args, **kwargs):
        if kind in {'orders', 'executions', 'reconciliations'}:
            writes.append((kind, row))
        return record(kind, row, *args, **kwargs)
    monkeypatch.setattr(env.repo, 'record', track_history)
    for _ in range(3):
        env.current[0] += timedelta(seconds=2)
        await env.worker.poll_once()
    assert writes == []
    env.market.fill('broker-1', qty='1', fee='.03')
    await env.worker.poll_once()
    assert len([row for kind, row in writes if kind == 'orders']) == 1
    assert len([row for kind, row in writes if kind == 'executions']) == 1
    assert env.portfolio.positions['AAPL'].entry_fee == Decimal('.03')


async def test_pending_order_cancel_is_allowed_after_new_order_cutoff(live_setup):
    env = live_setup
    await submit_buy(env)
    env.current[0] = NOW.replace(hour=20, minute=30)
    env.portfolio.cancel_order('buy-1', env.clock(), reason='session_exit')
    await env.worker.poll_once()
    assert env.portfolio.orders['buy-1'].status == 'cancel_pending'
    assert env.portfolio.reserved_cash >= Decimal('20')
    assert len([path for path, _ in env.market.posts if path.endswith('/cancel')]) == 1


@pytest.mark.parametrize('quote_state', ['missing', 'stale'])
async def test_confirmed_live_sell_intent_does_not_depend_on_quote_feed(live_setup, quote_state):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    if quote_state == 'missing':
        env.portfolio.quotes.clear()
    else:
        env.current[0] += timedelta(seconds=11)
    env.portfolio.submit_order(sell(now=env.clock()), env.clock())
    await env.worker.poll_once()
    assert len(env.market.posts) == 2
    assert env.market.posts[-1][1]['side'] == 'SELL'
    assert env.market.posts[-1][1]['quantity'] == '1'
    assert env.portfolio.orders['sell-1'].filled_qty == 0


@pytest.mark.parametrize('quote_state', ['missing', 'stale'])
async def test_live_buy_still_requires_fresh_quote_at_submission(live_setup, quote_state):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    if quote_state == 'missing':
        env.portfolio.quotes.clear()
    else:
        env.current[0] += timedelta(seconds=11)
    await env.worker.poll_once()
    assert env.market.posts == []
    assert env.portfolio.orders['buy-1'].filled_qty == 0


async def test_quote_independent_live_sell_still_respects_broker_order_deadline(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    env.portfolio.quotes.clear()
    env.current[0] = NOW.replace(hour=20)
    order = env.portfolio.submit_order(sell(now=env.clock()), env.clock())
    await env.worker.poll_once()
    assert len(env.market.posts) == 1
    assert env.portfolio.positions['AAPL'].qty == 1
    assert order.rejection_reason == 'outside_fractional_order_window'


async def test_cancel_ack_keeps_sell_residual_and_late_fill_is_applied(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    env.portfolio.exit_intents['AAPL'] = {'reason': 'stop_loss'}
    env.portfolio.submit_sell_with_quote(sell(), quote(), NOW)
    await env.worker.poll_once()
    env.market.fill('broker-2', qty='.3', status='PARTIAL_FILLED')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.7')
    env.portfolio.cancel_order('sell-1', NOW, reason='operator_cancel')
    await env.worker.poll_once()
    assert env.portfolio.orders['sell-1'].status == 'cancel_pending'
    assert env.portfolio.orders['sell-1'].remaining_qty == Decimal('.7')
    assert env.portfolio.positions['AAPL'].qty == Decimal('.7')
    assert 'AAPL' in env.portfolio.exit_intents
    env.market.fill('broker-2', qty='.4', status='CANCELED')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.6')
    assert env.portfolio.orders['sell-1'].status == 'cancelled'
    assert 'AAPL' in env.portfolio.exit_intents


@pytest.mark.parametrize('cancel_result', ['CANCEL_REJECTED', 'REJECTED', 'missing'])
async def test_cancel_failure_keeps_original_reservation_without_retry(live_setup, cancel_result):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(), quote(), NOW)
    await env.worker.poll_once()
    env.market.fill('broker-2', qty='.3', status='PARTIAL_FILLED')
    await env.worker.poll_once()
    env.portfolio.cancel_order('sell-1', NOW, reason='operator_cancel')
    await env.worker.poll_once()
    if cancel_result == 'missing':
        del env.market.cancel_details['cancel-broker-2']
    else:
        env.market.cancel_details['cancel-broker-2']['status'] = cancel_result
    for _ in range(2):
        await env.worker.poll_once()
    expected = 'cancel_confirmation_unresolved' if cancel_result == 'missing' else 'cancel_confirmation_rejected'
    assert expected in env.portfolio.blockers
    assert env.portfolio.orders['sell-1'].remaining_qty == Decimal('.7')
    assert env.portfolio.orders['sell-1'] in env.portfolio.get_open_orders()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.7')
    assert len([path for path, _ in env.market.posts if path.endswith('/cancel')]) == 1


@pytest.mark.parametrize('failure', ['timeout', 'server'])
async def test_ambiguous_submission_is_not_resent_after_restart(live_setup, failure):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    env.market.failure = failure
    try:
        await env.worker.poll_once()
    except (httpx.HTTPError, RuntimeError):
        pass
    assert len(env.market.posts) == 1
    assert env.portfolio.orders['buy-1'].filled_qty == 0
    assert not env.portfolio.positions
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    transport = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True, max_positions=3, clock=env.clock)
    worker = LiveOrderWorker(restored, transport, eligibility_verifier=lambda symbol, now: True, clock=env.clock)
    for _ in range(2):
        try:
            await worker.poll_once()
        except (httpx.HTTPError, RuntimeError):
            pass
    assert len(env.market.posts) == 1
    assert restored.reserved_cash >= Decimal('20')


async def test_three_pending_buys_reserve_cash_and_block_fourth_symbol(live_setup):
    env = live_setup
    await env.worker.poll_once()
    for number, symbol in enumerate(('AAPL', 'MSFT', 'NVDA'), 1):
        env.portfolio.submit_buy_with_quote(buy(f'buy-{number}', symbol), quote(symbol=symbol), NOW)
    assert len(env.portfolio.get_open_orders()) == 3
    assert env.portfolio.reserved_cash >= Decimal('60')
    assert env.portfolio.get_available_cash() <= Decimal('40')
    order = env.portfolio.submit_buy_with_quote(buy('buy-4', 'AMZN'), quote(symbol='AMZN'), NOW)
    assert order.status == 'rejected'
    assert order.rejection_reason == 'position_limit'
    assert not env.market.posts


async def test_broker_reserved_buying_power_is_not_a_realized_loss(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.cash = '80'
    await env.worker.poll_once()
    assert env.portfolio.equity == Decimal('100')
    assert env.portfolio.day_start_equity == Decimal('100')
    assert not env.portfolio.halted
    assert Decimal('79') < env.portfolio.get_available_cash() <= Decimal('80')
    assert not env.portfolio.positions


async def test_actual_zero_buying_power_cannot_offer_initial_paper_cash(live_setup):
    env = live_setup
    env.market.cash = '0'
    await env.worker.poll_once()
    assert env.portfolio.get_available_cash() == 0
    order = env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    await env.worker.poll_once()
    assert order.status == 'rejected'
    assert not env.market.posts


async def test_restart_after_broker_acceptance_before_local_projection_does_not_resend(live_setup):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    await env.transport.submit_order(
        FractionalRequest(broker_id('buy-1'), 'AAPL', 'BUY', amount='20'),
        buy_cap='20', eligibility_verified=True,
    )
    assert env.portfolio.orders['buy-1'].status == 'submitted'
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    transport = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True,
                                    max_positions=3, clock=env.clock)
    worker = LiveOrderWorker(restored, transport, eligibility_verifier=lambda symbol, now: True, clock=env.clock)
    await worker.poll_once()
    assert len(env.market.posts) == 1
    assert restored.orders['buy-1'].status == 'accepted'
    env.market.fill('broker-1', qty='1')
    await worker.poll_once()
    await worker.poll_once()
    assert len(env.market.posts) == 1
    assert restored.positions['AAPL'].qty == 1
    assert sum((Decimal(str(row['qty'])) for row in env.repo.all('executions')), Decimal(0)) == 1


async def test_engine_data_wait_and_unavailable_quote_do_not_cancel_accepted_order(live_setup):
    from sessionquant.market.universe import UniverseStore
    from sessionquant.session_engine import SessionEngine
    env = live_setup
    await submit_buy(env)
    control = env.repo.get_control('trade_control_state')
    control['data_ready'] = False
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='UNIT_TEST', observed_at=NOW - timedelta(minutes=1))
    engine = SessionEngine(env.repo, universe, strategy='pullback_simple', execution_broker=env.portfolio,
                           control_state=control, quote_entry_guard=lambda symbol, now: False,
                           use_market_filter=False)
    env.current[0] += timedelta(seconds=11)
    engine.tick(env.clock())
    assert env.portfolio.orders['buy-1'].status == 'accepted'
    assert env.portfolio.orders['buy-1'].cancel_requested_at is None
    assert not env.portfolio.cancel_requests
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == 1
    assert len(env.market.posts) == 1
    engine.tick(env.clock())
    stored_order = next(row for row in env.repo.all('orders') if row['client_id'] == 'buy-1')
    assert stored_order['status'] == 'filled'
    assert Decimal(str(env.repo.all('positions')[0]['qty'])) == 1
    assert sum((Decimal(str(row['qty'])) for row in env.repo.all('executions')), Decimal(0)) == 1
    assert env.repo.load_state()['environment'] == 'LIVE_LOCAL'


async def test_reentry_after_flat_uses_new_cost_and_open_time(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(), quote(), NOW)
    await env.worker.poll_once()
    env.market.fill('broker-2', qty='1')
    await env.worker.poll_once()
    assert not env.portfolio.positions
    env.current[0] += timedelta(seconds=10)
    new_intent = OrderIntent('buy-again', 'AAPL', 'buy', env.clock(), Decimal('25'), amount=Decimal('20'),
                            stop_price=Decimal('24.75'), expected_price=Decimal('25'), reference_bid=Decimal('25'),
                            strategy='pullback_simple', reason='new_confirmed_rebound')
    env.portfolio.submit_buy_with_quote(new_intent, quote(env.clock(), price=25), env.clock())
    await env.worker.poll_once()
    env.market.fill('broker-3', qty='.8', price='25')
    await env.worker.poll_once()
    position = env.portfolio.positions['AAPL']
    assert position.qty == Decimal('.8')
    assert position.avg_price == Decimal('25')
    assert position.opened_at >= env.clock()
    assert Decimal(str(env.repo.all('positions')[0]['avg_price'])) == Decimal('25')


@pytest.mark.parametrize('sold', ['.4', '1'])
async def test_late_buy_fee_after_sell_adjusts_cost_without_resurrecting_position(live_setup, sold):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1', fee=None)
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(qty=sold), quote(), NOW)
    await env.worker.poll_once()
    env.market.fill('broker-2', qty=sold)
    await env.worker.poll_once()
    before_cash, before_pnl = env.portfolio.cash, env.portfolio.realized_pnl
    before_sale = next(fill.realized_pnl for fill in env.portfolio.fills if fill.client_id == 'sell-1')
    count = len(env.repo.all('executions'))
    env.market.fill('broker-1', qty='1', fee='.02')
    await env.worker.poll_once()
    await env.worker.poll_once()
    assert env.portfolio.cash == before_cash - Decimal('.02')
    assert env.portfolio.realized_pnl == before_pnl - Decimal('.02') * Decimal(sold)
    assert len(env.repo.all('executions')) == count
    sale = next(fill for fill in env.portfolio.fills if fill.client_id == 'sell-1')
    assert sale.realized_pnl == before_sale - Decimal('.02') * Decimal(sold)
    stored_sale = next(row for row in env.repo.all('executions') if row['client_id'] == 'sell-1')
    assert Decimal(str(stored_sale['realized_pnl'])) == sale.realized_pnl
    if sold == '1':
        assert 'AAPL' not in env.portfolio.positions
    else:
        position = env.portfolio.positions['AAPL']
        assert position.qty == Decimal('.6')
        assert position.entry_fee == Decimal('.012')


async def test_late_buy_quantity_and_fee_reallocate_prior_sale_after_restart(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.4', status='PARTIAL_FILLED', fee='.01')
    await env.worker.poll_once()
    env.portfolio.cancel_order('buy-1', NOW, reason='operator_cancel')
    await env.worker.poll_once()
    env.market.fill('broker-1', qty='.4', status='CANCELED', fee='.01')
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(qty='.2'), quote(), NOW)
    await env.worker.poll_once()
    env.market.fill('broker-2', qty='.2', price='21', fee='.005')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.2')
    assert env.portfolio.positions['AAPL'].entry_fee == Decimal('.005')
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    transport = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True,
                                    max_positions=3, clock=env.clock)
    worker = LiveOrderWorker(restored, transport, eligibility_verifier=lambda symbol, now: True, clock=env.clock)
    # 이미 접수했던 매수의 늦은 누적 체결·수수료만 반영하며 새 매수 요청을 보내지 않는다.
    env.market.fill('broker-1', qty='1', status='CANCELED', fee='.03')
    await worker.poll_once()
    await worker.poll_once()
    assert len(env.market.posts) == 3
    assert restored.positions['AAPL'].qty == Decimal('.8')
    assert restored.positions['AAPL'].entry_fee == Decimal('.024')
    assert restored.cash == Decimal('84.165')
    assert restored.realized_pnl == Decimal('.189')
    sale = next(fill for fill in restored.fills if fill.client_id == 'sell-1')
    assert sale.realized_pnl == Decimal('.189')
    fills = env.repo.all('executions')
    assert sum((Decimal(str(row['qty'])) for row in fills if row['side'] == 'buy'), Decimal(0)) == 1
    assert sum((Decimal(str(row['qty'])) for row in fills if row['side'] == 'sell'), Decimal(0)) == Decimal('.2')
    before = (restored.cash, restored.realized_pnl, restored.positions['AAPL'].entry_fee, len(fills))
    await worker.poll_once()
    assert (restored.cash, restored.realized_pnl, restored.positions['AAPL'].entry_fee,
            len(env.repo.all('executions'))) == before


async def test_unarmed_transport_never_posts_even_with_queued_intent(live_setup):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
    env.transport.armed = False
    try:
        await env.worker.poll_once()
    except RuntimeError:
        pass
    assert not env.market.posts
    assert not env.portfolio.positions


async def test_execution_worker_progresses_while_unrelated_market_task_waits(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    market_released = asyncio.Event()
    worker_stopped = asyncio.Event()
    env.worker.persist_callback = lambda now: worker_stopped.set()
    market_task = asyncio.create_task(market_released.wait())
    try:
        await asyncio.wait_for(env.worker.run(worker_stopped), timeout=2)
        assert not market_task.done()
        assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    finally:
        market_released.set()
        await market_task


async def test_new_order_wakes_worker_without_waiting_for_poll_interval(live_setup):
    env = live_setup
    await env.worker.poll_once()
    env.worker.poll_seconds = 60
    waiting = asyncio.Event()
    submitted = asyncio.Event()
    stopped = asyncio.Event()
    env.worker.persist_callback = lambda now: waiting.set()
    env.market.before_post = lambda request, payload: submitted.set()
    task = asyncio.create_task(env.worker.run(stopped))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1)
        env.portfolio.submit_buy_with_quote(buy(), quote(), NOW)
        await asyncio.wait_for(submitted.wait(), timeout=1)
        assert len(env.market.posts) == 1
        assert env.portfolio.orders['buy-1'].filled_qty == 0
    finally:
        stopped.set()
        await asyncio.wait_for(task, timeout=1)
