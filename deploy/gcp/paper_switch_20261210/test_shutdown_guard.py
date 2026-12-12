import copy
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

SPEC = importlib.util.spec_from_file_location('shutdown_guard_tested', Path(__file__).with_name('shutdown_guard.py'))
sg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sg)
NOW = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
RUN = 'a' * 32
OWNER = 'b' * 32
NAMES = ('trade_control_state', 'live_portfolio_v1', 'fractional_strategy_v1', 'live_adapter_status')


@pytest.fixture
def guard():
    return SimpleNamespace(NAMES=NAMES, ORDER_LIMIT=5000,
                           validate_capital_schema=Mock(), validate_auto_capital=Mock())


@pytest.fixture
def state():
    return {
        NAMES[0]: {'mode': 'live', 'account_seq': 1, 'run_id': RUN, 'running': True,
                   'heartbeat': NOW.isoformat(), 'pending_manual_sells': None, 'pending_capital_commands': 0},
        NAMES[1]: {'mode': 'live', 'account_seq': 1, 'version': 2, 'positions_type': 'OBJECT',
                   'positions_count': 0, 'exit_intents_type': 'OBJECT', 'exit_intents_count': 0,
                   'orders_type': 'OBJECT', 'orders_count': 2, 'statuses': ['filled', 'rejected'],
                   'cancel_requests_type': 'ARRAY', 'cancel_requests_count': 0},
        NAMES[2]: {'account_seq': 1, 'orders_type': 'OBJECT', 'orders_count': 2,
                   'conditional_status': 'CLEAR', 'conditional_at': NOW.isoformat(), 'entry_blockers': [],
                   'statuses': ['FILLED', 'REJECTED'], 'halt_reasons': [],
                   'baseline_type': 'OBJECT', 'baseline_count': 0},
        NAMES[3]: {'mode': 'live', 'reconciled': True, 'halt_reasons': [], 'entry_blockers': [],
                   'positions_type': 'OBJECT', 'positions_count': 0, 'observed_at': NOW.isoformat()},
    }


def check(state, guard, **kwargs):
    return sg.validate_shutdown(state, 1, RUN, NOW, guard=guard, **kwargs)


@pytest.mark.parametrize('running', [False, True])
def test_shutdown_accepts_explicit_running_bool_without_changing_state(state, guard, running):
    state[NAMES[0]]['running'] = running
    before = copy.deepcopy(state)
    assert check(state, guard) == {'status': 'READY', 'run_id': RUN, 'trading_running': running,
                                  'reconciled_at': NOW.isoformat()}
    assert state == before
    guard.validate_capital_schema.assert_called_once_with(state[NAMES[1]])
    guard.validate_auto_capital.assert_called_once_with(state[NAMES[0]], state[NAMES[1]], 1)


def test_initial_probe_derives_valid_engine_run_id(state, guard):
    assert sg.validate_shutdown(state, 1, None, NOW, guard=guard)['run_id'] == RUN


