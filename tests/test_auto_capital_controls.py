"""자동 입출금 반영과 기존 수동 요청이 같은 자금을 중복 처리하지 않는지 검사한다."""
import os
from types import SimpleNamespace

import pytest

from sessionquant.capital_controls import AUTO_SYNC_KEY, apply_capital_command
from sessionquant.trading_controls import KEY
from test_live_capital_flows import capital_env, prepare, request, apply  # noqa: F401
from test_live_strategy_execution import NOW, live_setup  # noqa: F401
from test_live_portfolio_persistence import live_engine
from test_mysql_integration import mysql_repositories  # noqa: F401


@pytest.mark.parametrize('status', [
    {'enabled': True, 'status': 'CURRENT'},
    {'enabled': True, 'status': 'PENDING'},
    {'enabled': True, 'status': 'UNAVAILABLE'},
    {'enabled': True, 'status': 'REVIEW'},
    {}, {'enabled': 'true'}, [], '잘못된 상태',
])
def test_auto_or_unknown_configuration_never_enqueues_manual_amount(capital_env, status):
    env = capital_env
    env.repo.set_control(AUTO_SYNC_KEY, status)
    before = env.portfolio.to_state()
    with pytest.raises(ValueError, match='입출금 자동 확인'):
        request(env)
    assert env.repo.all('order_intents') == []
    assert env.repo.all('capital_flows') == []
    assert env.portfolio.to_state() == before


@pytest.mark.parametrize('status', [None, {'enabled': False}])
def test_legacy_manual_allocation_still_works_when_auto_is_disabled(capital_env, status):
    env = capital_env
    env.repo.set_control(AUTO_SYNC_KEY, status)
    receipt = apply(env, request(env))
    assert receipt['amount'] == '900'
    assert env.portfolio.cash == 1000
    assert len(env.repo.all('capital_flows')) == 1


def test_queued_manual_request_is_not_applied_after_auto_enable(capital_env):
    env = capital_env
    item = request(env)
    env.repo.set_control(AUTO_SYNC_KEY, {'enabled': True, 'status': 'BASELINING'})
    with pytest.raises(ValueError, match='자동 확인이 활성화'):
        apply(env, item)
    assert env.portfolio.cash == 100 and env.portfolio.capital.capital_revision == 0
    assert env.repo.all('capital_flows') == []
    assert env.repo.get_record('order_intents', item['id']) == item


@pytest.mark.asyncio
async def test_engine_preserves_rejection_evidence_for_queued_manual_request(live_setup):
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
    env.repo.set_control(AUTO_SYNC_KEY, {'enabled': True, 'status': 'CURRENT'})
    engine = live_engine(env)
    engine.tick(NOW)
    saved = env.repo.get_record('order_intents', item['id'])
    assert saved['status'] == 'rejected'
    assert '자동 확인이 활성화' in saved['message']
    assert saved['amount'] == item['amount'] and saved['id'] == item['id']
    assert env.portfolio.cash == 100 and not env.market.posts
    assert not engine.failed and not env.portfolio.failed
    assert env.repo.all('capital_flows') == []


def test_request_rechecks_auto_mode_inside_trade_control_lock(capital_env, monkeypatch):
    env = capital_env
    original = env.repo.update_control
    keys = []

    def race(name, callback, default=None):
        keys.append(name)
        if name == KEY:
            def entered(control):
                assert env.repo._in_transaction
                env.repo.set_control(AUTO_SYNC_KEY, {'enabled': True, 'status': 'CURRENT'})
                return callback(control)
            return original(name, entered, default)
        return original(name, callback, default)

    monkeypatch.setattr(env.repo, 'update_control', race)
    with pytest.raises(ValueError, match='자동 확인이 활성화'):
        request(env)
    assert keys == [KEY, AUTO_SYNC_KEY]
    assert env.repo.all('order_intents') == []


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='폐기 가능한 MySQL에서만 실행')
@pytest.mark.parametrize('operation', ['request', 'apply'])
def test_mysql_current_read_rejects_auto_enabled_after_old_snapshot(mysql_repositories, operation):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    other = mysql_repositories(repo.config.namespace, environment='LIVE_LOCAL')
    portfolio, control = prepare(repo)
    env = SimpleNamespace(repo=repo, portfolio=portfolio, control=control)
    repo.set_control(AUTO_SYNC_KEY, {'enabled': False})
    item = request(env) if operation == 'apply' else None
    with repo.transaction():
        assert repo.get_control(AUTO_SYNC_KEY)['enabled'] is False
        other.set_control(AUTO_SYNC_KEY, {'enabled': True, 'status': 'CURRENT'})
        # 일반 조회가 이전 스냅샷을 유지해도 잠금 조회는 새 자동 모드를 확인한다.
        with pytest.raises(ValueError, match='자동 확인이 활성화'):
            if operation == 'apply':
                apply_capital_command(repo, portfolio, control, item, NOW)
            else:
                request(env)
    assert portfolio.cash == 100 and portfolio.capital.capital_revision == 0
    assert repo.all('capital_flows') == []
    assert len(repo.all('order_intents')) == (1 if item else 0)
