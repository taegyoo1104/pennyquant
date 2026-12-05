"""실제 저장 자료로 로그인 전후의 차트와 금융 정보 공개 경계를 검사한다."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import re

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository


NOW = datetime(2026, 12, 4, 16, 1, tzinfo=timezone.utc)
PASSWORD = 'shared dashboard privacy transition password'
PRIVATE = 'PRIVATE_FINANCIAL_INFORMATION_72394812'
HELD_SYMBOL = 'ZZPRIVATE'
ACCOUNT = 37291047


def rendered_payload(app):
    """본문뿐 아니라 표·차트·다운로드에 보내는 protobuf까지 확인한다."""
    return b'\n'.join(node.proto.SerializeToString() for node in app
                      if getattr(node, 'proto', None) is not None)


def assert_market_chart(app):
    assert not app.exception
    assert ('sq-benchmark-chart' in str(rendered_payload(app))
            or app.get('vega_lite_chart')), '저장된 시장 차트가 로그인 상태 때문에 사라졌습니다.'


def assert_private_data_hidden(app):
    assert not app.exception
    payload = rendered_payload(app)
    for value in (PRIVATE, HELD_SYMBOL, str(ACCOUNT), '91234.56', '91,234.56'):
        assert value.encode() not in payload
    assert not app.get('download_button')
    assert not app.json
    assert not any(row.key == 'dashboard_raw_data' for row in app.toggle)


@pytest.fixture
def populated_live_dashboard(tmp_path, monkeypatch):
    from sessionquant.dashboard import (access, home_benchmarks, live_public,
                                       live_public_data, live_public_market,
                                       live_public_market_data, live_public_news,
                                       operations_overview, session_app, shared_read)
    from sessionquant.trading_controls import begin_session

    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    monkeypatch.delenv('SQ_DB_NAMESPACE', raising=False)
    path = tmp_path / 'private-and-public.db'
    monkeypatch.setenv('SQ_DB', str(path))
    access._ATTEMPTS.clear()
    live_public_data._snapshot.clear()
    live_public_market_data._snapshot.clear()
    live_public_news._snapshot.clear()
    shared_read.snapshot.clear()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is None else NOW.astimezone(tz)

    for module in (home_benchmarks, live_public, live_public_data, live_public_market,
                   live_public_market_data, live_public_news, operations_overview, session_app):
        monkeypatch.setattr(module, 'datetime', Clock)

    with closing(Repository(path, backend='sqlite')) as repo:
        begin_session(repo, mode='live', account_seq=ACCOUNT, now=NOW)
        repo.set_control('runtime_kind', 'live_strategy')
        repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': ACCOUNT})
        repo.save_state({'environment': 'LIVE_LOCAL', 'broker': {
            'mode': 'live', 'account_seq': ACCOUNT, 'cash': '91234.56', 'equity': '91234.56',
            'reserved_cash': '0', 'settings': {'initial_cash': '90000'},
            'positions': {HELD_SYMBOL: {'qty': '1', 'avg_price': '123.45', 'entry_fee': '0'}},
            'orders': {'private-order': {'id': PRIVATE}}, 'fills': [{'id': PRIVATE}]}})
        repo.set_control('sessionquant_context', {
            'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple',
            'market_reference_symbols': ['SPY', 'QQQ', 'SOXX'],
            'strategy_lab': {'rows': [{'symbol': 'AAPL', 'evaluated_at': NOW.isoformat(),
                'progress': {'stage': 'REBOUND', 'five_at': NOW.replace(minute=0).isoformat(),
                             'fifteen_at': NOW.replace(minute=0).isoformat()},
                'order_intent_id': PRIVATE, 'entry_blockers': [PRIVATE]}]}})
        repo.set_control('watchlist_dashboard_v1', {'updated_at': NOW.isoformat(), 'items': [{
            'ticker': 'AAPL', 'focused': True, 'last_price': '100', 'last_price_at': NOW.isoformat(),
            'focus_monitor_until': (NOW + timedelta(minutes=10)).isoformat(),
            'qty': PRIVATE, 'profit': PRIVATE, 'entry_blockers': [PRIVATE]}]})
        ms = int(NOW.timestamp() * 1000)
        repo.set_control('benchmark_trade_view_v1', {
            'enabled': True, 'state': 'CONNECTED', 'acknowledged': True, 'updated_at': NOW.isoformat(),
            'session_points': {'SPY': [[ms - 60000, '600', 1], [ms, '601', 1]]},
            'price_samples': {'SPY': [ms, '601', 1]},
            'latest': {'SPY': {'at': ms, 'price': '601', 'segment': 1, 'received_at': NOW.isoformat()}}})
        # 전일 종가가 없어도 현재 거래일의 실제 가격 두 점은 차트로 표시해야 한다.
        repo.set_control('market_reference_view_v1', {'active_symbols': ['SPY', 'QQQ', 'SOXX'],
            'items': {'SPY': {'symbol': 'SPY', 'current_price': '601', 'event_at': NOW.isoformat(),
                             'observed_at': NOW.isoformat(), 'account': PRIVATE, 'reason': PRIVATE}}})
        for name in ('market_data_quality_v1', 'watchlist_rvol_v1'):
            repo.set_control(name, {'account': PRIVATE, 'items': [
                {'symbol': symbol, 'observed_at': NOW.isoformat(), 'status': 'VERIFIED',
                 'bars': {'status': 'COMPLETE'}, 'value': '1.23', 'reason': PRIVATE,
                 'holdings': PRIVATE, 'orders': PRIVATE, 'account': PRIVATE}
                for symbol in ('AAPL', HELD_SYMBOL)]})
        repo.set_control('market_performance_v1', {'latest': {'observed_at': NOW.isoformat(),
            'elapsed_seconds': 1.23, 'process_cpu_seconds': 0.5, 'account': PRIVATE,
            'phases': [{'phase': 'db_query', 'calls': 2, 'seconds': 0.4, 'max_seconds': 0.3,
                        'message': PRIVATE, 'account': PRIVATE}]}})
        repo.set_control('strategy_explanation_v1', {
            'status': 'SUCCEEDED', 'as_of': NOW.isoformat(), 'generated_at': NOW.isoformat(),
            'facts': {'execution_mode': 'live', 'account': PRIVATE},
            'sections': {name: {'text': PRIVATE} for name in ('market', 'strategy', 'trades')}})
        for name in ('actual_account_snapshot', 'account_monitor_status', 'portfolio_selection_v1'):
            repo.set_control(name, {'account_seq': ACCOUNT, 'message': PRIVATE, 'positions': [HELD_SYMBOL]})
        for name in ('session_news_status', 'llm_provider_health', 'data_retention_v1'):
            repo.set_control(name, {'status': 'READY', 'code': 'AVAILABLE', 'updated_at': NOW.isoformat(),
                                    'message': PRIVATE, 'raw_response': PRIVATE, 'account_seq': ACCOUNT})
        repo.import_record('news_events', {'title': 'PUBLIC_MARKET_HEADLINE', 'symbols': ['AAPL'],
            'published_at': NOW.isoformat(), 'url': 'https://example.com/news', 'raw_body': PRIVATE}, 'news')
        repo.import_record('news_analysis', {'id': 'analysis', 'symbol': 'AAPL', 'ticker': 'AAPL',
            'article_id': 'news', 'sentiment': 'POSITIVE', 'analyzed_at': NOW.isoformat(),
            'reason': PRIVATE, 'summary': PRIVATE, 'account': PRIVATE, 'raw_response': PRIVATE}, 'analysis')
        repo.import_record('macro_news', {'title': 'PUBLIC_MACRO_HEADLINE', 'topic': 'us_monetary_policy',
            'published_at': NOW.isoformat(), 'url': 'https://example.com/macro', 'raw_body': PRIVATE}, 'macro')
        repo.import_record('macro_analysis', {'topic': 'us_monetary_policy', 'direction': 'POSITIVE',
            'analyzed_at': NOW.isoformat(), 'reason': PRIVATE, 'account': PRIVATE}, 'macro-analysis')
        repo.import_record('llm_calls', {'network_attempted': True, 'status': 'SUCCEEDED',
            'request_started_at': NOW.isoformat(), 'input_tokens': 45, 'output_tokens': 67,
            'cost': '91234.56', 'prompt': PRIVATE, 'normalized_result': PRIVATE,
            'raw_response': PRIVATE, 'account': PRIVATE}, 'public-call')
        repo.import_record('news_ingestions', {'received_at': NOW.isoformat(), 'raw_response': PRIVATE}, 'receipt')
        for symbol in ('AAPL', HELD_SYMBOL):
            repo.import_record('candidates', {'symbol': symbol, 'timestamp': NOW.isoformat(),
                'strategy': 'pullback_simple', 'score': 1.23, 'regime': 'BULLISH',
                'reason': PRIVATE, 'account': PRIVATE}, 'candidate-' + symbol)
        for table in ('orders', 'executions', 'daily_performance', 'alerts', 'pipeline_status', 'system_logs'):
            repo.import_record(table, {'id': PRIVATE, 'message': PRIVATE, 'equity': '91234.56',
                                      'symbol': HELD_SYMBOL, 'timestamp': NOW.isoformat()}, PRIVATE)

    reads = []
    original = Repository.__init__

    def connect(repo, *args, **kwargs):
        original(repo, *args, **kwargs)
        repo.db.set_trace_callback(lambda sql: reads.append((access.is_admin(), sql)))

    monkeypatch.setattr(Repository, '__init__', connect)
    yield path, reads
    live_public_data._snapshot.clear()
    live_public_market_data._snapshot.clear()
    live_public_news._snapshot.clear()
    shared_read.snapshot.clear()
    access._ATTEMPTS.clear()


@pytest.mark.parametrize('leave', ['logout', 'expired'])
def test_real_login_transition_preserves_chart_and_removes_private_content(populated_live_dashboard, leave):
    from sessionquant.dashboard import access

    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=30)
    assert_private_data_hidden(app)
    assert_market_chart(app)
    app.text_input(key='sq_admin_password').set_value(PASSWORD)
    next(row for row in app.button if row.label == '로그인').click().run(timeout=30)
    assert not app.exception
    assert b'91,234.56' in rendered_payload(app)
    assert HELD_SYMBOL.encode() in rendered_payload(app)
    assert PRIVATE.encode() in rendered_payload(app)
    assert_market_chart(app)
    if leave == 'logout':
        app.button(key='sq_logout').click().run(timeout=30)
    else:
        expiry, signature = app.session_state[access._GRANT]
        app.session_state[access._GRANT] = (expiry - access.SESSION_SECONDS - 1, signature)
        app.run(timeout=30)
    assert_private_data_hidden(app)
    assert_market_chart(app)


def test_public_navigation_never_reads_financial_ledger_or_raw_ai(populated_live_dashboard):
    from sessionquant.dashboard.live_public import PUBLIC_PAGES
    from sessionquant.dashboard.load_plan import MARKET_SECTIONS, NEWS_SECTIONS

    _, reads = populated_live_dashboard
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=30)
    for page in PUBLIC_PAGES:
        navigator = next(row for row in app.radio if row.options == list(PUBLIC_PAGES))
        app.radio(key=navigator.key).set_value(page).run(timeout=30)
        assert_private_data_hidden(app)
        if page == '뉴스·LLM':
            assert b'PUBLIC_MARKET_HEADLINE' in rendered_payload(app)
            for section in NEWS_SECTIONS:
                app.radio(key='live_public_news_section').set_value(section).run(timeout=30)
                assert_private_data_hidden(app)
                if section == '경제·정치·국제정세':
                    assert b'PUBLIC_MACRO_HEADLINE' in rendered_payload(app)
                if section == 'LLM 사용량':
                    assert next(row for row in app.metric if row.label == 'LLM 요청 시도').value == '1'
        if page == '시장·종목':
            for panel in MARKET_SECTIONS:
                app.radio(key='market_detail').set_value(panel).run(timeout=30)
                assert_private_data_hidden(app)
                if panel == '시장 참고':
                    assert_market_chart(app)
    assert reads
    for admin, sql in reads:
        assert not admin
        if sql.lstrip().upper().startswith('SELECT'):
            assert not re.search(r'\b(?:FROM|JOIN)\s+[`"]?(?:pq_)?(?:engine_state|orders|executions|positions|account_snapshots|daily_performance|alerts|system_logs)\b', sql, re.IGNORECASE)
            for private_control in ('strategy_explanation_v1', 'actual_account_snapshot', 'account_monitor_status',
                                    'live_portfolio_v1', 'broker_state', 'live_strategy_identity_v1'):
                assert private_control not in sql
            for private_path in ('$.account', '$.positions', '$.orders', '$.executions', '$.reason', '$.raw_response'):
                assert private_path not in sql
        assert not sql.lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'CREATE ', 'REPLACE '))


@pytest.mark.parametrize('failed_source,query_name,expected_loaded,forbidden_empty,retained', [
    ('benchmarks', '_benchmark_rows', {'watchlist', 'assessments'},
     '저장된 시장 참고 가격이 아직 없습니다.', 'AAPL'),
    ('analyses', '_analyses', {'news'},
     '새 뉴스와 분석 기록이 준비되면 표시합니다.', 'PUBLIC_MARKET_HEADLINE'),
])
def test_partial_public_home_keeps_completed_data_without_claiming_missing_records(
        populated_live_dashboard, monkeypatch, failed_source, query_name, expected_loaded,
        forbidden_empty, retained):
    from sessionquant.dashboard import live_public_data

    path, _ = populated_live_dashboard

    def timeout(*args, **kwargs):
        raise RuntimeError('MySQL 3024 ' + PRIVATE)

    monkeypatch.setattr(live_public_data, query_name, timeout)
    page = '대시보드' if failed_source == 'benchmarks' else '뉴스·LLM'
    data = live_public_data.load_public_data(path, page=page)
    assert data['status'] == 'PARTIAL'
    assert set(data['loaded']) == expected_loaded
    assert failed_source not in data['loaded']
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=30)
    assert_private_data_hidden(app)
    payload = rendered_payload(app)
    assert retained.encode() in payload
    assert forbidden_empty.encode() not in payload
    assert '조회하지 못했습니다'.encode() in payload


def test_completed_empty_public_home_news_is_distinct_from_failed_read():
    app = AppTest.from_string('''
from sessionquant.dashboard.live_public import _home_news
_home_news({'status': 'READY', 'loaded': ['news', 'analyses'], 'news': [], 'analyses': []})
''').run(timeout=20)
    assert not app.exception
    payload = rendered_payload(app)
    assert '새 뉴스와 분석 기록이 준비되면 표시합니다.'.encode() in payload
    assert '조회하지 못했습니다'.encode() not in payload
