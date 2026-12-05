"""공개 뉴스의 각 탭은 제한된 시장 투영만 읽고 모르는 과거 기록을 0으로 만들지 않는다."""
from datetime import datetime, timezone
from contextlib import closing
import json

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository
from sessionquant.dashboard import live_public_news as news

PRIVATE = 'PRIVATE_ACCOUNT_AND_KEY_872619'


@pytest.fixture
def news_db(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    path = tmp_path/'news.db'
    now = datetime.now(timezone.utc).isoformat()
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.import_record('macro_news', {'title': 'Federal Reserve statement', 'published_at': now,
            'url': 'https://federalreserve.gov/test?token=secret', 'topic': 'us_monetary_policy',
            'body': PRIVATE, 'raw_response': PRIVATE}, 'macro1')
        repo.import_record('macro_analysis', {'topic': 'us_monetary_policy', 'direction': 'NEUTRAL',
            'analyzed_at': now, 'reason': PRIVATE, 'account': PRIVATE}, 'analysis1')
        repo.import_record('llm_calls', {'network_attempted': True, 'status': 'SUCCEEDED',
            'request_started_at': now, 'input_tokens': 100, 'output_tokens': 20,
            'cost_usd': PRIVATE, 'system_prompt': PRIVATE, 'normalized_result': {'reason': PRIVATE}}, 'call1')
        repo.import_record('news_ingestions', {'received_at': now, 'reason': PRIVATE}, 'receipt1')
    return path


def test_macro_tab_reads_market_fields_and_never_original_analysis_or_secrets(news_db, monkeypatch):
    statements = []
    connect = Repository.__init__
    def tracked(repo, *args, **kwargs):
        connect(repo, *args, **kwargs)
        repo.db.set_trace_callback(statements.append)
    monkeypatch.setattr(Repository, '__init__', tracked)
    result = news.load_news_data(news_db, section='경제·정치·국제정세')
    assert result['status'] == 'READY' and result['loaded'] == ['news', 'analyses']
    assert result['news'][0]['url'] == 'https://federalreserve.gov/test'
    assert result['analyses'][0]['sentiment'] == 'NEUTRAL'
    assert PRIVATE not in json.dumps(result)
    reads = [sql for sql in statements if sql.startswith('SELECT')]
    assert len(reads) == 2 and all('LIMIT 30' in sql for sql in reads)
    assert not any(text in ' '.join(reads) for text in ('SELECT payload', '$.reason', '$.account', '$.body', 'system_prompt'))


def test_usage_tab_projects_only_counts_tokens_without_costs(news_db):
    result = news.load_news_data(news_db, section='LLM 사용량')
    assert result['status'] == 'READY'
    assert result['calls']['attempts'] == 1 and result['calls']['succeeded'] == 1
    assert result['calls']['input_tokens'] == 100 and result['calls']['output_tokens'] == 20
    assert result['receipts'] == {'count': 1, 'complete': True}
    assert PRIVATE not in json.dumps(result) and 'cost_usd' not in json.dumps(result)


def test_sparse_requests_are_unknown_when_outside_bounded_source_window(news_db):
    now = datetime.now(timezone.utc).isoformat()
    with closing(Repository(news_db, backend='sqlite', initialize=False)) as repo:
        for i in range(news.MAX_AUDIT + 5):
            repo.import_record('llm_calls', {'network_attempted': False, 'status': 'CACHE_HIT',
                'recorded_at': now, 'system_prompt': PRIVATE}, f'skip{i}')
    data = news.load_news_data(news_db, section='LLM 사용량')
    assert data['calls']['source_rows'] == 1000
    assert data['calls']['attempts'] == 0 and not data['calls']['complete']
    app = AppTest.from_string("""import streamlit as st
from sessionquant.dashboard.live_public_news import render_news_page
render_news_page(st.session_state['data'], section='LLM 사용량')
""")
    app.session_state['data'] = data
    app.run()
    assert not app.exception
    assert {item.label: item.value for item in app.metric}['LLM 요청 시도'] == '미확인'
    assert any('이전 요청은 미확인' in row.value for row in app.info)


@pytest.mark.parametrize('invalid', ['true', 1, 'false', {}, 'PRIVATE_ACCOUNT_AND_KEY_872619'])
def test_non_boolean_attempt_flag_is_not_counted(news_db, invalid):
    now = datetime.now(timezone.utc).isoformat()
    with closing(Repository(news_db, backend='sqlite', initialize=False)) as repo:
        repo.import_record('llm_calls', {'network_attempted': invalid, 'status': 'SUCCEEDED',
            'request_started_at': now, 'input_tokens': 900, 'output_tokens': 200}, 'invalid')
    data = news.load_news_data(news_db, section='LLM 사용량')
    assert data['calls']['attempts'] == 1


def test_partial_macro_analysis_failure_keeps_headline_and_does_not_claim_empty(news_db, monkeypatch):
    def failed(repo):
        raise RuntimeError(PRIVATE)
    monkeypatch.setattr(news, '_macro_analyses', failed)
    data = news.load_news_data(news_db, section='경제·정치·국제정세')
    assert data['status'] == 'PARTIAL' and data['loaded'] == ['news']
    app = AppTest.from_string("""import streamlit as st
from sessionquant.dashboard.live_public_news import render_news_page
render_news_page(st.session_state['data'], section='경제·정치·국제정세')
""")
    app.session_state['data'] = data
    app.run()
    assert not app.exception
    assert any('뉴스 분석을 조회하지 못했습니다' in row.value for row in app.info)
    assert not any('뉴스 분석이 아직 없습니다' in row.value for row in app.info)
    assert any('Federal Reserve statement' == row.value for row in app.text)


def test_public_news_sections_switch_without_private_reports(news_db):
    app = AppTest.from_string(f"""from sessionquant.dashboard.live_public import render_live_public
render_live_public({str(news_db)!r}, selected_page='뉴스·LLM', auto_refresh=False)
""").run(timeout=20)
    selector = app.radio(key='live_public_news_section')
    assert selector.options == ['기업 뉴스', '경제·정치·국제정세', 'LLM 사용량']
    for label in selector.options:
        app.radio(key='live_public_news_section').set_value(label).run(timeout=20)
        assert not app.exception
        assert PRIVATE not in str(app._tree)
    assert {row.label: row.value for row in app.metric}['비용·예산'] == '비공개'