@pytest.mark.parametrize(('row', 'field', 'value', 'code'), [
    (0, 'running', None, 'TRADE_STATE'), (0, 'running', 1, 'TRADE_STATE'),
    (0, 'mode', 'paper', 'TRADE_STATE'), (0, 'account_seq', True, 'TRADE_STATE'),
    (0, 'account_seq', 2, 'TRADE_STATE'), (0, 'run_id', 'c' * 32, 'RUN_ID_MISMATCH'),
    (0, 'pending_manual_sells', ['NVDA'], 'PENDING_SELL'),
    (0, 'pending_manual_sells', False, 'PENDING_SELL'),
    (0, 'pending_capital_commands', 1, 'PENDING_CAPITAL_ADJUSTMENT'),
    (0, 'pending_capital_commands', False, 'PENDING_CAPITAL_ADJUSTMENT'),
    (1, 'account_seq', 2, 'ACCOUNT_MATCH'), (2, 'account_seq', 2, 'ACCOUNT_MATCH'),
    (1, 'mode', 'paper', 'ACCOUNT_MATCH'), (3, 'mode', 'paper', 'RECONCILIATION_FORMAT'),
    (3, 'reconciled', False, 'WAIT_RECONCILIATION'), (3, 'reconciled', 1, 'RECONCILIATION_FORMAT'),
    (3, 'halt_reasons', ['unknown_order'], 'RECONCILIATION_HALTED'),
    (2, 'halt_reasons', ['holdings_mismatch'], 'HOLDINGS_MISMATCH'),
    (3, 'halt_reasons', ['external_open_order'], 'EXTERNAL_OPEN_ORDER'),
    (3, 'entry_blockers', ['conditional_orders_unverified'], 'WAIT_CONDITIONAL_CHECK'),
    (2, 'entry_blockers', ['unknown'], 'ENTRY_BLOCKED'),
    (2, 'entry_blockers', ['external_conditional_order'], 'EXTERNAL_CONDITIONAL_ORDER'),
    (2, 'conditional_status', 'PRESENT', 'EXTERNAL_CONDITIONAL_ORDER'),
    (2, 'conditional_status', 'UNVERIFIED', 'WAIT_CONDITIONAL_CHECK'),
    (2, 'conditional_status', None, 'CONDITIONAL_CHECK_FORMAT'),
    (2, 'conditional_at', (NOW - timedelta(seconds=30)).isoformat(), 'WAIT_CONDITIONAL_CHECK'),
    (2, 'conditional_at', (NOW + timedelta(seconds=1)).isoformat(), 'FRESHNESS'),
    (1, 'positions_count', 1, 'POSITIONS'), (3, 'positions_count', 1, 'POSITIONS'),
    (3, 'positions_type', 'ARRAY', 'POSITIONS'), (1, 'positions_count', False, 'POSITIONS'),
    (2, 'baseline_count', 1, 'BASELINE_HOLDINGS'), (2, 'baseline_type', None, 'BASELINE_HOLDINGS'),
    (1, 'exit_intents_count', 1, 'EXIT_INTENTS'), (1, 'exit_intents_type', None, 'EXIT_INTENTS'),
    (1, 'cancel_requests_count', 1, 'PENDING_CANCELLATIONS'),
    (1, 'cancel_requests_type', 'OBJECT', 'PENDING_CANCELLATIONS'),
    (1, 'statuses', ['filled', 'submitted'], 'ORDERS'),
    (2, 'statuses', ['FILLED', 'SUBMITTING'], 'ORDERS'),
    (2, 'statuses', ['FILLED', 'UNKNOWN'], 'ORDERS'),
    (1, 'orders_count', 5001, 'ORDERS'), (1, 'orders_count', True, 'ORDERS'),
    (1, 'statuses', ['filled'], 'ORDERS'), (2, 'orders_type', 'ARRAY', 'ORDERS'),
    (0, 'heartbeat', (NOW - timedelta(seconds=91)).isoformat(), 'FRESHNESS'),
    (3, 'observed_at', (NOW + timedelta(seconds=1)).isoformat(), 'FRESHNESS'),
    (0, 'heartbeat', '2026-12-10T06:00:00', 'FRESHNESS'),
])
def test_rejects_unsafe_or_unknown_state(state, guard, row, field, value, code):
    state[NAMES[row]][field] = value
    with pytest.raises(sg.ShutdownNotReady, match='^' + code + '$'):
        check(state, guard)


def test_missing_controls_rejected(state, guard):
    state.pop(NAMES[3])
    with pytest.raises(sg.ShutdownNotReady, match='MISSING_STATE'):
        check(state, guard)


def test_existing_capital_validator_failure_is_preserved(state, guard):
    guard.validate_auto_capital.side_effect = ValueError('AUTO_CAPITAL_ACCOUNT')
    with pytest.raises(ValueError, match='AUTO_CAPITAL_ACCOUNT'):
        check(state, guard)


def test_empty_order_collections_with_null_extracted_statuses_allowed(state, guard):
    for name in NAMES[1:3]:
        state[name].update(orders_count=0, statuses=None)
    assert check(state, guard)['status'] == 'READY'


@pytest.mark.parametrize(('row', 'field'), [(0, 'heartbeat'), (3, 'observed_at')])
def test_barrier_wait_only_when_valid_snapshot_predates_gate(state, guard, row, field):
    state[NAMES[row]][field] = (NOW - timedelta(seconds=2)).isoformat()
    with pytest.raises(sg.ShutdownNotReady, match='^WAIT_POST_GATE_RECONCILIATION$'):
        check(state, guard, gate_created_at=(NOW - timedelta(seconds=1)).isoformat())
    state[NAMES[1]]['positions_count'] = 1
    with pytest.raises(sg.ShutdownNotReady, match='^POSITIONS$'):
        check(state, guard, gate_created_at=(NOW - timedelta(seconds=1)).isoformat())


def test_post_barrier_snapshot_and_gate_time(state, guard):
    assert check(state, guard, gate_created_at=NOW.isoformat())['status'] == 'READY'
    for delta in (-301, 1):
        with pytest.raises(sg.ShutdownNotReady, match='^GATE_TIME$'):
            check(state, guard, gate_created_at=(NOW + timedelta(seconds=delta)).isoformat())


