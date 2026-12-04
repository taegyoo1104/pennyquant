"""실계좌 런타임 전체 조립·종료를 SQLite와 가짜 증권사 응답으로 검사한다."""
import asyncio
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import httpx

from sessionquant.database.repository import Repository
from sessionquant.live.broker import FractionalRequest
from sessionquant.live.portfolio import broker_id
from sessionquant.live.strategy_config import LiveStrategyConfig
from sessionquant.live.strategy_runtime import LiveStrategyActivation
from sessionquant.market.source import MarketBatch
from sessionquant.market.universe import UniverseStore
from sessionquant.session_config import SessionConfig
from test_live_strategy_execution import FakeExecutionMarket, buy, quote


NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


@pytest.fixture
async def runtime_environment(tmp_path, monkeypatch):
    from sessionquant import session_runtime
    from sessionquant.collectors.toss_quote_feed import TossQuoteFeed
    from sessionquant.live import broker, portfolio, strategy_session, strategy_runtime

    for key in ('SQ_DB_BACKEND', 'SQ_ENVIRONMENT', 'SQ_DB_NAMESPACE', 'PQ_DB_NAMESPACE'):
        monkeypatch.delenv(key, raising=False)
    # 런타임이 환경을 바꿔도 다른 테스트에 전파되지 않도록 원래 상태를 복원한다.
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    for module in (session_runtime, broker, portfolio, strategy_session):
        monkeypatch.setattr(module, 'datetime', FrozenDatetime)

    universe_path = tmp_path/'universe.json'
    UniverseStore(universe_path).refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=NOW)
    base = SessionConfig(database_backend='mysql', db_path=tmp_path/'paper.db', universe_path=universe_path,
        quote_transport='websocket', strategy='pullback_simple', paper_data_policy='observed_paper_v1',
        news_enabled=False, recording_enabled=False, actual_account_monitor_enabled=False,
        market_filter_enabled=False, focus_selection='turnover',
        portfolio={'max_positions': 3, 'preferred_positions': 3},
        market_reference={'websocket_chart': False, 'display_only': True, 'symbols': ['SPY', 'QQQ', 'SOXX']})
    config = LiveStrategyConfig(base, tmp_path/'live-test.db', ('AAPL',), Decimal('1'),
                                NOW.isoformat(), '가짜 계좌의 소수점 거래 자격 확인 근거', 2.)
    env = SimpleNamespace(config=config, activation=LiveStrategyActivation(config, 7, True),
                          scenario='flat', terminate=None, calls=[], engine=None, worker=None, feeds=[])

    class Market(FakeExecutionMarket):
        async def accounts(self):
            env.calls.append('account_verified')
            return await super().accounts()

        async def _get(self, path, **kwargs):
            if path == '/api/v1/commissions':
                self.gets.append(path)
                return [{'marketCountry': 'US', 'commissionRate': '0.001'}]
            return await super()._get(path, **kwargs)

    market = Market(lambda: NOW)
    env.market = market

    class Source:
        client = market

        async def poll(self, *args, **kwargs):
            env.calls.append('market_polled')
            if env.scenario == 'failed':
                env.engine.failed = True
            if env.terminate is not None:
                env.terminate()
                await asyncio.Event().wait()
            await asyncio.sleep(0)
            return MarketBatch()

        async def aclose(self):
            env.calls.append('market_closed')
            await market.client.aclose()

    class Stream:
        async def stream(self, *args, **kwargs):
            yield {'type': 'subscriptions', 'subscribed': [], 'rejected': []}
            await asyncio.Event().wait()

    open_repository = session_runtime._open
    def open_sqlite(path, backend):
        assert backend == 'mysql'
        return open_repository(path, 'sqlite')

    @contextmanager
    def lease(repo, account_seq):
        assert account_seq == 7
        env.calls.append('account_lock_acquired')
        try:
            yield
        finally:
            env.calls.append('account_lock_released')

    def make_feed(client, **kwargs):
        assert client is market
        feed = TossQuoteFeed(client, stream=Stream(), **kwargs)
        env.feeds.append(feed)
        return feed

    prepare = strategy_session.prepare_execution
    async def prepare_and_seed(engine, client, activation):
        assert client is market
        env.engine = engine
        worker = await prepare(engine, client, activation)
        env.worker = worker
        shutdown = worker.shutdown_buys
        async def tracked_shutdown(*args, **kwargs):
            env.calls.append('shutdown_buys')
            return await shutdown(timeout_seconds=.15)
        worker.shutdown_buys = tracked_shutdown
        if env.scenario not in {'flat', 'failed'}:
            # 준비 함수 이후에 이미 접수된 주문을 가짜 증권사와 같은 ID로 연결한다.
            # 전략의 신호 생성 검사는 별도 테스트가 담당한다.
            engine.control_state['running'] = True
            engine.repo.set_control('trade_control_state', engine.control_state)
            engine.market.quotes['AAPL'] = quote(NOW)
            engine.broker.process_quote(quote(NOW), NOW)
            engine.broker.submit_order(buy(now=NOW), NOW)
            if env.scenario == 'unknown':
                market.failure = 'timeout'
            try:
                await worker.broker.submit_order(FractionalRequest(broker_id('buy-1'), 'AAPL', 'BUY', amount=Decimal('20')),
                                                 buy_cap=Decimal('100'), eligibility_verified=True)
            except httpx.ReadTimeout:
                assert env.scenario == 'unknown'
            engine.broker.apply_confirmed(worker.broker, NOW)
            if env.scenario == 'position':
                market.fill('broker-1', qty='1', price='20')
                await worker.poll_once()
        return worker

    monkeypatch.setattr(session_runtime, '_open', open_sqlite)
    monkeypatch.setattr(strategy_runtime, 'account_lease', lease)
    monkeypatch.setattr(session_runtime, 'TossSessionSource', lambda **kwargs: Source())
    monkeypatch.setattr('sessionquant.collectors.toss_quote_feed.TossQuoteFeed', make_feed)
    monkeypatch.setattr(strategy_session, 'prepare_execution', prepare_and_seed)
    def no_dashboard(*args, **kwargs):
        pytest.fail('no_dashboard 실행에서 별도 대시보드를 실행하면 안 됩니다.')
    monkeypatch.setattr(session_runtime.subprocess, 'Popen', no_dashboard)
    yield env
    await market.client.aclose()


