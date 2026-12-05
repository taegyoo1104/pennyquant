"""실제 MySQL에서 누적 이력과 무관한 화면 요청 조회 범위·계획을 검증한다."""
import json
import os

import pytest

from test_mysql_integration import mysql_repositories  # noqa: F401
from sessionquant.database import llm_attempt_index as index
from sessionquant.database.dashboard_read import read_budget

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


def insert(repo, body):
    repo._execute('INSERT INTO pq_llm_calls(namespace,payload,captured_at) VALUES(%s,%s,CURRENT_TIMESTAMP(6))',
                  (repo.namespace, json.dumps(body)))


def test_sparse_requests_bound_source_before_json_and_keep_exact_audit(mysql_repositories, monkeypatch):
    repo, other = mysql_repositories(), mysql_repositories()
    insert(repo, {'id': 'older', 'network_attempted': True, 'unused': 'x' * 1_000_000})
    for start in range(0, 6000, 500):
        values = ','.join('(%s,%s,CURRENT_TIMESTAMP(6))' for _ in range(500))
        repo._execute('INSERT INTO pq_llm_calls(namespace,payload,captured_at) VALUES ' + values,
            tuple(value for n in range(start,start+500) for value in
                  (repo.namespace,json.dumps({'id': str(n), 'network_attempted': False, 'unused': 'x' * 1000}))))
    insert(repo, {'id': 'newer', 'network_attempted': True})
    insert(other, {'id': 'private-other-account', 'network_attempted': True})
    assert repo.get_control(index.CONTROL) is None
    calls = []
    original = repo._execute
    def tracked(sql, params=(), **kwargs):
        calls.append((sql,params))
        return original(sql,params,**kwargs)
    monkeypatch.setattr(repo, '_execute', tracked)
    with read_budget(repo, seconds=3):
        window = repo.recent_llm_attempt_window(50,scan_limit=100)
    assert [row['id'] for row in window['rows']] == ['older', 'newer']
    assert window['selection_complete'] is False and window['source_rows'] == 100
    assert window['source'] == 'BOUNDED_SOURCE_WITH_VERIFIED_CANDIDATES'
    body_reads = [(sql, params) for sql,params in calls if 'SELECT seq,payload FROM pq_llm_calls' in sql]
    assert len(body_reads) == 1
    sql, params = body_reads[0]
    assert len(params) == 102 and params[0] == repo.namespace
    assert 'FORCE INDEX (PRIMARY)' in sql and 'seq IN (' in sql
    plan = original('EXPLAIN ' + sql, params, fetch='one')
    assert plan[6] == 'PRIMARY' and int(plan[9]) <= 100
    assert [row['id'] for row in repo.recent_llm_attempts(50)] == ['older','newer']
    assert index.prove_coverage(repo)
    calls.clear()
    exact = repo.recent_llm_attempt_window(50,scan_limit=100)
    assert [row['id'] for row in exact['rows']] == ['older','newer']
    assert exact['selection_complete'] is True and exact['source'] == 'VERIFIED_INDEX'
    assert not any('JSON_EXTRACT' in sql for sql,_ in calls)


def test_source_end_json_boolean_types_namespace_and_stale_index(mysql_repositories, monkeypatch):
    repo, other = mysql_repositories(), mysql_repositories()
    for n, value in enumerate([True,False,None,1,0,'true','false',{},[],[True],True]):
        insert(repo, {'id':str(n),'network_attempted':value})
    insert(repo, {'id':'missing'})
    insert(other, {'id':'private','network_attempted':True})
    expected = index._legacy(repo,500)
    window = repo.recent_llm_attempt_window(500)
    assert window['rows'] == expected and window['selection_complete'] is True
    assert index.prove_coverage(repo)
    repo._execute(f'UPDATE {index.TABLE} SET source_updated_at=DATE_SUB(source_updated_at,INTERVAL 1 SECOND) WHERE namespace=%s',
                  (repo.namespace,))
    monkeypatch.setattr(index,'_legacy',lambda *a:pytest.fail('화면이 전체 감사 스캔으로 돌아갔습니다.'))
    fallback = repo.recent_llm_attempt_window(500)
    assert fallback['rows'] == expected and fallback['source'] == 'BOUNDED_SOURCE'
    assert fallback['selection_complete'] is True
    assert all(row['id'] != 'private' for row in fallback['rows'])


