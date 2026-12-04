"""실제 COMMIT 경계의 중단과 과거 체결이 쌓인 대사 비용을 검증한다."""
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import json
import sqlite3
from types import SimpleNamespace

import pytest

from sessionquant.live.portfolio import LivePortfolioBroker, broker_id
from sessionquant.portfolio.models import FractionalFill, FractionalOrder, OrderIntent, PortfolioSettings
from test_live_strategy_execution import live_setup, quote, sell, submit_buy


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
