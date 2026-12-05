"""공개 상세 화면의 시장 투영·조회 한도·부분 실패와 비공개 경계를 확인한다."""
from contextlib import closing
import json
from types import SimpleNamespace

import pytest

from test_live_public_data import NOW, PRIVATE, public_db
from sessionquant.dashboard import live_public_data as public
from sessionquant.database.repository import Repository


def _trace(monkeypatch):
    queries = []
    original = Repository.__init__

    def connect(repo, *args, **kwargs):
        original(repo, *args, **kwargs)
        repo.db.set_trace_callback(queries.append)

    monkeypatch.setattr(Repository, '__init__', connect)
    return queries


def test_public_strategy_uses_same_market_assessment_without_order_state(public_db, monkeypatch):
    queries = _trace(monkeypatch)
    data = public.load_public_data(public_db, page='전략·백테스트')
    assert data['status'] == 'READY'
    assert data['focus'][0]['symbol'] == 'AAPL' and data['focus'][0]['stage'] == 'REBOUND'
    assert not data['benchmarks']
    assert len([query for query in queries if query.startswith('SELECT')]) == 2
    assert PRIVATE not in json.dumps(data)


def test_public_trade_history_never_opens_database(public_db, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('로그인 전에는 매매 장부를 조회하지 않아야 합니다.')

    monkeypatch.setattr(Repository, '__init__', forbidden)
    data = public.load_public_data(public_db, page='매매 내역')
    assert data['status'] == 'STATIC' and data['available'] and not data['connected']


def test_system_only_returns_allowlisted_scalars_in_one_query(public_db, monkeypatch):
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        for name in public.SYSTEM_CONTROLS:
            repo.set_control(name, {'status': 'COMPLETE', 'code': 'AVAILABLE', 'updated_at': NOW.isoformat(),
                'finished_at': NOW.isoformat(), 'scanned': 12, 'deleted': 10,
                'account_seq': PRIVATE, 'message': PRIVATE, 'tables': {'private': PRIVATE},
                'budget': PRIVATE, 'credential_fingerprint': PRIVATE})
        repo.set_control('not_public', {'status': PRIVATE})
    queries = _trace(monkeypatch)
    data = public.load_public_data(public_db, page='시스템·설정')
    assert data['status'] == 'READY'
    assert set(data['system']) == {'warmup', 'news', 'llm', 'retention'}
    assert data['system']['retention'] == {'status': 'COMPLETE', 'code': 'AVAILABLE',
        'updated_at': NOW.isoformat(), 'finished_at': NOW.isoformat(), 'scanned': 12, 'deleted': 10}
    selects = [query for query in queries if query.startswith('SELECT')]
    assert len(selects) == 1 and 'LIMIT 4' in selects[0]
    for field in ('account_seq', 'message', 'tables', 'budget', 'credential_fingerprint', 'not_public'):
        assert field not in selects[0] and field not in json.dumps(data)
    assert PRIVATE not in json.dumps(data)


def test_system_rejects_unknown_text_and_invalid_counts(public_db):
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        repo.set_control('llm_provider_health', {'status': PRIVATE, 'code': PRIVATE,
            'updated_at': PRIVATE, 'finished_at': PRIVATE, 'scanned': -1, 'deleted': 'NaN'})
        repo.set_control('data_retention_v1', {'scanned': True, 'deleted': 2.5})
    data = public.load_public_data(public_db, page='시스템·설정')
    assert data['system']['llm'] == {'status': 'UNKNOWN', 'code': 'UNKNOWN', 'updated_at': None,
        'finished_at': None, 'scanned': None, 'deleted': None}
    assert data['system']['retention']['scanned'] is None
    assert data['system']['retention']['deleted'] is None
    assert PRIVATE not in json.dumps(data)


def test_news_analysis_is_bounded_and_does_not_read_reason_or_raw_body(public_db, monkeypatch):
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        for index in range(35):
            repo.import_record('news_analysis', {'ticker': 'AAPL', 'sentiment': 'positive',
                'analyzed_at': NOW.isoformat(), 'primary_verified': True, 'reason': PRIVATE,
                'events': [{'evidence': PRIVATE}], 'error': PRIVATE, 'raw_response': PRIVATE,
                'provenance': PRIVATE}, 'analysis-' + str(index))
    queries = _trace(monkeypatch)
    data = public.load_public_data(public_db, page='뉴스·LLM')
    assert data['status'] == 'READY' and len(data['analyses']) == 30
    assert data['analyses'][0] == {'symbol': 'AAPL', 'sentiment': 'POSITIVE',
        'analyzed_at': NOW.isoformat(), 'verified': True}
    assert data['news'] and PRIVATE not in json.dumps(data)
    selects = [query for query in queries if query.startswith('SELECT')]
    assert len(selects) == 2 and all('LIMIT 30' in query for query in selects)
    for field in ('$.reason', '$.events', '$.error', '$.raw_response', '$.provenance'):
        assert all(field not in query for query in selects)


def test_news_analysis_rejects_unknown_classifier_and_verification_text(public_db):
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        repo.import_record('news_analysis', {'ticker': 'AAPL', 'sentiment': PRIVATE,
            'analyzed_at': PRIVATE, 'primary_verified': PRIVATE}, 'analysis')
        repo.import_record('news_analysis', {'ticker': PRIVATE, 'sentiment': 'POSITIVE'}, 'private-symbol')
    data = public.load_public_data(public_db, page='뉴스·LLM')
    assert data['analyses'] == [{'symbol': 'AAPL', 'sentiment': 'UNKNOWN',
        'analyzed_at': None, 'verified': False}]
    assert PRIVATE not in json.dumps(data)


@pytest.mark.parametrize('page, failed_read, kept', [
    ('대시보드', '_assessments', 'focus'), ('대시보드', '_benchmark_rows', 'focus'),
    ('뉴스·LLM', '_analyses', 'news')])
def test_partial_query_failure_keeps_already_projected_safe_data(public_db, monkeypatch, page, failed_read, kept):
    def fail(repo):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(public, failed_read, fail)
    data = public.load_public_data(public_db, page=page)
    assert data['status'] == 'PARTIAL' and data['available'] and data['connected']
    assert data[kept] and PRIVATE not in json.dumps(data)
    if failed_read == '_assessments':
        assert data['focus'][0]['stage'] is None


def test_public_benchmark_preserves_reconnection_segments_and_legacy_points(public_db):
    millis = int(NOW.timestamp() * 1000)
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        repo.set_control('benchmark_trade_view_v1', {'session_points': {'SPY': [
            [millis - 180000, '600', 1], [millis - 120000, '601', 2],
            [millis - 60000, '602'], [millis, '603', PRIVATE]]}})
    data = public.load_public_data(public_db)
    spy = data['benchmarks'][0]
    assert spy['points'] == [[millis - 180000, 600.0], [millis - 120000, 601.0],
        [millis - 60000, 602.0], [millis, 603.0]]
    assert spy['segments'] == [1, 2, None, None]
    assert PRIVATE not in json.dumps(data)


def test_mysql_detail_projections_have_namespace_bounds_and_only_fixed_fields(monkeypatch):
    queries = []

    def capture(repo, sql, params):
        queries.append((sql, params))
        return []

    monkeypatch.setattr(public, '_execute', capture)
    repo = SimpleNamespace(backend='mysql', namespace='live-test-only')
    assert public._analyses(repo) == [] and public._system(repo) == {}
    assert all('namespace=%s' in sql and params[0] == repo.namespace for sql, params in queries)
    news_sql = queries[0][0]
    assert 'FORCE INDEX (ix_namespace_seq)' in news_sql and 'ORDER BY seq DESC LIMIT 30' in news_sql
    assert 'name IN (%s,%s,%s,%s)' in queries[1][0] and 'LIMIT 4' in queries[1][0]
    assert queries[1][1][1:] == tuple(public.SYSTEM_CONTROLS)
    assert all('SELECT payload' not in sql and 'JSON_UNQUOTE' in sql for sql, _ in queries)