def test_uncovered_positive_candidates_recheck_payload_namespace_version_and_timestamp(mysql_repositories):
    repo, other = mysql_repositories(), mysql_repositories()
    identities = ['valid-older', 'missing', 'false-negative', 'stale', 'wrong-version', 'false-positive']
    for identity in identities:
        insert(repo, {'id': identity, 'network_attempted': identity != 'false-positive'})
    insert(other, {'id': 'private-other', 'network_attempted': True})
    keys = dict(repo._execute("SELECT payload->>'$.id',seq FROM pq_llm_calls WHERE namespace=%s",
                             (repo.namespace,), fetch='all'))
    private_seq = other._execute('SELECT seq FROM pq_llm_calls WHERE namespace=%s',
                                 (other.namespace,), fetch='one')[0]
    repo._execute(f'DELETE FROM {index.TABLE} WHERE source_seq=%s', (keys['missing'],))
    repo._execute(f'UPDATE {index.TABLE} SET network_attempted=0 WHERE source_seq=%s', (keys['false-negative'],))
    repo._execute(f'UPDATE {index.TABLE} SET network_attempted=1 WHERE source_seq=%s', (keys['false-positive'],))
    repo._execute(f'UPDATE {index.TABLE} SET version=2 WHERE source_seq=%s', (keys['wrong-version'],))
    repo._execute(f'UPDATE {index.TABLE} SET namespace=%s WHERE source_seq=%s', (repo.namespace, private_seq))
    repo._execute(f'UPDATE {index.TABLE} SET source_updated_at=DATE_SUB(source_updated_at,INTERVAL 1 SECOND) '
                  'WHERE source_seq=%s', (keys['stale'],))
    for n in range(120):
        insert(repo, {'id': f'skip-{n}', 'network_attempted': False})
    insert(repo, {'id': 'valid-newer', 'network_attempted': True})
    index.invalidate(repo)
    window = repo.recent_llm_attempt_window(10, scan_limit=100)
    assert [row['id'] for row in window['rows']] == ['valid-older', 'valid-newer']
    assert window['selection_complete'] is False
    assert window['source'] == 'BOUNDED_SOURCE_WITH_VERIFIED_CANDIDATES'


def test_uncovered_candidate_limit_is_fixed_and_never_proves_completeness(mysql_repositories, monkeypatch):
    repo = mysql_repositories()
    for n in range(20):
        insert(repo, {'id': f'older-{n}', 'network_attempted': True})
    for n in range(120):
        insert(repo, {'id': f'skip-{n}', 'network_attempted': False})
    queries = []
    execute = repo._execute
    def tracked(sql, params=(), **kwargs):
        queries.append((sql, params))
        return execute(sql, params, **kwargs)
    monkeypatch.setattr(repo, '_execute', tracked)
    window = repo.recent_llm_attempt_window(3, scan_limit=100)
    assert [row['id'] for row in window['rows']] == ['older-17', 'older-18', 'older-19']
    assert window['selection_complete'] is False
    candidate_keys = [(sql, params) for sql, params in queries if sql.startswith('SELECT source_seq,source_updated_at,version')]
    assert len(candidate_keys) == 1 and candidate_keys[0][1] == (repo.namespace, 3)
    assert 'version=1' not in candidate_keys[0][0]
    bodies = [(sql, params) for sql, params in queries if sql.startswith('SELECT seq,updated_at,payload')]
    assert len(bodies) == 1 and len(bodies[0][1]) == 4
    sql, params = bodies[0]
    assert index.predicate() in sql and params[0] == repo.namespace
    plan = execute('EXPLAIN ' + sql, params, fetch='one')
    assert plan[6] == 'PRIMARY' and int(plan[9]) <= 3
