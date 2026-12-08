"""자금 조정 요청과 입출금 장부 형식이 배포 중 유실되지 않게 한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from test_live_update_guard import guard, safe_state, NOW  # noqa: F401
from test_live_update_guard_mysql import raw_state, PRIVATE
from test_mysql_integration import mysql_repositories  # noqa: F401


@pytest.mark.parametrize('mode', ['running', 'preflight', 'started'])
@pytest.mark.parametrize('pending', [1, True, None, '0', -1])
def test_pending_or_ambiguous_capital_request_blocks_every_update_phase(guard, mode, pending):
    state = safe_state()
    state['trade_control_state']['pending_capital_commands'] = pending
    with pytest.raises(guard.NotReady, match='^PENDING_CAPITAL_ADJUSTMENT$'):
        guard.validate(state, 7, mode, NOW, value=[] if mode == 'preflight' else NOW.isoformat())


def capital_state():
    state = safe_state()
    state['live_portfolio_v1'].update(version=3, capital_revision=2, capital_version=1,
                                     capital_ledger_revision=2, equity='1000')
    return state


@pytest.mark.parametrize('mode', ['running', 'preflight', 'started'])
def test_capital_state_requires_reader_capability_in_candidate_image(guard, monkeypatch, mode):
    from sessionquant.portfolio import broker
    state = capital_state()
    monkeypatch.setattr(broker, 'SUPPORTED_STATE_VERSIONS', frozenset({1, 2, 3}), raising=False)
    value = [] if mode == 'preflight' else NOW.isoformat()
    before = deepcopy(state)
    guard.validate(state, 7, mode, NOW, value=value)
    assert state == before
    monkeypatch.delattr(broker, 'SUPPORTED_STATE_VERSIONS')
    with pytest.raises(guard.NotReady, match='^CAPITAL_READER_UNSUPPORTED$'):
        guard.validate(state, 7, mode, NOW, value=value)


@pytest.mark.parametrize('field,value', [
    ('version', 4), ('version', True), ('version', '3'), ('version', 2), ('version', None),
    ('capital_revision', 0), ('capital_revision', True), ('capital_revision', '2'),
    ('capital_revision', None), ('capital_ledger_revision', 3), ('capital_ledger_revision', True),
    ('capital_version', 2), ('capital_version', True), ('capital_version', None),
])
def test_capital_projection_must_have_matching_integer_revisions(guard, field, value):
    state = capital_state()
    state['live_portfolio_v1'][field] = value
    with pytest.raises(guard.NotReady, match='^CAPITAL_SCHEMA$'):
        guard.validate(state, 7, 'running', NOW)


mysql_only = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


@mysql_only
@pytest.mark.parametrize('change,blocked', [
    ({}, True),
    ({'status': 'accepted'}, False),
    ({'action': 'start'}, False),
    ({'run_id': 'old-run'}, False),
    ({'account_seq': 8}, False),
    ({'requested_at': '2000-01-01T00:00:00+00:00'}, False),
])
def test_mysql_capital_request_is_indexed_current_session_only(mysql_repositories, guard, change, blocked):
    repo, other = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    now = datetime.now(timezone.utc)
    raw = raw_state()
    raw['trade_control_state'].update(run_id='current-run', heartbeat=now.isoformat())
    raw['live_adapter_status']['observed_at'] = now.isoformat()
    for name, value in raw.items():
        repo.set_control(name, value)
        other.set_control(name, value)
    request = {'id': 'funding-request', 'kind': 'dashboard_command', 'action': 'adjust_capital',
               'run_id': 'current-run', 'account_seq': 7, 'requested_at': now.isoformat(),
               'status': 'pending', 'private_amount': PRIVATE * 1000}
    other.record('order_intents', request)
    repo.record('order_intents', {**request, **change})
    projected = guard.read_state(repo)
    assert projected['trade_control_state']['pending_capital_commands'] == int(blocked)
    assert PRIVATE not in json.dumps(projected)
    if blocked:
        with pytest.raises(guard.NotReady, match='^PENDING_CAPITAL_ADJUSTMENT$'):
            guard.validate(projected, 7, 'running', datetime.now(timezone.utc))
    else:
        guard.validate(projected, 7, 'running', datetime.now(timezone.utc))


@mysql_only
def test_mysql_capital_reader_projection_excludes_receipt_history(mysql_repositories, guard):
    repo = mysql_repositories(environment='LIVE_LOCAL')
    raw = raw_state()
    raw['live_portfolio_v1'].update(version=3, capital_revision=2, equity='1000.00',
        capital={'version': 1, 'capital_revision': 2, 'events': [{'private': PRIVATE * 10000}]})
    for name, value in raw.items():
        repo.set_control(name, value)
    projected = guard.read_state(repo)
    portfolio = projected['live_portfolio_v1']
    assert (portfolio['version'], portfolio['capital_version'], portfolio['capital_revision'],
            portfolio['capital_ledger_revision']) == (3, 1, 2, 2)
    assert portfolio['equity'] == '1000.00'
    assert projected['live_adapter_status']['equity'] is None
    assert PRIVATE not in json.dumps(projected) and len(json.dumps(projected)) < 5000


@pytest.mark.parametrize('equity', [None, True, 'NaN', 'Infinity', '-1', {}, 'private invalid value'])
def test_capital_equity_must_be_finite_nonnegative_before_update(guard, equity):
    state = capital_state()
    state['live_portfolio_v1']['equity'] = equity
    with pytest.raises(guard.NotReady, match='^CAPITAL_EQUITY$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('equity,minimum,blocked', [('1000', '50', False), ('0', '1', True)])
def test_updated_guard_uses_funded_strategy_equity_for_minimum(guard, equity, minimum, blocked):
    from pathlib import Path
    from decimal import Decimal
    from sessionquant.live.strategy_config import LiveStrategyConfig
    from sessionquant.session_config import load_session_config
    base = load_session_config(Path(__file__).parents[1] / 'config/sessionquant.strategy-lab-websocket.example.yaml')
    config = LiveStrategyConfig(base, Path('/unused/strategy-live.db'), ('AAPL',), Decimal(minimum),
        NOW.isoformat(), '본인 계좌의 소수점 주문 가능 여부와 최소 금액을 확인함', 2.0)
    state = capital_state()
    state['live_portfolio_v1']['equity'] = equity
    blockers = guard.configuration_blockers(config, state, NOW)
    assert bool(blockers) is blocked
    assert blockers == config.configuration_blockers(NOW, allocated_equity=Decimal(equity))
    # 사전 검사 결과와 새 프로그램 시작 전 검사가 같은 자금 기준을 사용한다.
    assert guard.validate(state, 7, 'preflight', NOW, value=blockers,
        config_blockers=blockers) == {'account_seq': 7, 'buy_blockers': blockers}


def test_original_guard_budget_still_uses_initial_allocation(guard):
    from types import SimpleNamespace
    observed = []
    config = SimpleNamespace(configuration_blockers=lambda now: observed.append(now) or ['initial-budget'])
    assert guard.configuration_blockers(config, safe_state(), NOW) == ['initial-budget']
    assert observed == [NOW]
