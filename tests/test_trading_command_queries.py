"""제어 요청 조회는 금융 원장 크기와 무관하며 롤백·재요청을 유실하지 않는다."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier

import pytest

from sessionquant.database.repository import Repository
from sessionquant.trading_controls import (
    KEY, acknowledge, begin_session, command_is_pending, enqueue, pending, request_command,
)

NOW = datetime(2026, 12, 3, 16, tzinfo=timezone.utc)


def test_pending_lookup_finds_command_before_ten_thousand_financial_intents(tmp_path, monkeypatch):
    repo = Repository(tmp_path / 'queue.db', backend='sqlite')
    try:
        state = begin_session(repo, mode='paper', now=NOW)
        command = enqueue(repo, 'stop_all', run_id=state['run_id'], now=NOW)
        payload = json.dumps({'kind': 'strategy_intent', 'risk_audit': 'x' * 1600})
        with repo.transaction():
            repo.db.executemany('INSERT INTO order_intents(record_id,payload) VALUES(?,?)',
                               [(f'financial-{index}', payload) for index in range(10000)])
        monkeypatch.setattr(repo, 'recent', lambda *args, **kwargs: pytest.fail('read full financial history'))
        assert pending(repo, state, NOW) == [command]
        plan = repo.db.execute("EXPLAIN QUERY PLAN SELECT seq,payload FROM order_intents WHERE seq>0 "
            "AND json_extract(payload,'$.kind')='dashboard_command' "
            "AND json_extract(payload,'$.status')='pending' ORDER BY seq LIMIT 200").fetchall()
        assert 'ix_pending_dashboard_commands' in str(plan)
    finally:
        repo.close()


def test_pending_lookup_observes_later_commits_and_retries_rolled_back_ack(tmp_path):
    path = tmp_path / 'queue.db'
    writer = Repository(path, backend='sqlite')
    reader = Repository(path, backend='sqlite', initialize=False)
    try:
        state = begin_session(writer, mode='paper', now=NOW)
        with writer.transaction():
            command = enqueue(writer, 'stop_all', run_id=state['run_id'], now=NOW)
            assert pending(reader, state, NOW) == []
        assert pending(reader, state, NOW) == [command]
        with pytest.raises(RuntimeError, match='rollback'):
            with reader.transaction():
                acknowledge(reader, pending(reader, state, NOW)[0])
                raise RuntimeError('rollback')
        assert pending(reader, state, NOW) == [command]
        acknowledge(reader, command)
        assert pending(reader, state, NOW) == []
    finally:
        reader.close()
        writer.close()


def test_concurrent_duplicate_commands_share_one_pending_request(tmp_path):
    path = tmp_path / 'queue.db'
    repo = Repository(path, backend='sqlite')
    state = begin_session(repo, mode='paper', now=NOW)
    barrier = Barrier(2)
    def request():
        connection = Repository(path, backend='sqlite', initialize=False)
        try:
            barrier.wait(timeout=5)
            return request_command(connection, 'stop_all', run_id=state['run_id'],
                                   environment='PAPER_LOCAL', now=NOW)
        finally:
            connection.close()
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(request) for _ in range(2)]
            commands = [future.result(timeout=10) for future in futures]
        assert commands[0]['id'] == commands[1]['id']
        assert pending(repo, state, NOW) == [commands[0]]
    finally:
        repo.close()


@pytest.mark.parametrize('action', ['start', 'stop_all'])
def test_expired_same_run_command_does_not_block_retry(tmp_path, action):
    repo = Repository(tmp_path / 'queue.db', backend='sqlite')
    try:
        state = begin_session(repo, mode='paper', now=NOW)
        stale = enqueue(repo, action, run_id=state['run_id'], now=NOW)
        later = NOW + timedelta(seconds=61)
        state['heartbeat'] = later.isoformat()
        repo.set_control(KEY, state)
        assert not command_is_pending(stale, later)
        fresh = request_command(repo, action, run_id=state['run_id'], environment='PAPER_LOCAL', now=later)
        assert fresh['id'] != stale['id']
        assert pending(repo, state, later) == [fresh]
    finally:
        repo.close()


def test_expired_pending_request_keeps_start_and_stop_buttons_available(tmp_path):
    from streamlit.testing.v1 import AppTest
    now = datetime.now(timezone.utc)
    path = tmp_path / 'queue.db'
    repo = Repository(path, backend='sqlite')
    state = begin_session(repo, mode='paper', now=now)
    stale = {'id': 'stale-stop', 'kind': 'dashboard_command', 'action': 'stop_all',
        'run_id': state['run_id'], 'account_seq': None, 'requested_at': (now - timedelta(seconds=61)).isoformat(),
        'status': 'pending'}
    repo.record('order_intents', stale)
    repo.close()
    source = f"""
from datetime import datetime
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import render_controls
repo = Repository({str(path)!r}, backend='sqlite')
render_controls(repo, positions=[], now=datetime.fromisoformat({now.isoformat()!r}))
repo.close()
"""
    app = AppTest.from_string(source).run(timeout=10)
    app.checkbox(key='confirm-start-' + state['run_id']).check().run()
    app.checkbox(key='confirm-stop-' + state['run_id']).check().run()
    assert not app.exception
    assert not app.button(key='trading-start').disabled
    assert not app.button(key='trading-stop').disabled
