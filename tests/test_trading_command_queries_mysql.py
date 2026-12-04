"""격리된 MySQL 8에서 제어 요청 시간 인덱스·커밋 경계를 검증한다."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os

import pytest

from test_mysql_integration import mysql_repositories, _mysql_live_execution
from sessionquant.trading_controls import KEY, begin_session, enqueue, pending, request_command

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


def test_mysql_pending_commands_use_capture_index_and_include_sixty_second_edge(mysql_repositories, monkeypatch):
    repo, other = mysql_repositories(), mysql_repositories()
    now = datetime.now(timezone.utc)
    state = begin_session(repo, mode='paper', now=now - timedelta(seconds=61))
    enqueue(repo, 'start', run_id=state['run_id'], now=now - timedelta(seconds=61), command_id='expired')
    state['heartbeat'] = (now - timedelta(seconds=60)).isoformat()
    repo.set_control(KEY, state)
    edge = enqueue(repo, 'stop_all', run_id=state['run_id'], now=now - timedelta(seconds=60), command_id='edge')
    state['heartbeat'] = now.isoformat()
    repo.set_control(KEY, state)
    recent = enqueue(repo, 'start', run_id=state['run_id'], now=now, command_id='recent')
    # 이전 writer는 requested_at 대신 삽입 시각을 captured_at에 썼다.
    legacy = {**recent, 'id': 'legacy', 'requested_at': (now - timedelta(seconds=30)).isoformat()}
    repo._execute('INSERT INTO pq_order_intents(namespace,record_id,record_hash,payload,captured_at) '
        'VALUES(%s,%s,%s,%s,%s)', (repo.namespace, 'legacy', sha256(b'legacy').digest(),
        json.dumps(legacy), now.replace(tzinfo=None)))
    foreign = begin_session(other, mode='paper', now=now)
    enqueue(other, 'stop_all', run_id=foreign['run_id'], now=now, command_id='private')
    old_payload = json.dumps({'kind': 'strategy_intent', 'risk_audit': 'x' * 1600})
    old = (now - timedelta(days=1)).replace(tzinfo=None)
    with repo.transaction(), repo.db.cursor() as cursor:
        cursor.executemany('INSERT INTO pq_order_intents(namespace,record_id,record_hash,payload,captured_at) '
            'VALUES(%s,%s,%s,%s,%s)', [(repo.namespace, f'financial-{i}', sha256(f'financial-{i}'.encode()).digest(),
            old_payload, old) for i in range(10000)])
    captured = repo._execute('SELECT captured_at FROM pq_order_intents WHERE namespace=%s AND record_hash=%s',
        (repo.namespace, sha256(b'edge').digest()), fetch='one')[0]
    assert captured == (now - timedelta(seconds=60)).replace(tzinfo=None)
    calls = []
    execute = repo._execute
    def tracked(sql, params=(), **kwargs):
        rows = execute(sql, params, **kwargs)
        calls.append((sql, params, rows))
        return rows
    monkeypatch.setattr(repo, '_execute', tracked)
    monkeypatch.setattr(repo, 'recent', lambda *args, **kwargs: pytest.fail('full financial history read'))
    commands = list(repo.pending_dashboard_commands(now, batch_size=2))
    assert {row['id'] for row in commands} == {'edge', 'recent', 'legacy'}
    assert len(json.dumps(commands)) < 2000
    for sql, params, rows in calls:
        assert 'FORCE INDEX (ix_namespace_captured)' in sql and 'captured_at>=%s' in sql
        assert len(rows) <= 2
        plan = execute('EXPLAIN ' + sql, params, fetch='one')
        assert plan[6] == 'ix_namespace_captured'
    assert pending(repo, state, now)[0]['id'] == edge['id']
    # 시간이 지난 pending 행은 중복 처리로 간주하지 않아 같은 실행에서 재요청할 수 있다.
    later = now + timedelta(seconds=61)
    state['heartbeat'] = later.isoformat()
    repo.set_control(KEY, state)
    retry = request_command(repo, 'stop_all', run_id=state['run_id'], environment='PAPER_LOCAL', now=later)
    assert retry['id'] not in {'edge', 'recent', 'legacy'}
    assert pending(repo, state, later) == [retry]


def test_mysql_pending_lookup_rereads_late_commits_and_rolled_back_ack(mysql_repositories):
    from sessionquant.trading_controls import acknowledge
    repo = mysql_repositories()
    writer = mysql_repositories(repo.config.namespace)
    now = datetime.now(timezone.utc)
    state = begin_session(repo, mode='paper', now=now)
    # 낮은 seq의 트랜잭션이 나중에 커밋해도 영속 seq 커서가 없어 요청을 놓치지 않는다.
    with writer.transaction():
        late = enqueue(writer, 'stop_all', run_id=state['run_id'], now=now, command_id='late-commit')
        fresh = enqueue(repo, 'start', run_id=state['run_id'], now=now, command_id='early-commit')
        assert pending(repo, state, now) == [fresh]
    assert [row['id'] for row in pending(repo, state, now)] == [late['id'], fresh['id']]
    with pytest.raises(RuntimeError, match='rollback'):
        with repo.transaction():
            acknowledge(repo, late)
            raise RuntimeError('rollback')
    assert [row['id'] for row in pending(repo, state, now)] == [late['id'], fresh['id']]


@pytest.mark.asyncio
@pytest.mark.parametrize('committed', [False, True])
async def test_mysql_outer_live_fill_commit_failure_latches_and_restarts_exactly_once(mysql_repositories, committed):
    from test_live_strategy_execution import submit_buy
    from sessionquant.live.portfolio import LivePortfolioBroker
    import pymysql
    env = _mysql_live_execution(mysql_repositories)
    connection = env.repo.db
    class CommitUncertainty:
        fired = False
        def __getattr__(self, name):
            return getattr(connection, name)
        def commit(self):
            state = env.repo.get_control('live_portfolio_v1') or {}
            if not self.fired and state.get('orders', {}).get('buy-1', {}).get('filled_qty') == '1':
                self.fired = True
                if committed:
                    connection.commit()
                raise pymysql.OperationalError(2013, 'simulated lost commit acknowledgment')
            return connection.commit()
    try:
        await submit_buy(env)
        env.market.fill('broker-1', qty='1')
        env.repo.db = CommitUncertainty()
        with pytest.raises(RuntimeError, match='MySQL'):
            await env.worker.poll_once()
        assert env.repo.db.fired and env.portfolio.failed
        assert not env.portfolio.ready and not env.portfolio.armed
        assert env.repo.get_control('live_portfolio_v1')['orders']['buy-1']['filled_qty'] == ('1' if committed else '0')
        calls = (len(env.market.posts), len(env.market.gets))
        with pytest.raises(RuntimeError):
            await env.worker.poll_once()
        assert (len(env.market.posts), len(env.market.gets)) == calls
        reader = mysql_repositories(env.repo.config.namespace, environment='LIVE_LOCAL')
        restored = LivePortfolioBroker(env.settings, reader, 7, clock=env.clock)
        restored.apply_confirmed(env.broker, env.clock())
        assert restored.positions['AAPL'].qty == 1
        assert len(reader.all('executions')) == 1
    finally:
        env.repo.db = connection
        await env.market.client.aclose()