def poll(guard, frames, *, gated=True, clock=None):
    guard.off_hours = Mock()
    repo = SimpleNamespace(_execute=Mock(), transaction=nullcontext)
    options = dict(account=1, run_id=RUN if gated else None, gate_owner=OWNER if gated else None,
                   gate_created_at=(NOW - timedelta(seconds=2)).isoformat() if gated else None)
    timer = SimpleNamespace(monotonic=Mock(side_effect=clock, return_value=0), sleep=Mock())
    class Clock(datetime):
        @classmethod
        def now(cls, zone):
            return cls.fromisoformat(NOW.isoformat())
    with patch.object(sg, 'datetime', Clock), \
            patch.object(sg, 'verify_gate'), patch.object(sg, 'read_shutdown_state', side_effect=frames), \
            patch.object(sg, 'time', timer):
        return sg.wait_for_snapshot(repo, guard, options)


def test_false_without_halts_needs_new_completed_reconciliation(state, guard):
    mid = copy.deepcopy(state)
    mid[NAMES[3]].update(observed_at=(NOW - timedelta(seconds=1)).isoformat(), reconciled=False)
    unchanged = copy.deepcopy(mid)
    unchanged[NAMES[3]]['reconciled'] = True
    result = poll(guard, [mid, unchanged, state])
    assert result['waited'] == ['WAIT_RECONCILIATION']
    assert result['reconciled_at'] == NOW.isoformat()


def test_barrier_waits_for_conditionals_and_heartbeat(state, guard):
    earlier = (NOW - timedelta(seconds=3)).isoformat()
    first, second = copy.deepcopy(state), copy.deepcopy(state)
    first[NAMES[2]]['conditional_at'] = earlier
    second[NAMES[0]]['heartbeat'] = earlier
    result = poll(guard, [first, second, state])
    assert result['waited'] == ['WAIT_CONDITIONAL_CHECK', 'WAIT_POST_GATE_RECONCILIATION']


@pytest.mark.parametrize(('row', 'field', 'value', 'code'), [
    (2, 'halt_reasons', ['holdings_mismatch'], 'HOLDINGS_MISMATCH'),
    (3, 'halt_reasons', ['external_open_order'], 'EXTERNAL_OPEN_ORDER'),
    (2, 'conditional_status', 'PRESENT', 'EXTERNAL_CONDITIONAL_ORDER'),
    (1, 'positions_count', 1, 'POSITIONS'), (2, 'statuses', ['FILLED', 'PENDING'], 'ORDERS'),
    (0, 'pending_capital_commands', 1, 'PENDING_CAPITAL_ADJUSTMENT'),
    (0, 'run_id', 'e' * 32, 'RUN_ID_MISMATCH'),
    (3, 'observed_at', (NOW - timedelta(seconds=95)).isoformat(), 'FRESHNESS'),
])
def test_intermediate_false_never_masks_new_hazards(state, guard, row, field, value, code):
    mid = copy.deepcopy(state)
    mid[NAMES[3]]['reconciled'] = False
    unsafe = copy.deepcopy(mid)
    unsafe[NAMES[row]][field] = value
    with pytest.raises(sg.ShutdownNotReady, match='^' + code + '$'):
        poll(guard, [mid, unsafe, state], gated=False)


@pytest.mark.parametrize(('field', 'value', 'code'), [
    ('reconciled', False, 'RECONCILIATION_TIMEOUT'),
    ('entry_blockers', ['conditional_orders_unverified'], 'CONDITIONAL_CHECK_TIMEOUT'),
])
def test_timeout_does_not_return_ready(state, guard, field, value, code):
    state[NAMES[3]][field] = value
    with pytest.raises(sg.ShutdownNotReady, match='^' + code + '$'):
        poll(guard, [state], clock=[0, 0, 1, 61])


def test_bounded_sql_only_adds_count_metadata(state, guard):
    expected = copy.deepcopy(state)
    for name in NAMES[1:3]:
        for key in ('baseline_count', 'baseline_type', 'cancel_requests_count', 'cancel_requests_type'):
            state[name].pop(key, None)
    guard.read_state = Mock(return_value=state)
    repo = SimpleNamespace(namespace='live_local_fixed', _execute=Mock(return_value=[
        (NAMES[1], json.dumps({'cancel_requests_count': 0, 'cancel_requests_type': 'ARRAY'})),
        (NAMES[2], json.dumps({'baseline_count': 0, 'baseline_type': 'OBJECT'})),
    ]))
    assert sg.read_shutdown_state(repo, guard) == expected
    query, args = repo._execute.call_args.args
    assert query.startswith('SELECT /*+ MAX_EXECUTION_TIME(3000) */')
    assert 'LIMIT 3' in query and 'JSON_LENGTH' in query and 'SELECT payload' not in query
    assert args == ('live_local_fixed', NAMES[2], NAMES[1])
    assert repo._execute.call_args.kwargs == {'fetch': 'all'}


