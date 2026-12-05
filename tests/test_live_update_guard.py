"""실계좌 배포 검사는 읽기를 끝낸 시각·미체결·계좌 대사를 모두 확인해야 한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

DEPLOY = Path(__file__).parents[1] / 'deploy/gcp'
NOW = datetime(2026, 12, 5, 3, tzinfo=timezone.utc)


@pytest.fixture
def guard():
    spec = importlib.util.spec_from_file_location('sq_live_update_guard_test', DEPLOY / 'live_update_guard.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def safe_state(now=NOW):
    return {
        'trade_control_state': {'mode': 'live', 'account_seq': 7, 'running': False,
            'heartbeat': now.isoformat(), 'started_at': now.isoformat(), 'status': 'WAITING',
            'pending_manual_sells': []},
        'live_portfolio_v1': {'mode': 'live', 'account_seq': 7, 'positions_type': 'OBJECT',
            'positions_count': 0, 'exit_intents_type': 'OBJECT', 'exit_intents_count': 0,
            'orders_type': 'OBJECT', 'orders_count': 3, 'statuses': ['filled', 'cancelled', 'rejected']},
        'fractional_strategy_v1': {'account_seq': 7, 'orders_type': 'OBJECT', 'orders_count': 3,
            'statuses': ['FILLED', 'CANCELED', 'REJECTED']},
        'live_adapter_status': {'mode': 'live', 'reconciled': True, 'halt_reasons': [], 'entry_blockers': [],
            'observed_at': now.isoformat(), 'positions_type': 'OBJECT', 'positions_count': 0},
    }


def test_terminal_orders_are_safe_but_check_does_not_enable_trading(guard):
    state = safe_state()
    before = deepcopy(state)
    assert guard.validate(state, 7, 'running', NOW) == {'account_seq': 7, 'buy_blockers': []}
    assert state == before


@pytest.mark.parametrize('name,field,value,code', [
    ('trade_control_state', 'mode', 'paper', 'TRADE_STATE'),
    ('trade_control_state', 'running', True, 'TRADE_STATE'),
    ('trade_control_state', 'running', 0, 'TRADE_STATE'),
    ('trade_control_state', 'account_seq', True, 'TRADE_STATE'),
    ('trade_control_state', 'account_seq', 8, 'TRADE_STATE'),
    ('trade_control_state', 'pending_manual_sells', ['AAPL'], 'PENDING_SELL'),
    ('live_portfolio_v1', 'account_seq', True, 'ACCOUNT_MATCH'),
    ('fractional_strategy_v1', 'account_seq', True, 'ACCOUNT_MATCH'),
    ('fractional_strategy_v1', 'account_seq', 8, 'ACCOUNT_MATCH'),
    ('live_adapter_status', 'reconciled', False, 'RECONCILIATION'),
    ('live_adapter_status', 'reconciled', 1, 'RECONCILIATION'),
    ('live_adapter_status', 'halt_reasons', ['PRIVATE_BROKER_ERROR'], 'RECONCILIATION'),
    ('live_adapter_status', 'entry_blockers', ['PRIVATE_ORDER_DETAIL'], 'RECONCILIATION'),
    ('live_portfolio_v1', 'positions_count', 1, 'POSITIONS'),
    ('live_adapter_status', 'positions_count', 1, 'POSITIONS'),
    ('live_portfolio_v1', 'positions_type', 'ARRAY', 'POSITIONS'),
    ('live_adapter_status', 'positions_type', None, 'POSITIONS'),
    ('live_portfolio_v1', 'exit_intents_count', 1, 'EXIT_INTENTS'),
    ('live_portfolio_v1', 'exit_intents_type', None, 'EXIT_INTENTS'),
    ('live_portfolio_v1', 'orders_count', 5001, 'ORDERS'),
    ('fractional_strategy_v1', 'orders_count', True, 'ORDERS'),
    ('fractional_strategy_v1', 'orders_type', 'ARRAY', 'ORDERS'),
    ('live_portfolio_v1', 'statuses', ['filled', 'cancelled'], 'ORDERS'),
    ('live_portfolio_v1', 'statuses', ['filled', 'cancelled', None], 'ORDERS'),
    ('live_portfolio_v1', 'statuses', ['filled', 'cancelled', 'pending'], 'ORDERS'),
    ('fractional_strategy_v1', 'statuses', ['FILLED', 'CANCELED', 'UNKNOWN'], 'ORDERS'),
    ('fractional_strategy_v1', 'statuses', ['FILLED', 'CANCELED', 'PARTIALLY_FILLED'], 'ORDERS'),
])
def test_unsafe_or_ambiguous_state_fails_with_fixed_code(guard, name, field, value, code):
    state = safe_state()
    state[name][field] = value
    with pytest.raises(guard.NotReady, match='^' + code + '$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('name', ['trade_control_state', 'live_portfolio_v1', 'fractional_strategy_v1', 'live_adapter_status'])
def test_all_four_state_records_are_required(guard, name):
    state = safe_state()
    del state[name]
    with pytest.raises(guard.NotReady, match='^MISSING_STATE$'):
        guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('account,mode', [(True, 'running'), (0, 'running'), ('7', 'running'), (7, 'execute')])
def test_invalid_guard_arguments_cannot_be_coerced(guard, account, mode):
    with pytest.raises(guard.NotReady, match='^ARGUMENT$'):
        guard.validate(safe_state(), account, mode, NOW)


@pytest.mark.parametrize('count', [0, 5000])
def test_terminal_order_bounds_include_empty_and_exact_limit(guard, count):
    state = safe_state()
    for name, terminal in [('live_portfolio_v1', 'rejected'), ('fractional_strategy_v1', 'REJECTED')]:
        state[name].update(orders_count=count, statuses=[terminal] * count if count else None)
    assert guard.validate(state, 7, 'running', NOW)['account_seq'] == 7


@pytest.mark.parametrize('name,field', [('trade_control_state', 'heartbeat'), ('live_adapter_status', 'observed_at')])
@pytest.mark.parametrize('seconds,valid', [(0, True), (-90, True), (-90.001, False), (.001, False)])
def test_freshness_rejects_stale_and_future_observations(guard, name, field, seconds, valid):
    state = safe_state()
    state[name][field] = (NOW + timedelta(seconds=seconds)).isoformat()
    if valid:
        guard.validate(state, 7, 'running', NOW)
    else:
        with pytest.raises(guard.NotReady, match='^FRESHNESS$'):
            guard.validate(state, 7, 'running', NOW)


@pytest.mark.parametrize('stamp', [None, '2026-12-05T03:00:00', 'PRIVATE_RAW_ERROR', 'not-a-time'])
def test_missing_naive_or_malformed_clock_fails_without_echo(guard, stamp):
    state = safe_state()
    state['live_adapter_status']['observed_at'] = stamp
    with pytest.raises(guard.NotReady, match='^FRESHNESS$'):
        guard.validate(state, 7, 'running', NOW)


def test_preflight_ignores_stopped_heartbeat_but_requires_same_configuration_blockers(guard):
    state = safe_state()
    state['trade_control_state']['heartbeat'] = None
    blockers = ['ELIGIBILITY_EXPIRED', 'MINIMUM_AMOUNT_MISSING']
    assert guard.validate(state, 7, 'preflight', NOW, value=blockers,
                          config_blockers=blockers)['buy_blockers'] == blockers
    for mismatched in (None, [], blockers[:1], tuple(blockers)):
        with pytest.raises(guard.NotReady, match='^PREFLIGHT_BLOCKERS$'):
            guard.validate(state, 7, 'preflight', NOW, value=mismatched, config_blockers=blockers)


@pytest.mark.parametrize('status', ['WAITING', 'WARMING'])
def test_started_guard_requires_fresh_session_that_is_not_trading(guard, status):
    state = safe_state()
    state['trade_control_state']['status'] = status
    guard.validate(state, 7, 'started', NOW, value=(NOW - timedelta(seconds=5)).isoformat())
    with pytest.raises(guard.NotReady, match='^NEW_SESSION$'):
        guard.validate(state, 7, 'started', NOW, value=(NOW + timedelta(seconds=1)).isoformat())
    state['trade_control_state']['started_at'] = (NOW + timedelta(seconds=1)).isoformat()
    with pytest.raises(guard.NotReady, match='^NEW_SESSION$'):
        guard.validate(state, 7, 'started', NOW, value=NOW.isoformat())
    state['trade_control_state']['started_at'] = NOW.isoformat()
    state['trade_control_state']['status'] = 'RUNNING'
    with pytest.raises(guard.NotReady, match='^NEW_SESSION_STATE$'):
        guard.validate(state, 7, 'started', NOW, value=NOW.isoformat())


@pytest.mark.parametrize('stamp,code', [
    ('2026-12-04T15:00:00+00:00', 'MARKET_WINDOW'),
    ('2026-12-04T13:00:00+00:00', None),
    ('2026-12-04T13:00:01+00:00', 'MARKET_OPEN_NEAR'),
    ('2026-12-04T14:30:00+00:00', 'MARKET_WINDOW'),
    ('2026-12-04T21:00:00+00:00', None),
    ('2026-12-05T16:00:00+00:00', None),
    ('2026-11-26T16:00:00+00:00', None),
    ('2026-11-27T17:59:59+00:00', 'MARKET_WINDOW'),
    ('2026-11-27T18:00:00+00:00', None),
    ('2026-03-09T12:00:00+00:00', None),
    ('2026-03-09T12:00:01+00:00', 'MARKET_OPEN_NEAR'),
    ('2026-03-09T13:30:00+00:00', 'MARKET_WINDOW'),
])
def test_real_exchange_calendar_accounts_for_holiday_dst_and_early_close(guard, stamp, code):
    now = datetime.fromisoformat(stamp)
    if code:
        with pytest.raises(guard.NotReady, match='^' + code + '$'):
            guard.off_hours(now)
    else:
        guard.off_hours(now)


def test_calendar_cannot_silently_allow_unconfirmed_sessions(guard, monkeypatch):
    from sessionquant.market import bars
    monkeypatch.setattr(bars, 'calendar', lambda _: SimpleNamespace(is_session=lambda _: False))
    with pytest.raises(guard.NotReady, match='^CALENDAR_UNCONFIRMED$'):
        guard.off_hours(NOW)


def test_backup_elapsed_time_does_not_reapply_full_pre_stop_budget(guard):
    now = datetime.fromisoformat('2026-12-04T13:30:00+00:00')
    with pytest.raises(guard.NotReady, match='MARKET_OPEN_NEAR'):
        guard.off_hours(now)
    guard.off_hours(now, min_open_seconds=300)
    with pytest.raises(guard.NotReady, match='MARKET_OPEN_NEAR'):
        guard.off_hours(datetime.fromisoformat('2026-12-04T14:26:00+00:00'), min_open_seconds=300)


def test_main_uses_read_completion_time_and_closes_repository(guard, monkeypatch, capsys):
    from sessionquant.database import repository
    from sessionquant.live import strategy_config
    finished = NOW + timedelta(seconds=2)
    stamps = iter([NOW, finished])
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(stamps)
    monkeypatch.setattr(guard, 'datetime', Clock)
    repo = SimpleNamespace(closed=False)
    repo.close = lambda: setattr(repo, 'closed', True)
    options = []
    def connect(path, **kwargs):
        options.append((path, kwargs))
        return repo
    monkeypatch.setattr(repository, 'Repository', connect)
    seen = []
    config = SimpleNamespace(db_path='isolated-live.db', configuration_blockers=lambda now: seen.append(now) or [])
    monkeypatch.setattr(strategy_config, 'load_live_strategy_config', lambda _: config)
    # 조회 시작보다 뒤에 갱신된 정상 heartbeat가 잘못된 미래 시각으로 거부되면 안 된다.
    state = safe_state(NOW + timedelta(seconds=.25))
    monkeypatch.setattr(guard, 'read_state', lambda _: state)
    windows = []
    monkeypatch.setattr(guard, 'off_hours', lambda now, **kw: windows.append((now, kw['min_open_seconds'])))
    guard.main(['running', '7'])
    assert repo.closed and windows == [(NOW, 5400), (finished, 5400)] and seen == [finished]
    assert options == [('isolated-live.db', {'backend': 'mysql', 'initialize': False, 'dashboard': True})]
    assert json.loads(capsys.readouterr().out) == {'account_seq': 7, 'buy_blockers': []}


def test_read_error_closes_repository_and_never_validates_stale_results(guard, monkeypatch):
    from sessionquant.database import repository
    from sessionquant.live import strategy_config
    repo = SimpleNamespace(closed=False)
    repo.close = lambda: setattr(repo, 'closed', True)
    monkeypatch.setattr(repository, 'Repository', lambda *a, **kw: repo)
    monkeypatch.setattr(strategy_config, 'load_live_strategy_config', lambda _: SimpleNamespace(db_path='isolated.db'))
    monkeypatch.setattr(guard, 'off_hours', lambda *a, **kw: None)
    def fail(_):
        raise TimeoutError('fixture read timeout')
    monkeypatch.setattr(guard, 'read_state', fail)
    monkeypatch.setattr(guard, 'validate', lambda *a, **kw: pytest.fail('조회 실패 뒤 검사 호출'))
    with pytest.raises(TimeoutError):
        guard.main(['running', '7'])
    assert repo.closed
