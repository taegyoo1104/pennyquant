"""실제 COMMIT 경계의 중단과 과거 체결이 쌓인 대사 비용을 검증한다."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sessionquant.live.portfolio import LivePortfolioBroker, broker_id
from sessionquant.portfolio.models import FractionalFill, FractionalOrder, OrderIntent, PortfolioSettings
from test_live_strategy_execution import buy, live_setup, quote, sell, submit_buy


def live_engine(env, *, restore=False):
    from sessionquant.market.universe import UniverseStore
    from sessionquant.session_engine import SessionEngine
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='UNIT_TEST', observed_at=env.clock() - timedelta(minutes=1))
    return SessionEngine(env.repo, universe, strategy='pullback_simple', settings=env.settings,
        execution_broker=env.portfolio, restore=restore, use_market_filter=False,
        control_state=env.repo.get_control('trade_control_state'))


@pytest.mark.asyncio
async def test_idle_engine_worker_keeps_clock_durable_without_rewriting_portfolio(live_setup, monkeypatch):
    env = live_setup
    engine = live_engine(env)
    env.worker.persist_callback = engine.tick
    await env.worker.poll_once()
    saved = env.repo.get_control('live_portfolio_v1')
    portfolio_writes = []
    set_control = env.repo.set_control

    def tracked(name, value):
        if name == 'live_portfolio_v1':
            portfolio_writes.append(value)
        return set_control(name, value)

    monkeypatch.setattr(env.repo, 'set_control', tracked)
    for _ in range(40):
        env.current[0] += timedelta(seconds=2)
        await env.worker.poll_once()

    assert portfolio_writes == []
    assert env.repo.get_control('live_portfolio_v1') == saved
    status = env.repo.get_control('live_execution_status')
    # The worker saves the preceding engine tick before running its next callback.
    durable_clock = env.clock() - timedelta(seconds=2)
    assert status['last_event_at'] == durable_clock.isoformat()
    assert status['checked_at'] == env.clock().isoformat()
    assert env.portfolio.last_event_at == env.clock()
    assert not env.market.posts

    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.last_event_at == durable_clock
    assert not restored.ready and not restored.armed
    past = durable_clock - timedelta(microseconds=1)
    with pytest.raises(ValueError, match='과거'):
        restored.submit_order(buy(now=past), past)
    recovered_engine = live_engine(env, restore=True)
    assert recovered_engine.broker.last_event_at == durable_clock
    assert recovered_engine.last_decision_at == durable_clock
    with pytest.raises(ValueError, match='과거'):
        recovered_engine.tick(past)


@pytest.mark.asyncio
async def test_financial_transitions_stay_durable_after_clock_only_polls(live_setup):
    env = live_setup
    engine = live_engine(env)
    env.worker.persist_callback = engine.tick
    for _ in range(3):
        await env.worker.poll_once()
        env.current[0] += timedelta(seconds=2)

    def before_post(request, payload):
        if not request.url.path.endswith('/cancel'):
            state = env.repo.get_control('live_portfolio_v1')
            assert state['orders']['buy-1']['status'] == 'submitted'
            assert env.repo.get_control('fractional_strategy_v1')['orders'][
                payload['clientOrderId']]['status'] == 'SUBMITTING'

    env.market.before_post = before_post
    await submit_buy(env)
    env.current[0] += timedelta(seconds=2)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee=None, tax=None)
    await env.worker.poll_once()
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.positions['AAPL'].qty == Decimal('.3')
    assert restored.cash == Decimal('94')
    assert len(restored.fills) == 1

    env.current[0] += timedelta(seconds=2)
    env.market.fill('broker-1', qty='.3', status='PARTIAL_FILLED', fee='.02')
    await env.worker.poll_once()
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.cash == Decimal('93.98')
    assert restored.orders['buy-1'].fee == Decimal('.02')
    assert len(restored.fills) == 1

    env.portfolio.cancel_order('buy-1', env.clock())
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.orders['buy-1'].status == 'cancel_pending'
    assert restored.cancel_requests == {'buy-1'}
    env.portfolio.exit_intents['AAPL'] = {'reason': 'operator_stop_all',
        'opened_at': env.portfolio.positions['AAPL'].opened_at.isoformat(),
        'requested_at': env.clock().isoformat(), 'attempt': 0}
    env.portfolio.process_quote(quote(env.clock(), price=10), env.clock())
    assert env.portfolio.halted
    await env.worker.poll_once()
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.halted
    assert restored.exit_intents['AAPL']['reason'] == 'operator_stop_all'
    assert restored.session_date == env.portfolio.session_date
    assert restored.day_start_equity == env.portfolio.day_start_equity
    assert restored.lots == env.portfolio.lots


@pytest.mark.asyncio
@pytest.mark.parametrize('status_kind', ['legacy', 'older', 'engine_only'])
async def test_clock_restore_accepts_legacy_and_never_regresses(live_setup, status_kind):
    env = live_setup
    env.portfolio.expire_orders(env.clock())
    await env.worker.poll_once()
    state = env.repo.get_control('live_portfolio_v1')
    status = env.repo.get_control('live_execution_status')
    if status_kind == 'legacy':
        status.pop('last_event_at')
    elif status_kind == 'older':
        status['last_event_at'] = (env.clock() - timedelta(seconds=2)).isoformat()
    else:
        env.repo.db.execute("DELETE FROM controls WHERE name='live_portfolio_v1'")
        env.repo.db.commit()
        state['last_event_at'] = (env.clock() - timedelta(seconds=2)).isoformat()
    env.repo.set_control('live_execution_status', status)
    restored = LivePortfolioBroker.from_state(state, env.settings, env.repo, 7, clock=env.clock)
    assert restored.last_event_at == env.clock()
    assert not restored.ready and not restored.armed


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [
    ('account_seq', 8), ('account_seq', True), ('execution_mode', 'paper'),
    ('last_event_at', 'invalid'), ('last_event_at', '2026-12-03T16:00:00'),
])
async def test_clock_restore_rejects_invalid_or_mismatched_watermark(live_setup, field, value):
    env = live_setup
    await env.worker.poll_once()
    status = env.repo.get_control('live_execution_status')
    env.repo.set_control('live_execution_status', {**status, field: value})
    with pytest.raises(ValueError):
        LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [[], False, 0, ''])
async def test_clock_restore_rejects_malformed_status(live_setup, status):
    env = live_setup
    await env.worker.poll_once()
    env.repo.set_control('live_execution_status', status)
    with pytest.raises(ValueError):
        LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)


class FailPortfolioCommit:
    """SQL 실행은 성공한 뒤 가장 바깥 포트폴리오 COMMIT만 한 번 실패한다."""
    def __init__(self, connection, *, committed):
        self.connection = connection
        self.committed = committed
        self.fired = False

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        row = self.connection.execute(
            "SELECT payload FROM controls WHERE name='live_portfolio_v1'").fetchone()
        state = json.loads(row[0]) if row else {}
        if not self.fired and state.get('orders', {}).get('buy-1', {}).get('filled_qty') == '1':
            self.fired = True
            if self.committed:
                self.connection.commit()
            raise sqlite3.OperationalError('simulated outer commit uncertainty')
        return self.connection.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_outer_fill_commit_failure_stops_without_retry_or_rearm(live_setup, committed):
    env = live_setup
    await submit_buy(env)
    before = env.portfolio.to_state()
    env.market.fill('broker-1', qty='1')
    env.repo.db = FailPortfolioCommit(env.repo.db, committed=committed)

    with pytest.raises(sqlite3.OperationalError, match='outer commit'):
        await env.worker.poll_once()

    assert env.repo.db.fired
    assert env.portfolio.failed and not env.portfolio.armed and not env.portfolio.ready
    assert env.portfolio.to_state() == before
    saved = env.repo.get_control('live_portfolio_v1')
    assert saved['orders']['buy-1']['filled_qty'] == ('1' if committed else '0')
    assert len(env.repo.all('executions')) == (1 if committed else 0)
    calls = (len(env.market.posts), len(env.market.gets))
    with pytest.raises(RuntimeError):
        await env.worker.poll_once()
    assert (len(env.market.posts), len(env.market.gets)) == calls
    assert not env.portfolio.armed and not env.portfolio.ready

    # 재시작은 영속 원장과 누적 체결을 다시 맞추며 어느 COMMIT 결과도 중복 적용하지 않는다.
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    restored.apply_confirmed(env.transport, env.clock())
    assert restored.positions['AAPL'].qty == 1
    assert restored.cash == Decimal('79.99')
    assert len(env.repo.all('executions')) == 1


class MemoryRepository:
    def get_control(self, *args):
        return None

    def transaction(self):
        return nullcontext()

    def set_control(self, *args):
        pass

    def record(self, *args):
        pass

    def replace_positions(self, *args):
        pass


class CountedFills(list):
    iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


@pytest.mark.parametrize('count', [10, 500])
def test_unchanged_history_uses_bounded_full_fill_scans(count):
    now = datetime(2026, 12, 3, 16, tzinfo=timezone.utc)
    portfolio = LivePortfolioBroker(PortfolioSettings(), MemoryRepository(), 7, clock=lambda: now)
    adapter = SimpleNamespace(orders={})
    for index in range(count):
        buy_id, sell_id = f'buy-{index}', f'sell-{index}'
        for cid, side in ((buy_id, 'buy'), (sell_id, 'sell')):
            intent = OrderIntent(cid, 'AAPL', side, now, Decimal(20),
                amount=Decimal(20) if side == 'buy' else None,
                qty=Decimal(1) if side == 'sell' else None,
                stop_price=Decimal(19) if side == 'buy' else None)
            portfolio.orders[cid] = FractionalOrder(intent, status='filled', filled_qty=Decimal(1),
                filled_notional=Decimal(20), fee=Decimal('.01'), fill_model_version='toss_actual_v1')
            portfolio.fills.append(FractionalFill(cid, cid, 'AAPL', side, Decimal(1), Decimal(20),
                Decimal('.01'), now, fill_model_version='toss_actual_v1', execution_mode='live'))
            adapter.orders[broker_id(cid)] = {'filled_quantity': '1', 'filled_amount': '20',
                'commission': '.01', 'tax': '0', 'status': 'FILLED', 'filled_at': now.isoformat()}
        portfolio.lots[buy_id] = {'total': Decimal(1), 'remaining': Decimal(0), 'fee': Decimal(0)}
        portfolio.lot_sales[buy_id] = {sell_id: {'qty': Decimal(1), 'fee': Decimal('.01')}}
    portfolio.apply_confirmed(adapter, now)
    portfolio.fills = CountedFills(portfolio.fills)
    before = portfolio.to_state()
    portfolio.fills.iterations = 0
    portfolio.apply_confirmed(adapter, now)
    assert portfolio.fills.iterations <= 4
    assert portfolio.to_state() == before


@pytest.mark.asyncio
async def test_late_quantity_reallocates_unchanged_cumulative_buy_fee(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='.4', status='PARTIAL_FILLED', fee='.01')
    await env.worker.poll_once()
    env.portfolio.cancel_order('buy-1', env.clock())
    await env.worker.poll_once()
    env.market.fill('broker-1', qty='.4', status='CANCELED', fee='.01')
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(qty='.2'), quote(), env.clock())
    await env.worker.poll_once()
    env.market.fill('broker-2', qty='.2', price='21', fee='.005')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].entry_fee == Decimal('.005')
    before_pnl = env.portfolio.realized_pnl
    env.market.fill('broker-1', qty='1', status='CANCELED', fee='.01')
    await env.worker.poll_once()
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('.8')
    assert env.portfolio.positions['AAPL'].entry_fee == Decimal('.008')
    assert env.portfolio.realized_pnl == before_pnl + Decimal('.003')


@pytest.mark.asyncio
async def test_confirmed_cancel_time_and_history_stay_fixed_across_polls_and_restart(live_setup, monkeypatch):
    from datetime import timedelta
    env = live_setup
    await submit_buy(env)
    env.portfolio.cancel_order('buy-1', env.clock())
    await env.worker.poll_once()
    env.market.details['broker-1']['status'] = 'CANCELED'
    await env.worker.poll_once()
    cancelled_at = env.portfolio.orders['buy-1'].cancel_effective_at
    writes = []
    record = env.repo.record
    def tracked(kind, row):
        if kind in {'orders', 'executions'}:
            writes.append((kind, row))
        return record(kind, row)
    monkeypatch.setattr(env.repo, 'record', tracked)
    for _ in range(3):
        env.current[0] += timedelta(seconds=2)
        await env.worker.poll_once()
    assert writes == []
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    restored.apply_confirmed(env.transport, env.clock())
    assert restored.orders['buy-1'].cancel_effective_at == cancelled_at
    assert env.repo.get_record('orders', 'buy-1')['cancel_effective_at'] == cancelled_at.isoformat()