def test_duplicate_metadata_rows_rejected(state, guard):
    guard.read_state = Mock(return_value=state)
    repo = SimpleNamespace(namespace='live_local_fixed', _execute=Mock(return_value=[(NAMES[1], '{}')] * 2))
    with pytest.raises(sg.ShutdownNotReady, match='MISSING_STATE'):
        sg.read_shutdown_state(repo, guard)


def gate_file(tmp_path, **changes):
    path = tmp_path / 'cd-maintenance.json'
    value = dict(version=1, owner=OWNER, revision=sg.REVISION, created_at=NOW.isoformat())
    value.update(changes)
    path.write_text(json.dumps(value))
    path.chmod(0o640)
    return path


def test_visible_owned_gate_required(tmp_path):
    path = gate_file(tmp_path)
    sg.verify_gate(OWNER, NOW.isoformat(), path=path, owner_uid=os.getuid())
    with pytest.raises(sg.ShutdownNotReady, match='UNEXPECTED_GATE'):
        sg.verify_gate(None, None, path=path, owner_uid=os.getuid())


@pytest.mark.parametrize('changes', [{'owner': 'c' * 32}, {'revision': 'd' * 40},
                                    {'created_at': '2026-12-10T05:00:00+00:00'}, {'version': True}])
def test_foreign_or_changed_gate_rejected(tmp_path, changes):
    path = gate_file(tmp_path, **changes)
    with pytest.raises(sg.ShutdownNotReady, match='GATE_OWNER_MISMATCH'):
        sg.verify_gate(OWNER, NOW.isoformat(), path=path, owner_uid=os.getuid())


def test_gate_symlink_and_writable_file_rejected(tmp_path):
    target = gate_file(tmp_path)
    link = tmp_path / 'link'
    link.symlink_to(target)
    with pytest.raises(sg.ShutdownNotReady, match='UNSAFE_GATE'):
        sg.verify_gate(OWNER, NOW.isoformat(), path=link, owner_uid=os.getuid())
    target.chmod(0o666)
    with pytest.raises(sg.ShutdownNotReady, match='UNSAFE_GATE'):
        sg.verify_gate(OWNER, NOW.isoformat(), path=target, owner_uid=os.getuid())


def test_probe_checks_hash_before_any_sessionquant_import(capsys):
    with pytest.raises(SystemExit) as error:
        sg.probe_main('raise AssertionError("must not execute")', {})
    assert error.value.code == 1
    assert capsys.readouterr().err == 'SQ_CHECK_FAILED=GUARD_HASH_MISMATCH\n'


def test_probe_source_does_not_run_guard_main_or_embed_credentials():
    source = sg.probe_source('fixed source', run_id=RUN, gate_owner=OWNER, gate_created_at=NOW.isoformat())
    compile(source, '<probe>', 'exec')
    assert "'run_id': '" + RUN + "'" in source
    assert "{'__name__': 'fixed_live_update_guard'}" in source


def test_probe_uses_readonly_repository_and_closes_on_read_failure(capsys):
    guard_source = 'class NotReady(ValueError): pass\ndef off_hours(now): pass\n'
    repo = Mock()
    repo.transaction.return_value = nullcontext()
    repository = Mock(return_value=repo)
    config = SimpleNamespace(db_path='fixed-live-db')
    modules = {
        'sessionquant.database.repository': SimpleNamespace(Repository=repository),
        'sessionquant.live.strategy_config': SimpleNamespace(load_live_strategy_config=Mock(return_value=config)),
    }
    with patch.dict(sys_modules(), modules), patch.object(sg, 'GUARD_SHA256', hashlib.sha256(guard_source.encode()).hexdigest()), \
         patch.object(sg, 'verify_gate'), patch.object(sg, 'read_shutdown_state', side_effect=RuntimeError('private content')):
        with pytest.raises(SystemExit):
            sg.probe_main(guard_source, {'gate_owner': None, 'gate_created_at': None, 'run_id': None})
    repository.assert_called_once_with('fixed-live-db', backend='mysql', initialize=False, dashboard=True)
    repo.close.assert_called_once_with()
    assert capsys.readouterr().err == 'SQ_CHECK_FAILED=CHECK_ERROR\n'


def sys_modules():
    import sys
    return sys.modules
