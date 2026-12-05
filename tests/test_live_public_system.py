"""공개 운영 집계는 고정 필드만 읽고 미확인과 실제 0건을 구분한다."""
from contextlib import closing
import json

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard import live_public_system as public
from sessionquant.database.repository import Repository

STAMP = '2026-12-05T03:14:59.123456+00:00'
PRIVATE = 'PRIVATE_ACCOUNT_SECRET_BODY_8731249'


def populate(repo):
    repo.set_control('startup_data_warmup_v1', {'status': 'PARTIAL', 'updated_at': STAMP,
        'cutoff_at': STAMP, 'completed_tasks': 12, 'required_tasks': 15, 'complete_tasks': 10,
        'received_pages': 22, 'reused_history_tasks': 6, 'deferred_history_tasks': 2,
        'history_ready_count': 4, 'history_excluded_count': 1, 'message': PRIVATE, 'issues': [PRIVATE]})
    repo.set_control('data_retention_v1', {'status': 'PARTIAL', 'started_at': STAMP, 'finished_at': STAMP,
        'scanned': 120, 'deleted': 100, 'errors': [PRIVATE], 'path': PRIVATE,
        'observability': {'backlog_status': 'UNKNOWN', 'stop_reason': 'TIME_LIMIT', 'error': PRIVATE},
        'tables': {'research_events': {'scanned': 110, 'deleted': 100, 'complete': False,
            'error': {'message': PRIVATE}, 'observation': {'eligible_rows_min': 0, 'backlog_exact': False}},
            'news_events': {'scanned': 10, 'deleted': 0, 'complete': True,
                'observation': {'backlog_status': 'CLEAR', 'eligible_rows_min': 0, 'backlog_exact': True}},
            PRIVATE: {'scanned': 912345, 'message': PRIVATE}}, 'unused': PRIVATE * 20000})
    # 집계 상태의 복사본은 오래되었고 실제 수집기가 직접 쓰는 별도 schedule이 최신이다.
    repo.set_control('session_news_status', {'status': 'AVAILABLE', 'updated_at': STAMP,
        'budget': {'spent': PRIVATE}, 'issues': [PRIVATE],
        'schedule': {'alpaca': {'status': 'PROVIDER_HTTP_ERROR', 'last_count': 999}}})
    repo.set_control('news_provider_schedule_v1', {'alpaca': {'status': 'FETCHED',
        'last_attempt_at': STAMP, 'last_success_at': STAMP, 'calls': 7, 'last_count': 3,
        'last_error': PRIVATE, 'token': PRIVATE}, 'macro:official': {'status': 'NO_NEW_ARTICLES', 'calls': 1, 'last_count': 0},
        'rss:https://private.example/' + PRIVATE: {'status': PRIVATE, 'calls': 2}})
    repo.set_control('llm_provider_health', {'code': 'AVAILABLE', 'updated_at': STAMP, 'raw_response': PRIVATE})
    repo.set_control('actual_account_snapshot', {'cash': PRIVATE, 'holdings': PRIVATE})


