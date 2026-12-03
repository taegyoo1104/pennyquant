"""실계좌 전략 연결·수수료 갱신·전송 직전 차단을 가짜 계좌로 검증한다."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.database.repository import Repository
from sessionquant.live import strategy_session as session
from sessionquant.live.broker import FractionalLiveBroker
from sessionquant.live.portfolio import LivePortfolioBroker
from sessionquant.market.universe import UniverseStore
from sessionquant.portfolio.models import PortfolioSettings
from sessionquant.session_engine import SessionEngine

from test_live_strategy_execution import FakeExecutionMarket, NOW, buy, quote, sell


class CommissionMarket(FakeExecutionMarket):
    def __init__(self, clock):
        super().__init__(clock)
        self.commission_calls = []
        self.commission_rate = '.0025'
        self.commission_unavailable = False

    async def _get(self, path, **kwargs):
        if path == '/api/v1/commissions':
            self.commission_calls.append((self.clock(), kwargs))
            if self.commission_unavailable:
                raise TimeoutError('계좌 수수료 조회 모의 장애')
            return [{'marketCountry': 'US', 'commissionRate': self.commission_rate,
                     'startDate': None, 'endDate': None}]
        return await super()._get(path, **kwargs)


@pytest.fixture
async def session_env(tmp_path, monkeypatch):
    current = [NOW]
    clock = lambda: current[0]
    repo = Repository(tmp_path / 'session-live.db', backend='sqlite')
    control = {'mode': 'live', 'running': True, 'draining': False, 'armed': True,
               'run_id': 'session-test', 'account_seq': 7, 'data_ready': True}
    repo.set_control('trade_control_state', control)
    portfolio = LivePortfolioBroker(PortfolioSettings(max_positions=3, preferred_positions=3),
                                    repo, 7, clock=clock)
    universe = UniverseStore()
    universe.refresh(['AAPL', 'MSFT'], source='UNIT_TEST', observed_at=NOW - timedelta(minutes=1))
    engine = SessionEngine(repo, universe, strategy='pullback_simple', execution_broker=portfolio,
                           control_state=control, quote_entry_guard=lambda symbol, now: True,
                           use_market_filter=False)
    market = CommissionMarket(clock)
    config = SimpleNamespace(order_poll_seconds=2, verify_entry=lambda *args, **kwargs: True)
    activation = SimpleNamespace(account_seq=7, config=config, eligibility_verifier=lambda *args: True)
    monkeypatch.setattr(session, 'FractionalLiveBroker',
                        lambda *args, **kwargs: FractionalLiveBroker(*args, **kwargs, clock=clock))
    yield SimpleNamespace(repo=repo, portfolio=portfolio, engine=engine, market=market,
                          config=config, activation=activation, clock=clock, current=current)
    await market.client.aclose()
    repo.close()


def update_quote(env, symbol='AAPL'):
    value = quote(env.clock(), symbol)
    env.engine.market.quotes[symbol] = value
    env.portfolio.quotes[symbol] = value
    return value


async def test_prepare_execution_uses_account_fee_for_all_risk_calculators_without_post(session_env):
    env = session_env
    worker = await session.prepare_execution(env.engine, env.market, env.activation)
    assert worker.portfolio is env.portfolio
    assert env.portfolio.ready and env.portfolio.armed
    for settings in (env.portfolio.settings, env.engine.manager.settings,
                     env.engine.exit_manager.manager.settings):
        assert settings.commission_rate == Decimal('.0025')
        assert settings.commission_free_notional == 0
        assert settings.fees('buy', Decimal('20')) == Decimal('.05')
    assert env.engine.live_entry_check('AAPL', NOW)
    assert env.market.commission_calls == [(NOW, {'account': True})]
    assert env.repo.get_control('live_commission_check')['status'] == 'CONFIRMED_ESTIMATE'
    assert not env.market.posts
    assert not env.repo.all('executions')


async def test_fee_failure_blocks_new_entry_but_confirms_pending_fill_and_allows_sell(session_env):
    env = session_env
    worker = await session.prepare_execution(env.engine, env.market, env.activation)
    env.portfolio.submit_buy_with_quote(buy(), update_quote(env), env.clock())
    await worker.poll_once()
    assert len(env.market.posts) == 1
    env.current[0] += timedelta(seconds=301)
    env.market.commission_unavailable = True
    env.market.fill('broker-1', qty='1', fee='.05')
    await worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == 1
    assert env.portfolio.orders['buy-1'].status == 'filled'
    assert not env.engine.live_entry_check('MSFT', env.clock())
    assert env.repo.get_control('live_commission_check')['new_buys_allowed'] is False
    env.portfolio.submit_buy_with_quote(buy('new-buy', 'MSFT', now=env.clock()),
                                         update_quote(env, 'MSFT'), env.clock())
    await worker.poll_once()
    assert len(env.market.posts) == 1
    env.portfolio.submit_sell_with_quote(sell(now=env.clock()), update_quote(env), env.clock())
    await worker.poll_once()
    assert env.market.posts[-1][1]['side'] == 'SELL'
    assert len(env.market.posts) == 2
    env.market.fill('broker-2', qty='1', fee='.05')
    await worker.poll_once()
    assert 'AAPL' not in env.portfolio.positions
    assert env.portfolio.orders['sell-1'].status == 'filled'


async def test_initial_fee_failure_does_not_use_paper_fee_or_send_queued_buy(session_env):
    env = session_env
    env.market.commission_unavailable = True
    worker = await session.prepare_execution(env.engine, env.market, env.activation)
    assert not env.engine.live_entry_check('AAPL', env.clock())
    env.portfolio.submit_buy_with_quote(buy(), update_quote(env), env.clock())
    await worker.poll_once()
    assert not env.market.posts
    assert not env.portfolio.positions


async def test_fee_refresh_limits_success_and_failure_requests_and_expires_old_estimate(session_env):
    env = session_env
    gate = session.CommissionGate(env.engine, env.market)
    await gate.refresh(NOW)
    for seconds in (1, 30, 60, 299):
        env.current[0] = NOW + timedelta(seconds=seconds)
        await gate.refresh(env.clock())
        assert gate.permits(env.clock())
    assert len(env.market.commission_calls) == 1
    env.current[0] = NOW + timedelta(seconds=300)
    assert not gate.permits(env.clock())
    env.market.commission_unavailable = True
    await gate.refresh(env.clock())
    assert not gate.permits(env.clock())
    for seconds in (301, 315, 359):
        env.current[0] = NOW + timedelta(seconds=seconds)
        await gate.refresh(env.clock())
    assert len(env.market.commission_calls) == 2
    env.current[0] = NOW + timedelta(seconds=360)
    env.market.commission_unavailable = False
    env.market.commission_rate = '.001'
    await gate.refresh(env.clock())
    assert gate.permits(env.clock())
    assert len(env.market.commission_calls) == 3
    assert env.portfolio.settings.commission_rate == Decimal('.001')


async def test_kst_date_change_requires_new_fee_even_one_second_after_confirmation(session_env):
    env = session_env
    gate = session.CommissionGate(env.engine, env.market)
    env.current[0] = NOW.replace(hour=14, minute=59, second=59)
    await gate.refresh(env.clock())
    assert gate.permits(env.clock())
    env.current[0] += timedelta(seconds=1)
    assert not gate.permits(env.clock())
    env.market.commission_unavailable = True
    await gate.refresh(env.clock())
    assert len(env.market.commission_calls) == 2
    assert not gate.permits(env.clock())


@pytest.mark.parametrize('condition', ['wrong_account', 'wrong_run', 'manual_halt', 'stale_quote',
                                       'unarmed', 'data_wait', 'draining'])
async def test_queued_buy_rechecks_current_control_and_quote_before_post(session_env, condition):
    env = session_env
    worker = await session.prepare_execution(env.engine, env.market, env.activation)
    env.portfolio.submit_buy_with_quote(buy(), update_quote(env), env.clock())
    control = env.repo.get_control('trade_control_state')
    if condition == 'wrong_account':
        control['account_seq'] = 8
    elif condition == 'wrong_run':
        control['run_id'] = 'another-run'
    elif condition == 'manual_halt':
        env.repo.set_control('manual_halt', True)
    elif condition == 'stale_quote':
        env.current[0] += timedelta(seconds=30)
    elif condition == 'unarmed':
        control['armed'] = False
    elif condition == 'data_wait':
        control['data_ready'] = False
    elif condition == 'draining':
        control['draining'] = True
    env.repo.set_control('trade_control_state', control)
    if condition in {'wrong_account', 'wrong_run'}:
        with pytest.raises(RuntimeError):
            await worker.poll_once()
    else:
        await worker.poll_once()
    assert not env.market.posts
    assert not env.portfolio.positions
    assert env.portfolio.orders['buy-1'].filled_qty == 0


@pytest.mark.parametrize('change', ['manual_halt', 'quote_expiry'])
async def test_entry_permission_is_checked_again_after_waiting_for_http_slot(session_env, change):
    env = session_env
    worker = await session.prepare_execution(env.engine, env.market, env.activation)
    env.portfolio.submit_buy_with_quote(buy(), update_quote(env), env.clock())
    async def change_while_waiting():
        if change == 'manual_halt':
            env.repo.set_control('manual_halt', True)
        else:
            env.current[0] += timedelta(seconds=11)
    env.market.limiter.wait = change_while_waiting
    with pytest.raises(CapabilityUnavailable):
        await worker.poll_once()
    assert not env.market.posts
    assert not env.portfolio.positions


async def test_sell_guard_does_not_depend_on_new_entry_permission_but_bounds_actual_qty(session_env):
    env = session_env
    gate = session.CommissionGate(env.engine, env.market)
    guard = session.submission_guard(env.engine, env.config, gate)
    with pytest.raises(CapabilityUnavailable, match='잔량'):
        guard(sell(qty='1'), env.clock())
