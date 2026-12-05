"""희소한 유료 요청을 찾으려고 화면에서 감사 이력 전체를 읽지 않는다."""
from contextlib import closing, nullcontext
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from sessionquant.database import llm_attempt_index as index
from sessionquant.database.repository import Repository
from sessionquant.news.diagnostics import summarize_news


NOW = datetime(2026, 12, 5, 3, tzinfo=timezone.utc)


def request(identity, attempted=True):
    return {'id': identity, 'llm_call_id': identity if attempted else None,
            'network_attempted': attempted, 'status': 'SUCCEEDED' if attempted else 'CACHE_HIT',
            'request_started_at': NOW.isoformat()}


def test_sqlite_window_marks_unread_older_requests_and_keeps_exact_audit(tmp_path):
    with closing(Repository(tmp_path / 'window.db', backend='sqlite')) as repo:
        repo.record('llm_calls', request('older'))
        for n in range(150):
            repo.record('llm_calls', request('skip-' + str(n), False))
        repo.record('llm_calls', request('newer'))
        window = repo.recent_llm_attempt_window(10, scan_limit=100)
        assert [row['id'] for row in window['rows']] == ['newer']
        assert window['selection_complete'] is False and window['source_rows'] == 100
        assert [row['id'] for row in repo.recent_llm_attempts(10)] == ['older', 'newer']
        assert repo.recent_llm_attempt_window(1, scan_limit=100)['selection_complete'] is True
        wider = repo.recent_llm_attempt_window(10, scan_limit=200)
        assert wider['selection_complete'] is True
        assert [row['id'] for row in wider['rows']] == ['older', 'newer']


def test_bounded_source_never_calls_legacy_or_reads_unselected_json(monkeypatch):
    calls = []
    monkeypatch.setattr(index, 'trigger_signature', lambda _: None)
    monkeypatch.setattr(index, '_legacy', lambda *a: pytest.fail('전체 감사 스캔으로 돌아갔습니다.'))
    def execute(sql, params, **kwargs):
        calls.append((sql, params))
        if sql.startswith('SELECT seq FROM'):
            return [(n,) for n in range(1001, 0, -1)]
        assert 'FORCE INDEX (PRIMARY)' in sql and 'seq IN (' in sql
        assert params == ('mine', *range(1001, 1, -1), 50)
        return [(1001, json.dumps(request('latest')))]
    repo = SimpleNamespace(namespace='mine', transaction=nullcontext, _execute=execute, _decode=json.loads)
    result = index.recent_window(repo, 50)
    assert result['selection_complete'] is False
    assert result['rows'] == [request('latest')]
    assert len(calls) == 2
    assert calls[0][1] == ('mine', 1001) and 'JSON_' not in calls[0][0]
    assert calls[1][1][1] == 1001 and calls[1][1][-2] == 2


@pytest.mark.parametrize('result', [None, []])
def test_verified_index_and_stale_fallback_do_not_use_legacy(monkeypatch, result):
    signature = 'verified'
    monkeypatch.setattr(index, 'trigger_signature', lambda _: signature)
    monkeypatch.setattr(index, '_indexed', lambda *a: result)
    monkeypatch.setattr(index, '_legacy', lambda *a: pytest.fail('전체 감사 스캔 금지'))
    receipt = {'complete': True, 'version': 1, 'namespace': 'mine', 'trigger_signature': signature}
    queries = []
    repo = SimpleNamespace(namespace='mine', transaction=nullcontext, get_control=lambda _: receipt,
        _execute=lambda *a, **kw: queries.append(a) or [], _decode=json.loads)
    window = index.recent_window(repo, 10)
    assert window['rows'] == [] and window['selection_complete'] is True
    assert bool(queries) is (result is None)
    assert window['source'] == ('BOUNDED_SOURCE' if result is None else 'VERIFIED_INDEX')


@pytest.mark.parametrize('limit,scan_limit', [(0,1000), (True,1000), (501,1000), (100,99), (10,2001), (10,True)])
def test_window_rejects_unbounded_or_invalid_limits(limit, scan_limit):
    with pytest.raises(ValueError):
        index.recent_window(None, limit, scan_limit=scan_limit)


def test_partial_empty_requests_never_claim_no_requests_or_complete_zero():
    window = {'rows': [], 'selection_complete': False, 'source_rows': 1000, 'scan_limit': 1000}
    report = summarize_news([], [], network_calls=[], request_window=window, now=NOW)
    assert report['scope']['request_selection_complete'] is False
    assert report['scope']['requests_may_be_truncated'] is True
    assert report['scope']['request_scan_limit'] == 1000
    assert '이전 요청 기록은 미확인' in report['message']
    assert '생성 요청은 없습니다' not in report['message']
    assert '기록이 없습니다' not in report['message']


def test_partial_requests_keep_known_success_but_mark_minimum_scope():
    rows = [request('known')]
    report = summarize_news([], [], network_calls=rows,
        request_window={'selection_complete': False}, now=NOW)
    assert report['counts']['validated_responses'] == 1
    assert report['scope']['request_selection_complete'] is False
    assert '검증을 통과' in report['message'] and '조회 미완료' in report['message']


def render_incomplete_news():
    from types import SimpleNamespace
    from sessionquant.dashboard.news_panel import render_news_diagnostics
    from sessionquant.news.diagnostics import summarize_news
    report = summarize_news([], [], network_calls=[], request_window={'selection_complete': False})
    render_news_diagnostics(SimpleNamespace(news_flow=report, news_status={},
        tables={'news_ingestions': [], 'news_enrichments': []}))


def test_partial_news_ui_uses_unknown_instead_of_zero_requests():
    from streamlit.testing.v1 import AppTest
    app = AppTest.from_function(render_incomplete_news, default_timeout=30).run()
    assert not app.exception
    values = {item.label: item.value for item in app.metric}
    assert values['기사 수신'] == '0'
    for label in ('LLM 요청 시도', '응답 검증 통과', '요청 실패·검증 거부'):
        assert values[label] == '미확인'
    captions = '\n'.join(item.value for item in app.caption)
    assert '처리 중/결과 미확인 미확인' in captions
    assert '0건이 아닙니다' in captions
    assert not any('생성 요청이 없습니다' in item.value for item in app.info)


def test_home_partial_summary_does_not_claim_zero_completed_analysis():
    from sessionquant.dashboard.operations_overview import operation_cards
    from sessionquant.dashboard.session_app import DashboardData, build_view
    data = DashboardData(news_flow=summarize_news([], [], network_calls=[],
        request_window={'selection_complete': False}, now=NOW))
    ai = operation_cards(data, build_view(data, NOW), NOW)[-1]
    assert ai['value'] == '이전 기록 미확인' and ai['warning'] is True
    assert '0건' not in ai['value'] + ai['detail']