@pytest.fixture
def system_db(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    path = tmp_path / 'system.db'
    with closing(Repository(path, backend='sqlite')) as repo:
        populate(repo)
    public._snapshot.clear()
    yield path
    public._snapshot.clear()


def test_system_projection_is_bounded_read_only_and_uses_latest_schedule(system_db, monkeypatch):
    queries = []
    original = Repository.__init__
    def connect(repo, *args, **kwargs):
        assert kwargs == {'initialize': False, 'dashboard': True}
        original(repo, *args, **kwargs)
        repo.db.set_trace_callback(queries.append)
    monkeypatch.setattr(Repository, '__init__', connect)
    data = public.load_public_system(system_db)
    assert data['status'] == 'READY' and data['loaded'] == ['warmup', 'retention', 'news', 'llm']
    assert data['warmup']['completed_tasks'] == 12
    assert data['retention']['deleted'] == 100 and len(data['retention']['tables']) == 2
    assert data['news']['providers'][0]['status'] == 'FETCHED'
    assert data['news']['providers'][0]['last_count'] == 3
    assert PRIVATE not in json.dumps(data)
    selects = [sql for sql in queries if sql.startswith('SELECT')]
    assert len(selects) == 5 and all('LIMIT 1' in sql for sql in selects)
    for sql in selects:
        assert 'SELECT payload' not in sql and 'json_each' not in sql
        for forbidden in ('$.message', '$.errors', '$.issues', '$.budget', '$.raw_response', '$.positions', 'actual_account_snapshot'):
            assert forbidden not in sql
    assert not any(sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ')) for sql in queries)


def test_invalid_values_are_unknown_and_never_raw_text(system_db):
    with closing(Repository(system_db, backend='sqlite', initialize=False)) as repo:
        repo.set_control('startup_data_warmup_v1', {'status': PRIVATE, 'updated_at': PRIVATE,
            'completed_tasks': True, 'required_tasks': -1, 'history_ready_count': '912345'})
        repo.set_control('llm_provider_health', {'code': PRIVATE})
    data = public.load_public_system(system_db)
    assert data['warmup']['status'] == 'UNKNOWN' and data['warmup']['updated_at'] is None
    assert data['warmup']['completed_tasks'] is None and data['warmup']['required_tasks'] is None
    assert data['warmup']['history_ready_count'] is None
    assert data['llm']['status'] == 'UNKNOWN'
    assert PRIVATE not in json.dumps(data)


def test_public_system_uses_existing_sections_without_raw_messages(system_db):
    app = AppTest.from_string('from sessionquant.dashboard.live_public_system import render_public_system\n'
                             f'render_public_system({str(system_db)!r})').run(timeout=30)
    assert not app.exception
    assert {'자료 보관·정리', '자료 준비', '뉴스 수집 상태', 'AI 연결 상태'} <= {row.value for row in app.subheader}
    assert len(app.dataframe) == 3
    table = app.dataframe[0].value.set_index('자료')
    assert table.loc['매매 재현·연구 기록', '남은 정리 대상'] == '미확인'
    assert table.loc['기업 뉴스', '남은 정리 대상'] == '0행'
    payload = b'\n'.join(node.proto.SerializeToString() for node in app if getattr(node, 'proto', None))
    assert PRIVATE.encode() not in payload and b'14:59' not in payload and b'.123456' not in payload
    assert not app.json and not app.get('download_button') and not app.button


def test_partial_system_preserves_completed_section_and_does_not_claim_empty(system_db, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('mysql://private:' + PRIVATE)
    monkeypatch.setattr(public, '_retention', broken)
    data = public.load_public_system(system_db)
    assert data['status'] == 'PARTIAL' and data['loaded'] == ['warmup']
    assert data['warmup']['completed_tasks'] == 12
    assert PRIVATE not in json.dumps(data)
    monkeypatch.setattr(public, 'read_public_system', lambda _: data)
    app = AppTest.from_string('from sessionquant.dashboard.live_public_system import render_public_system\n'
                             "render_public_system('unused.db')").run(timeout=30)
    assert not app.exception and len(app.dataframe) == 1
    assert any('조회하지 못했습니다' in row.value for row in app.info)
    assert not any('저장된 기록이 없습니다' in row.value for row in app.info)


def test_system_cache_is_scoped_to_database_identity(system_db, monkeypatch):
    calls = []
    def load(path):
        import os
        calls.append(os.environ['SQ_DB_NAMESPACE'])
        return {'scope': calls[-1]}
    monkeypatch.setattr(public, 'load_public_system', load)
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'first')
    assert public.read_public_system(system_db) == {'scope': 'first'}
    assert public.read_public_system(system_db) == {'scope': 'first'}
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'second')
    assert public.read_public_system(system_db) == {'scope': 'second'}
    assert calls == ['first', 'second']
