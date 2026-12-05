"""실계좌 시장 세부 화면과 전략 화면의 표시·조회 범위·공개 경계를 검증한다."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository
from sessionquant.dashboard.load_plan import MARKET_SECTIONS


PRIVATE = 'PRIVATE_ACCOUNT_AND_ORDER_SENTINEL'
SCREENS = [('시장·종목', panel) for panel in MARKET_SECTIONS] + [('전략·백테스트', None)]


def visible_text(app):
    values = [str(getattr(item, 'value', ''))
              for name in ('caption', 'markdown', 'text', 'info', 'warning', 'error', 'subheader', 'metric', 'json')
              for item in getattr(app, name)]
    values.extend(frame.value.to_string() for frame in app.dataframe)
    return '\n'.join(values)


@pytest.fixture
def market_db(tmp_path, monkeypatch):
    from sessionquant.dashboard import access, live_public_data

    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_READ_ONLY', '1')
    administrator = {'logged_in': True}
    monkeypatch.setattr(access, 'is_admin', lambda: administrator['logged_in'])
    live_public_data._snapshot.clear()
    now = datetime.now(timezone.utc)
    stamp, until = now.isoformat(), (now + timedelta(minutes=5)).isoformat()
    evidence = {key: {'status': 'VERIFIED', 'value': value, 'source': 'fixture',
        'account_scope': 'FIXTURE', 'as_of_at': stamp, 'received_at': stamp, 'valid_until': until}
        for key, value in (('tradable', True), ('fractional', True), ('halted', False), ('corporate_action', False))}
    quality = {'items': [{'symbol': 'NVDA', 'observed_at': stamp, 'quote_at': stamp,
        'quote_received_at': stamp, 'eligibility_verified': True, 'quote_fresh': True,
        'eligibility': {'checked_at': stamp, 'valid_until': until, 'account_scope': 'FIXTURE',
                        'field_evidence': evidence},
        'bars': {'status': 'COMPLETE', 'five_coverage': 1, 'fifteen_coverage': 1},
        'rvol': {'status': 'VERIFIED', 'value': 1.5, 'calculated_value': 1.5},
        'rvol_required': False, 'blockers': []}]}
    path = tmp_path / 'live-pages.db'
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.save_state({'environment': 'LIVE_LOCAL', 'strategy': 'pullback_simple',
                         'broker': {'cash': '101', 'positions': {}, 'orders': {}}})
        controls = {
            'sessionquant_context': {'environment': 'LIVE_LOCAL', 'execution_mode': 'live',
                'strategy': 'pullback_simple', 'updated_at': stamp, 'account_seq': PRIVATE},
            'watchlist_dashboard_v1': {'status': 'VALID', 'updated_at': stamp,
                'universe_source': 'toss_us', 'watchlist_limit': 50, 'focus_limit': 10,
                'items': [{'ticker': 'NVDA', 'operating': True, 'focused': True,
                    'focus_monitor_until': until, 'market_cap_usd': '3000000000000',
                    'last_price': '140', 'last_price_at': stamp, 'rank': 1}]},
            'market_data_quality_v1': quality,
            'watchlist_rvol_v1': {'items': [{'symbol': 'NVDA', 'observed_at': stamp,
                'cutoff_at': stamp, 'calculated_value': 1.5, 'value': 1.5, 'reasons': []}]},
            'portfolio_selection_v1': {'evaluated_at': stamp, 'valid_until': until,
                'rows': [{'symbol': 'NVDA', 'evaluated_at': stamp, 'portfolio_status': 'BLOCKED',
                    'blockers': ['technical_signal_absent'], 'order_intent_id': PRIVATE,
                    'indicators': {'strategy_status': 'WAITING'}}]},
            'market_performance_v1': {'latest': {'observed_at': stamp, 'elapsed_seconds': 1.25,
                'phases': [{'phase': 'api_http', 'calls': 1, 'seconds': 0.5, 'max_seconds': 0.5}],
                'database': [{'operation': 'SELECT', 'table': 'pq_controls', 'calls': 1,
                    'seconds': 0.1, 'max_seconds': 0.1, 'sql': 'PRIVATE_SQL', 'password': 'PRIVATE_PASSWORD'}]}},
            'candle_delay_incidents_v1': {'version': 1, 'events': [{'at': stamp,
                'reasons': ['CANDLE_LATE'], 'affected_count': 1, 'cycle_seconds': 2,
                'phases': {}, 'symbols': [{'symbol': 'NVDA'}]}]},
            'broker_state': {'mode': 'live', 'account_seq': PRIVATE},
            'actual_account_snapshot': {'account_seq': PRIVATE},
        }
        for key, value in controls.items():
            repo.set_control(key, value)
        repo.import_record('candidates', {'symbol': 'NVDA', 'eligible': False, 'timestamp': stamp,
            'strategy': 'pullback_simple', 'blockers': ['technical_signal_absent']}, 'candidate')
        repo.import_record('quote_snapshots', {'symbol': 'SPY', 'bid': '600', 'ask': '600.2',
            'timestamp': stamp, 'received_at': stamp}, 'spy')
        day = now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
        repo.import_record('daily_performance', {'id': day, 'timestamp': stamp, 'equity': '101',
            'day_start_equity': '100', 'realized_pnl': '1', 'halted': False}, day)
        for table in ('orders', 'executions', 'system_logs', 'llm_calls', 'market_bars', 'research_events'):
            repo.import_record(table, {'id': PRIVATE, 'account_seq': PRIVATE, 'raw': PRIVATE}, PRIVATE)

    queries, paths = [], []
    original = Repository.__init__

    def connect(repo, selected_path, **kwargs):
        paths.append(str(selected_path))
        original(repo, selected_path, **kwargs)
        repo.db.set_trace_callback(queries.append)

    def no_network(*args, **kwargs):
        pytest.fail('페이지 조회 중 외부 API를 호출하면 안 됩니다.')

    monkeypatch.setattr(Repository, '__init__', connect)
    monkeypatch.setattr(httpx.Client, 'send', no_network)
    monkeypatch.setattr(httpx.AsyncClient, 'send', no_network)
    yield path, administrator, queries, paths
    live_public_data._snapshot.clear()


def screen(path, page, panel):
    return AppTest.from_string('from sessionquant.dashboard.session_app import render_dashboard\n'
        f'render_dashboard({str(path)!r}, selected_page={page!r}, panel={panel!r})',
        default_timeout=20).run()


@pytest.mark.parametrize('page,panel', SCREENS)
def test_admin_market_and_strategy_pages_render_with_bounded_read_only_queries(market_db, page, panel):
    path, _, queries, paths = market_db
    app = screen(path, page, panel)
    assert not app.exception and not app.error
    text = visible_text(app)
    assert '모의 장부' not in text and '모의매매 성과' not in text and 'Paper 거래 조건' not in text
    assert 'PRIVATE_PASSWORD' not in text and 'PRIVATE_SQL' not in text
    assert paths and set(paths) == {str(path)}
    assert not any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'CREATE', 'ALTER')) for sql in queries)
    reads = [sql for sql in queries if sql.lstrip().upper().startswith('SELECT')]
    assert len(reads) <= 12
    assert not any(f'FROM {table} ' in sql for sql in reads
                   for table in ('orders', 'executions', 'system_logs', 'llm_calls', 'market_bars', 'research_events'))
    journals = [sql for sql in reads if ' ORDER BY seq DESC ' in sql]
    assert all(' LIMIT ' in sql for sql in journals)
    if page == '전략·백테스트':
        assert '일별 실계좌 전략 성과' in text and '누적 실현손익($)은 이 실계좌 전략 장부' in text
        assert '저장된 결과만 표시' in text
    elif panel == '거래량 비교':
        assert '매수 필수 조건으로 사용하지 않습니다' in text


@pytest.mark.parametrize('page,panel', SCREENS)
def test_unauthenticated_market_subpages_and_strategy_never_load_private_sources(market_db, monkeypatch, page, panel):
    from sessionquant.dashboard import shared_read

    path, administrator, queries, _ = market_db
    administrator['logged_in'] = False

    def forbidden(*args, **kwargs):
        pytest.fail('공개 화면에서 개인 장부 읽기 경로를 사용하면 안 됩니다.')

    monkeypatch.setattr(shared_read, 'read_page', forbidden)
    app = screen(path, page, panel)
    assert not app.exception and PRIVATE not in visible_text(app)
    assert not app.get('download_button') and not app.json
    if page == '전략·백테스트':
        assert all('public_research_report' in row.proto.id for row in app.get('file_uploader'))
    else:
        assert not app.get('file_uploader')
    assert not any(button.key and button.key.startswith(('trading-', 'sell-')) for button in app.button)
    selects = [sql for sql in queries if sql.lstrip().upper().startswith('SELECT')]
    assert len(selects) <= 3
    assert all('SELECT payload' not in sql for sql in selects)
    assert not any(token in ' '.join(selects) for token in (
        'broker_state', 'actual_account_snapshot', 'order_intents', 'orders', 'executions', 'account_snapshots'))


def test_populated_quality_page_distinguishes_no_blockers_from_no_evaluation(market_db):
    path, _, _, _ = market_db
    app = screen(path, '시장·종목', '시세·품질')
    assert not app.exception
    assert next(item.value for item in app.metric if item.label == '최신 호가') == '1 / 1'
    assert not any('아직 평가한 종목이 없습니다' in item.value for item in app.info)
    assert any('기록된 입력 차단 사유가 없습니다. 매수 승인은 별도입니다.' in item.value for item in app.info)


def test_empty_quality_report_is_not_reported_as_no_input_blockers(market_db):
    path, _, _, _ = market_db
    with closing(Repository(path, backend='sqlite', initialize=False)) as repo:
        repo.set_control('market_data_quality_v1', {})
    app = screen(path, '시장·종목', '시세·품질')
    assert not app.exception
    assert any('아직 평가한 종목이 없습니다' in item.value for item in app.info)
    assert not any('기록된 입력 차단 사유가 없습니다' in item.value for item in app.info)


@pytest.mark.parametrize('valid', [True, False])
def test_live_strategy_uploaded_report_remains_read_only_and_distinct_from_account_results(market_db, monkeypatch, valid):
    import streamlit as st

    path, _, queries, _ = market_db
    report = {'report_version': 1, 'results': {'validation': {'pullback_simple': {
        'evaluation_status': 'UNKNOWN', 'diagnostic_simulation': {'total_return': 1.234567}}}},
        'actual_out_of_sample_validated': False}
    body = json.dumps(report).encode() if valid else b'{invalid json'
    uploaded = SimpleNamespace(size=len(body), getvalue=lambda: body)
    monkeypatch.setattr(st, 'file_uploader', lambda *args, **kwargs: uploaded)
    app = screen(path, '전략·백테스트', None)
    assert not app.exception
    text = visible_text(app)
    assert '일별 실계좌 전략 성과' in text
    if valid:
        assert '진단 시뮬레이션입니다. 실제 운영 성과로 확정하지 않습니다.' in text
        assert app.selectbox(key='strategy_period').value == 'validation'
    else:
        assert '지원하는 평가 보고서가 아닙니다. 값을 생성하지 않습니다.' in text
    assert not any(sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE')) for sql in queries)
