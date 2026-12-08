"""자동 입출금 기준은 배포로 사라지거나 구버전에서 무시되면 안 된다."""
from copy import deepcopy
import json
import os
import subprocess

import pytest

from test_live_update_guard import guard, safe_state, NOW  # noqa: F401
from test_live_update_guard_mysql import raw_state, PRIVATE
from test_live_continuous_delivery import cd  # noqa: F401
from test_mysql_integration import mysql_repositories  # noqa: F401


def controls(status='CURRENT'):
    return {
        'live_capital_sync_status': {'enabled': True, 'status': status},
        'live_capital_sync_v1': {'version': 1, 'account_seq': 7, 'capital_revision': 0,
                                 'baseline_at': NOW.isoformat()},
        'live_capital_sync_cash_v1': {'version': 1, 'account_seq': 7,
                                      'baseline_at': NOW.isoformat(), 'reserve': '25.0123'},
    }


def state_with_sync(status='CURRENT'):
    state = safe_state()
    state['trade_control_state'].update(controls(status))
    return state


@pytest.mark.parametrize('mode', ['running', 'preflight', 'started'])
@pytest.mark.parametrize('status', ['CURRENT', 'APPLIED', 'PENDING', 'REVIEW', 'UNAVAILABLE'])
def test_paused_flat_account_can_receive_a_fix_while_cash_sync_waits(guard, mode, status):
    state = state_with_sync(status)
    before = deepcopy(state)
    value = [] if mode == 'preflight' else NOW.isoformat()
    assert guard.validate(state, 7, mode, NOW, value=value)['account_seq'] == 7
    assert state == before


def test_first_baseline_can_wait_without_any_capital_change(guard):
    state = safe_state()
    state['trade_control_state']['live_capital_sync_status'] = {'enabled': True, 'status': 'BASELINING'}
    assert guard.validate(state, 7, 'running', NOW)['account_seq'] == 7


@pytest.mark.parametrize('status', ['PENDING', 'REVIEW', 'UNAVAILABLE', 'WAITING_ACCOUNT'])
def test_pending_withdrawal_allows_fix_deploy_without_clearing_buy_blocker(guard, status):
    state = state_with_sync(status)
    configured = ['기존 주문 자격 확인 필요']
    observed = [*configured, '초기 배정 자금보다 달러 매수 가능 금액이 적음']
    before = deepcopy(state)
    assert guard.validate(state, 7, 'preflight', NOW, value=observed,
        config_blockers=configured) == {'account_seq': 7, 'buy_blockers': configured}
    assert state == before and state['trade_control_state']['running'] is False


@pytest.mark.parametrize('status', ['CURRENT', 'APPLIED', 'BASELINING', 'unknown'])
def test_cash_exception_is_only_for_existing_paused_sync_work(guard, status):
    state = state_with_sync(status)
    with pytest.raises(guard.NotReady, match='^PREFLIGHT_BLOCKERS$'):
        guard.validate(state, 7, 'preflight', NOW,
            value=['초기 배정 자금보다 달러 매수 가능 금액이 적음'])


@pytest.mark.parametrize('extra', ['실제 주문·잔고 대사 실패', '계좌 수수료 확인 실패', 'private error'])
def test_pending_cash_does_not_hide_unrelated_preflight_failure(guard, extra):
    with pytest.raises(guard.NotReady, match='^PREFLIGHT_BLOCKERS$'):
        guard.validate(state_with_sync('PENDING'), 7, 'preflight', NOW,
            value=[extra, '초기 배정 자금보다 달러 매수 가능 금액이 적음'])