async def run_runtime(env, *, cycles=1):
    from sessionquant.session_runtime import run_session
    return await asyncio.wait_for(run_session(env.config, live_context=env.activation, no_dashboard=True,
        desktop_notifications=False, max_cycles=cycles), timeout=5)


@pytest.mark.parametrize('scenario,expected', [('flat', 0), ('position', 2), ('unknown', 2), ('pending_buy', 2)])
async def test_live_runtime_assembles_real_components_and_reports_shutdown_state(runtime_environment, scenario, expected):
    env = runtime_environment
    env.scenario = scenario
    assert await run_runtime(env) == expected
    assert env.calls.index('account_lock_acquired') < env.calls.index('account_verified')
    assert env.calls.index('shutdown_buys') < env.calls.index('market_closed') < env.calls.index('account_lock_released')
    assert env.market.client.is_closed
    assert env.feeds and all(feed.state == 'STOPPED' for feed in env.feeds)
    with closing(Repository(env.config.db_path, backend='sqlite')) as repo:
        control = repo.get_control('trade_control_state')
        assert control['armed'] is False and control['running'] is False
        assert repo.load_state()['environment'] == 'LIVE_LOCAL'
        assert repo.get_control('runtime_kind') == 'live_strategy'
        assert repo.get_control('sessionquant_context')['execution_mode'] == 'live'
        if scenario == 'flat':
            assert not repo.all('orders') and not repo.all('executions') and not env.market.posts
        if scenario == 'position':
            assert repo.get_control('live_portfolio_v1')['positions']['AAPL']['qty'] == '1'
            assert len(repo.all('executions')) == 1
        if scenario == 'unknown':
            assert len(env.market.posts) == 1
            assert repo.get_control('live_portfolio_v1')['orders']['buy-1']['status'] == 'unknown'
            assert not repo.all('executions')
        if scenario == 'pending_buy':
            assert sum(path.endswith('/cancel') for path, _ in env.market.posts) == 1
            assert repo.get_control('live_portfolio_v1')['orders']['buy-1']['status'] == 'cancel_pending'


@pytest.mark.parametrize('scenario,expected', [('flat', 0), ('position', 2), ('unknown', 2), ('failed', 2)])
async def test_sigterm_wrapper_preserves_live_residual_exit_status(runtime_environment, monkeypatch, scenario, expected):
    env = runtime_environment
    env.scenario = scenario
    loop = asyncio.get_running_loop()
    def capture_handler(signum, callback):
        env.terminate = callback
    monkeypatch.setattr(loop, 'add_signal_handler', capture_handler)
    monkeypatch.setattr(loop, 'remove_signal_handler', lambda signum: True)
    assert await run_runtime(env, cycles=None) == expected
    assert env.market.client.is_closed
    assert 'shutdown_buys' in env.calls
