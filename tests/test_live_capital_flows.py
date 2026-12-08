"""실계좌 자금 변경의 중복·트랜잭션·인증·계좌 범위를 실제 주문 없이 검사한다."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import json
import os
from types import SimpleNamespace

import pytest

from sessionquant.capital_controls import request_capital_adjustment, apply_capital_command
from sessionquant.live.portfolio import LivePortfolioBroker
from sessionquant.portfolio.models import PortfolioSettings
from sessionquant.trading_controls import KEY, request_command
from test_live_strategy_execution import NOW, live_setup, buy, quote  # noqa: F401
from test_live_portfolio_persistence import live_engine
from test_mysql_integration import mysql_repositories  # noqa: F401


def prepare(repo, *, buying_power='1000', now=NOW):
    portfolio = LivePortfolioBroker(PortfolioSettings(max_positions=3, preferred_positions=3), repo, 7, clock=lambda: now)
    portfolio.roll_session(now)
    portfolio.account_cash = Decimal(buying_power)
    portfolio.ready = portfolio.armed = True
    portfolio._save()
    control = {'mode': 'live', 'account_seq': 7, 'run_id': 'capital-run', 'armed': True,
        'running': False, 'draining': False, 'status': 'WAITING', 'heartbeat': now.isoformat(),
        'started_at': now.isoformat()}
    repo.set_control(KEY, control)
    repo.set_control('runtime_kind', 'live_strategy')
    repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
    repo.set_control('fractional_strategy_v1', {'account_seq': 7, 'baseline': {}, 'orders': {}, 'halt_reasons': []})
    repo.set_control('live_adapter_status', {'mode': 'live', 'reconciled': True, 'positions': {},
        'halt_reasons': [], 'entry_blockers': [], 'observed_at': now.isoformat(), 'cash_buying_power': buying_power})
    repo.save_state({'environment': 'LIVE_LOCAL', 'broker': portfolio.to_state()})
    return portfolio, control


@pytest.fixture
def capital_env(tmp_path):
    from sessionquant.database.repository import Repository
    repo = Repository(tmp_path/'capital.db', backend='sqlite')
    portfolio, control = prepare(repo)
    yield SimpleNamespace(repo=repo, portfolio=portfolio, control=control)
    repo.close()


def request(env, amount='900', *, cid='capital-1', revision=None, now=NOW):
    return request_capital_adjustment(env.repo, amount=amount,
        expected_revision=env.portfolio.capital.capital_revision if revision is None else revision,
        run_id=env.control['run_id'], environment='LIVE_LOCAL', now=now, command_id=cid)


def apply(env, item, *, now=NOW):
    with env.repo.transaction():
        return apply_capital_command(env.repo, env.portfolio, env.control, item, now)


def test_explicit_allocation_preserves_initial_identity_and_returns(capital_env):
    env = capital_env
    identity = env.repo.get_control('live_strategy_identity_v1')
    item = request(env)
    assert env.portfolio.cash == 100
    assert env.repo.get_record('order_intents', item['id'])['status'] == 'pending'
    receipt = apply(env, item)
    assert receipt['amount'] == '900'
    assert env.portfolio.cash == 1000 and env.portfolio.allocation_limit == 1000
    assert env.portfolio.settings.initial_cash == 100
    assert env.portfolio.capital_summary()['total_return'] == 0
    assert env.portfolio.capital_summary()['net_pnl'] == 0
    assert env.repo.get_control('live_strategy_identity_v1') == identity
    assert not env.repo.get_control(KEY)['running']
    assert env.repo.all('orders') == [] and env.repo.all('executions') == []
    restored = LivePortfolioBroker(env.portfolio.settings, env.repo, 7)
    assert restored.cash == 1000 and restored.capital.capital_revision == 1
    assert restored.capital_summary() == env.portfolio.capital_summary()
    assert env.repo.get_control('live_portfolio_v1')['version'] == 3


def test_profit_then_deposit_and_withdraw_keep_profit_and_twr(capital_env):
    env = capital_env
    env.portfolio.cash = Decimal('110')
    env.portfolio._save()
    adapter = env.repo.get_control('live_adapter_status')
    env.repo.set_control('live_adapter_status', {**adapter, 'cash_buying_power': '1010'})
    apply(env, request(env))
    summary = env.portfolio.capital_summary()
    assert summary['net_pnl'] == 10 and summary['total_return'] == Decimal('.1')
    apply(env, request(env, '-900', cid='withdraw'))
    assert env.portfolio.cash == 110
    assert env.portfolio.capital_summary()['total_return'] == Decimal('.1')
    assert env.portfolio.capital_summary()['daily_pnl'] == 10


def test_permanent_receipt_prevents_old_id_after_compaction_and_restart(capital_env):
    env = capital_env
    first = request(env)
    apply(env, first)
    apply(env, request(env, '-1', cid='second'))
    assert len(env.portfolio.capital.events) == 1
    env.portfolio = LivePortfolioBroker(env.portfolio.settings, env.repo, 7, clock=lambda: NOW)
    apply(env, first)
    assert env.portfolio.cash == 999 and env.portfolio.capital.capital_revision == 2
    assert len(env.repo.all('capital_flows')) == 2
    assert request(env, cid='capital-1', revision=0) == env.repo.get_record('order_intents', 'capital-1')
    with pytest.raises(ValueError, match='다른 금액'):
        request(env, '899', cid='capital-1', revision=0)


@pytest.mark.parametrize('amount', ['0', '.001', 'NaN', 'Infinity', '-101', '901', True])
def test_invalid_or_unfunded_adjustments_do_not_enqueue(capital_env, amount):
    before = capital_env.portfolio.to_state()
    with pytest.raises((ValueError, TypeError)):
        request(capital_env, amount)
    assert capital_env.portfolio.to_state() == before
    assert capital_env.repo.all('order_intents') == []


@pytest.mark.parametrize('name,change', [
    (KEY, {'running': True}), (KEY, {'heartbeat': (NOW-timedelta(seconds=31)).isoformat()}),
    (KEY, {'pending_manual_sells': ['AAPL']}), (KEY, {'draining': True}),
    ('live_adapter_status', {'reconciled': False}), ('live_adapter_status', {'positions': {'AAPL': '1'}}),
    ('live_adapter_status', {'observed_at': (NOW-timedelta(seconds=31)).isoformat()}),
    ('live_adapter_status', {'entry_blockers': ['conditional_orders_unverified']}),
    ('fractional_strategy_v1', {'baseline': {'AAPL': '1'}}),
    ('fractional_strategy_v1', {'orders': {'open': {'status': 'PENDING'}}}),
    ('live_portfolio_v1', {'account_seq': 8}),
    ('live_portfolio_v1', {'cancel_requests': ['x']}),
    ('live_portfolio_v1', {'exit_intents': {'AAPL': {}}}),
])
def test_unsafe_account_or_control_is_rejected_at_request(capital_env, name, change):
    env = capital_env
    env.repo.set_control(name, {**env.repo.get_control(name), **change})
    with pytest.raises(ValueError):
        request(env)
    assert env.repo.all('capital_flows') == []


def test_rechecks_cash_and_cd_gate_after_enqueue(capital_env, monkeypatch):
    env = capital_env
    item = request(env)
    adapter = env.repo.get_control('live_adapter_status')
    env.repo.set_control('live_adapter_status', {**adapter, 'cash_buying_power': '999'})
    with pytest.raises(ValueError):
        apply(env, item)
    assert env.portfolio.cash == 100
    env.repo.set_control('live_adapter_status', adapter)
    monkeypatch.setattr('sessionquant.live.cd_gate.maintenance_blocked', lambda: True)
    with pytest.raises(ValueError):
        apply(env, item)
    assert env.portfolio.cash == 100


def test_admin_auth_and_readonly_guard_at_server_endpoint(capital_env, monkeypatch):
    monkeypatch.setattr('sessionquant.dashboard.access.is_admin', lambda: False)
    with pytest.raises(PermissionError):
        request(capital_env)
    monkeypatch.setattr('sessionquant.dashboard.access.is_admin', lambda: True)
    monkeypatch.setenv('SQ_DASHBOARD_READ_ONLY', '1')
    with pytest.raises(ValueError):
        request(capital_env)
    assert capital_env.repo.all('order_intents') == []


def test_start_cannot_race_pending_capital_request(capital_env):
    env = capital_env
    request(env)
    with pytest.raises(ValueError, match='자금 변경'):
        request_command(env.repo, 'start', run_id=env.control['run_id'], environment='LIVE_LOCAL', now=NOW)
    assert len(env.repo.all('order_intents')) == 1


def test_atomic_receipt_failure_stops_and_restores_old_ledger(capital_env, monkeypatch):
    env = capital_env
    item = request(env)
    original = env.repo.record
    def broken(kind, value):
        if kind == 'capital_flows':
            raise RuntimeError('모의 저장 오류')
        return original(kind, value)
    monkeypatch.setattr(env.repo, 'record', broken)
    with pytest.raises(RuntimeError, match='저장 오류'):
        apply(env, item)
    assert env.portfolio.failed and not env.portfolio.armed
    assert env.repo.all('capital_flows') == []
    assert env.repo.get_record('order_intents', item['id'])['status'] == 'pending'
    restored = LivePortfolioBroker(env.portfolio.settings, env.repo, 7)
    assert restored.cash == 100 and restored.capital.capital_revision == 0


@pytest.mark.asyncio
async def test_engine_applies_command_without_orders_then_sizes_from_funded_equity(live_setup):
    env = live_setup
    env.market.cash = '1000'
    await env.worker.poll_once()
    control = env.repo.get_control(KEY)
    control.update(running=False, status='WAITING', heartbeat=NOW.isoformat())
    env.repo.set_control(KEY, control)
    env.repo.set_control('runtime_kind', 'live_strategy')
    env.repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
    engine = live_engine(env)
    env.control = control
    item = request(env)
    engine.tick(NOW)
    assert env.repo.get_record('order_intents', item['id'])['status'] == 'accepted'
    assert env.portfolio.cash == 1000 and not env.market.posts
    assert env.repo.recent('daily_performance', 1)[0]['net_contributions'] == '1000'
    assert env.repo.load_dashboard_state()['broker']['capital_revision'] == 1
    control = env.repo.get_control(KEY)
    control.update(running=True)
    env.repo.set_control(KEY, control)
    env.portfolio.submit_buy_with_quote(buy(amount='200'), quote(), NOW)
    await env.worker.poll_once()
    assert len(env.market.posts) == 1
    assert env.market.posts[0][1]['orderAmount'] == '200.00'
    assert not env.portfolio.positions


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='폐기 가능한 MySQL에서만 실행')
def test_mysql_capital_atomicity_isolation_and_bounded_index_lookup(mysql_repositories):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    other = mysql_repositories(environment='LIVE_LOCAL')
    p, control = prepare(repo)
    env = SimpleNamespace(repo=repo, portfolio=p, control=control)
    item = request(env)
    apply(env, item)
    assert repo.get_record('capital_flows', item['id'])['amount'] == '900'
    assert other.get_record('capital_flows', item['id']) is None
    assert LivePortfolioBroker(p.settings, repo, 7).capital_summary()['net_pnl'] == 0
    from hashlib import sha256
    plan = repo._execute('EXPLAIN SELECT payload FROM pq_capital_flows WHERE namespace=%s AND record_hash=%s',
        (repo.namespace, sha256(item['id'].encode()).digest()), fetch='one')
    assert plan[6] == 'uq_namespace_record'
    item2 = request(env, '-100', cid='rollback')
    with pytest.raises(RuntimeError):
        with repo.transaction():
            apply_capital_command(repo, p, control, item2, NOW)
            raise RuntimeError('외부 커밋 이전 모의 중단')
    assert repo.get_record('capital_flows', item2['id']) is None
    assert LivePortfolioBroker(p.settings, repo, 7).cash == 1000
    assert repo.get_record('order_intents', item2['id'])['status'] == 'pending'


def test_unfinalized_fees_block_capital_withdrawal(capital_env):
    env = capital_env
    status = env.repo.get_control('live_execution_status')
    env.repo.set_control('live_execution_status', {**status, 'ready': False, 'blockers': ['actual_fees_pending']})
    with pytest.raises(ValueError):
        request(env, '-100')
    assert env.portfolio.cash == 100


def test_missing_capital_audit_receipt_fails_restore(capital_env):
    env = capital_env
    apply(env, request(env))
    env.repo.db.execute('DELETE FROM capital_flows')
    env.repo.db.commit()
    with pytest.raises(ValueError, match='원장'):
        LivePortfolioBroker(env.portfolio.settings, env.repo, 7)


@pytest.mark.asyncio
async def test_simultaneous_stop_cannot_be_undone_by_capital_validation(live_setup):
    env = live_setup
    env.market.cash = '1000'
    await env.worker.poll_once()
    control = env.repo.get_control(KEY)
    control.update(running=False, status='WAITING', heartbeat=NOW.isoformat())
    env.repo.set_control(KEY, control)
    env.repo.set_control('runtime_kind', 'live_strategy')
    env.repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
    env.control = control
    item = request(env)
    # 외부 화면의 종료 요청이 같은 배치에 들어온 경우를 재현한다.
    env.repo.record('order_intents', {**item, 'id': 'stop-now', 'action': 'stop_all'})
    control.update(running=True, status='RUNNING')
    env.repo.set_control(KEY, control)
    engine = live_engine(env)
    engine.tick(NOW)
    assert env.repo.get_record('order_intents', item['id'])['status'] == 'rejected'
    assert env.portfolio.cash == 100
    assert engine.control_state['running'] is False and engine.control_state['draining'] is True
    assert env.repo.get_control(KEY)['running'] is False
    assert not env.market.posts


@pytest.mark.asyncio
async def test_outer_commit_failure_stops_live_worker_before_phantom_capital_save(live_setup, monkeypatch):
    from contextlib import contextmanager
    env = live_setup
    env.market.cash = '1000'
    await env.worker.poll_once()
    control = env.repo.get_control(KEY)
    control.update(running=False, status='WAITING', heartbeat=NOW.isoformat())
    env.repo.set_control(KEY, control)
    env.repo.set_control('runtime_kind', 'live_strategy')
    env.repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
    env.control = control
    item = request(env)
    engine = live_engine(env)
    original = env.repo.transaction
    @contextmanager
    def broken_commit():
        outer = not env.repo._in_transaction
        with original():
            yield
            if outer:
                raise RuntimeError('바깥 커밋 실패')
    monkeypatch.setattr(env.repo, 'transaction', broken_commit)
    with pytest.raises(RuntimeError, match='바깥 커밋'):
        engine.tick(NOW)
    assert engine.failed and env.portfolio.failed and not env.portfolio.armed
    assert env.repo.get_record('capital_flows', item['id']) is None
    assert LivePortfolioBroker(env.settings, env.repo, 7).cash == 100
    with pytest.raises(RuntimeError):
        await env.worker.poll_once()
    assert not env.market.posts
    assert env.repo.get_control('live_portfolio_v1')['cash'] == '100'