@pytest.mark.parametrize('has_checkpoint', [False, True])
def test_automatic_mode_cannot_fall_back_to_a_reader_that_ignores_it(guard, monkeypatch, has_checkpoint):
    from sessionquant.live import capital_sync_state
    state = state_with_sync()
    if not has_checkpoint:
        state['trade_control_state'].pop('live_capital_sync_v1')
        state['trade_control_state'].pop('live_capital_sync_cash_v1')
    monkeypatch.delattr(capital_sync_state, 'SUPPORTED_STATE_VERSIONS')
    with pytest.raises(guard.NotReady, match='^AUTO_CAPITAL_READER_UNSUPPORTED$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('name,key,value,code', [
    ('live_capital_sync_status', 'enabled', False, 'SCHEMA'),
    ('live_capital_sync_status', 'enabled', 1, 'SCHEMA'),
    ('live_capital_sync_v1', 'version', True, 'SCHEMA'),
    ('live_capital_sync_v1', 'version', 2, 'SCHEMA'),
    ('live_capital_sync_cash_v1', 'version', 2, 'SCHEMA'),
    ('live_capital_sync_v1', 'account_seq', True, 'ACCOUNT'),
    ('live_capital_sync_v1', 'account_seq', 8, 'ACCOUNT'),
    ('live_capital_sync_cash_v1', 'account_seq', 8, 'ACCOUNT'),
    ('live_capital_sync_v1', 'capital_revision', True, 'REVISION'),
    ('live_capital_sync_v1', 'capital_revision', -1, 'REVISION'),
    ('live_capital_sync_v1', 'capital_revision', 1, 'REVISION'),
    ('live_capital_sync_cash_v1', 'baseline_at', '2026-12-04T03:00:00+00:00', 'SCHEMA'),
    ('live_capital_sync_v1', 'baseline_at', None, 'SCHEMA'),
    ('live_capital_sync_cash_v1', 'reserve', '-.01', 'SCHEMA'),
    ('live_capital_sync_cash_v1', 'reserve', 'NaN', 'SCHEMA'),
    ('live_capital_sync_cash_v1', 'reserve', 'Infinity', 'SCHEMA'),
    ('live_capital_sync_cash_v1', 'reserve', 0, 'SCHEMA'),
])
def test_checkpoint_identity_revision_and_cash_baseline_cannot_be_ambiguous(guard, name, key, value, code):
    state = state_with_sync()
    state['trade_control_state'][name][key] = value
    with pytest.raises(guard.NotReady, match='^AUTO_CAPITAL_' + code + '$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('name', list(controls()))
def test_partly_missing_accepted_checkpoint_is_not_reset_by_deploy(guard, name):
    state = state_with_sync()
    del state['trade_control_state'][name]
    with pytest.raises(guard.NotReady, match='^AUTO_CAPITAL_SCHEMA$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('code', ['AUTO_CAPITAL_SCHEMA', 'AUTO_CAPITAL_ACCOUNT',
    'AUTO_CAPITAL_REVISION', 'AUTO_CAPITAL_READER_UNSUPPORTED'])
def test_fixed_cd_reason_does_not_expose_cash_details(cd, code):
    error = subprocess.CalledProcessError(1, 'private-command', output='private-reserve',
        stderr='private-source-history\nSQ_CHECK_FAILED=' + code + '\n')
    assert cd.safe_error(error) == {'error_type': 'CalledProcessError', 'exit_code': 1, 'check': code}


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')
def test_mysql_guard_projects_fixed_sync_fields_without_history_or_foreign_namespace(
        mysql_repositories, guard, monkeypatch):
    repo, other = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    for name, value in raw_state().items():
        repo.set_control(name, value)
    for name, value in controls('UNAVAILABLE').items():
        repo.set_control(name, {**value, 'entries': [PRIVATE * 20000], 'source_body': PRIVATE})
        other.set_control(name, {**value, 'account_seq': 999, 'reserve': '-1'})
    queries = []
    execute = repo._execute
    def tracked(sql, params=(), **kwargs):
        queries.append((sql, params))
        return execute(sql, params, **kwargs)
    monkeypatch.setattr(repo, '_execute', tracked)
    projected = guard.read_state(repo)
    trade = projected['trade_control_state']
    assert trade['live_capital_sync_status'] == {'enabled': True, 'status': 'UNAVAILABLE'}
    assert trade['live_capital_sync_v1'] == controls()['live_capital_sync_v1']
    assert trade['live_capital_sync_cash_v1'] == controls()['live_capital_sync_cash_v1']
    assert guard.validate(projected, 7, 'running', NOW)['account_seq'] == 7
    assert PRIVATE not in json.dumps(projected) and len(json.dumps(projected)) < 5000
    assert len(queries) == 1
    sql, params = queries[0]
    assert params == (repo.namespace, *guard.NAMES)
    assert '$.entries' not in sql and '$.source_body' not in sql
    assert 'MAX_EXECUTION_TIME(3000)' in sql


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')
def test_mysql_guard_catches_capital_change_without_matching_source_checkpoint(mysql_repositories, guard):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    raw = raw_state()
    raw['live_portfolio_v1'].update(version=3, capital_revision=1, equity='1000.00',
        capital={'version': 1, 'capital_revision': 1})
    for name, value in {**raw, **controls()}.items():
        repo.set_control(name, value)
    with pytest.raises(guard.NotReady, match='^AUTO_CAPITAL_REVISION$'):
        guard.validate(guard.read_state(repo), 7, 'running', NOW)
