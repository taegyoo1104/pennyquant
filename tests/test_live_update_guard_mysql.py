"""격리 MySQL에서 배포 검사의 원본 범위·namespace·주문 상태 상한을 확인한다."""
import json
import os

import pytest

from test_mysql_integration import mysql_repositories  # noqa: F401
from test_live_update_guard import guard, safe_state, NOW  # noqa: F401

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')

PRIVATE = 'PRIVATE_ACCOUNT_ORDER_BODY_934711'


def raw_state():
    state = safe_state()
    for name in ('live_portfolio_v1', 'fractional_strategy_v1'):
        row = state[name]
        row['orders'] = {PRIVATE + str(n): {'status': status, 'raw_response': PRIVATE}
                         for n, status in enumerate(row.pop('statuses'))}
    for name in ('live_portfolio_v1', 'live_adapter_status'):
        state[name]['positions'] = {}
    state['live_portfolio_v1']['exit_intents'] = {}
    state['live_adapter_status']['raw_response'] = PRIVATE * 10000
    return state


def test_mysql_guard_reads_exact_controls_without_order_bodies_or_foreign_account(mysql_repositories, guard, monkeypatch):
    repo, other = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    for name, value in raw_state().items():
        repo.set_control(name, value)
        other.set_control(name, {'account_seq': 999, 'mode': 'paper', 'orders': {'private': {'status': 'NEW'}}})
    queries = []
    execute = repo._execute
    def tracked(sql, params=(), **kwargs):
        queries.append((sql, params))
        return execute(sql, params, **kwargs)
    monkeypatch.setattr(repo, '_execute', tracked)
    projected = guard.read_state(repo)
    assert set(projected) == set(guard.NAMES)
    assert guard.validate(projected, 7, 'running', NOW)['account_seq'] == 7
    assert PRIVATE not in json.dumps(projected) and len(json.dumps(projected)) < 4000
    assert len(queries) == 1
    sql, params = queries[0]
    assert params == (repo.namespace, *guard.NAMES)
    assert 'MAX_EXECUTION_TIME(3000)' in sql and 'WHERE namespace=%s' in sql
    assert 'SELECT payload' not in sql and '$.raw_response' not in sql
    assert execute('EXPLAIN ' + sql, params, fetch='one')[6] == 'PRIMARY'


@pytest.mark.parametrize('count,missing_status,allowed', [(0, False, True), (1, True, False),
                                                        (5000, False, True), (5001, False, False)])
def test_mysql_order_projection_preserves_missing_status_and_caps_large_ledgers(
        mysql_repositories, guard, count, missing_status, allowed):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    raw = raw_state()
    raw['fractional_strategy_v1']['orders'] = {
        PRIVATE + str(n): {} if missing_status else {'status': 'REJECTED', 'raw_response': PRIVATE}
        for n in range(count)}
    for name, value in raw.items():
        repo.set_control(name, value)
    projected = guard.read_state(repo)
    broker = projected['fractional_strategy_v1']
    assert broker['orders_count'] == count
    assert PRIVATE not in json.dumps(projected)
    if count > guard.ORDER_LIMIT or missing_status or count == 0:
        assert broker['statuses'] is None
    else:
        assert len(broker['statuses']) == count
    if allowed:
        guard.validate(projected, 7, 'running', NOW)
    else:
        with pytest.raises(guard.NotReady, match='^ORDERS$'):
            guard.validate(projected, 7, 'running', NOW)


def test_mysql_guard_does_not_coerce_boolean_account_identity(mysql_repositories, guard):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    raw = raw_state()
    raw['trade_control_state']['account_seq'] = True
    for name, value in raw.items():
        repo.set_control(name, value)
    state = guard.read_state(repo)
    assert state['trade_control_state']['account_seq'] is True
    with pytest.raises(guard.NotReady, match='^TRADE_STATE$'):
        guard.validate(state, 7, 'running', NOW)
