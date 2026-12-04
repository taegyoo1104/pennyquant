"""실계좌의 시스템·매매 페이지를 실제 로그인과 제한된 장부 조회로 확인한다."""
from contextlib import closing
from datetime import datetime, timezone
import json

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository


PASSWORD = 'live system and trades page password'
PRIVATE_ALERT = '관리자 전용 보관 점검 경고'
RAW_BODY = 'HIDDEN_FULL_RECOVERY_OR_PIPELINE_BODY'


def page_text(app):
    groups = ('caption', 'markdown', 'info', 'warning', 'error', 'success', 'text', 'json')
    rows = [str(item.value) for name in groups for item in getattr(app, name)]
    rows.extend(frame.value.to_string() for frame in app.dataframe)
    return '\n'.join(rows)


@pytest.fixture
def live_pages(tmp_path, monkeypatch):
    from sessionquant.dashboard import access, session_app

    path = tmp_path / 'live-pages.db'
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DB', str(path))
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    access._ATTEMPTS.clear()
    stamp = datetime.now(timezone.utc).isoformat()
    with closing(Repository(path, backend='sqlite')) as repo:
        from sessionquant.trading_controls import begin_session
        begin_session(repo, mode='live', account_seq=123456,
                      now=datetime.fromisoformat(stamp))
        repo.set_control('runtime_kind', 'live_strategy')
        repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 123456})
        repo.set_control('sessionquant_context', {
            'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple',
            'updated_at': stamp, 'account': {'equity': '100', 'cash': '100', 'realized_pnl': '0'},
        })
        repo.save_state({'environment': 'LIVE_LOCAL', 'strategy': 'pullback_simple',
            'broker': {'mode': 'live', 'account_seq': 123456, 'cash': '100', 'positions': {},
                       'settings': {'initial_cash': '100', 'max_positions': 3, 'preferred_positions': 3},
                       'orders': {'old': {'raw': RAW_BODY * 30000}}, 'fills': [{'raw': RAW_BODY * 30000}]}})
        repo.import_record('alerts', {'id': 'visible-alert', 'timestamp': stamp,
            'level': 'WARNING', 'message': PRIVATE_ALERT}, 'visible-alert')
        repo.import_record('pipeline_status', {'id': 'pipeline', 'timestamp': stamp,
            'kind': 'risk_decision', 'approved': False, 'symbol': 'NVDA',
            'raw': RAW_BODY * 30000}, 'pipeline')
        repo.import_record('orders', {'client_id': 'accepted-live-order', 'symbol': 'NVDA',
            'side': 'buy', 'status': 'accepted', 'execution_mode': 'live',
            'created_at': stamp, 'filled_qty': '0', 'qty': '0.1', 'amount': '14',
            'reason': '반등 확인', 'unfilled_reason': 'broker_pending'}, 'accepted-live-order')

    reads = []
    original_load = session_app.load_database
    original_recent = Repository.recent
    original_summary = Repository.recent_pipeline_summary

    def read_page(*args, **kwargs):
        assert access.is_admin(), '인증 전 개인 장부를 조회했습니다.'
        reads.append(('page', kwargs.get('page')))
        return original_load(*args, **kwargs)

    def recent(repo, kind, limit=2000):
        reads.append(('recent', kind, limit))
        assert kind not in {'market_bars', 'research_events', 'llm_calls'}
        assert type(limit) is int and 0 < limit <= 2000
        return original_recent(repo, kind, limit=limit)

    def summary(repo, limit=100):
        result = original_summary(repo, limit=limit)
        reads.append(('pipeline_summary', limit, len(json.dumps(result))))
        assert RAW_BODY not in json.dumps(result)
        return result

    def forbid_full_history(*args, **kwargs):
        pytest.fail('페이지 표시가 전체 복구 장부 또는 전체 테이블을 읽었습니다.')

    monkeypatch.setattr(session_app, 'load_database', read_page)
    monkeypatch.setattr(Repository, 'recent', recent)
    monkeypatch.setattr(Repository, 'recent_pipeline_summary', summary)
    monkeypatch.setattr(Repository, 'load_state', forbid_full_history)
    monkeypatch.setattr(Repository, 'all', forbid_full_history)
    yield path, reads
    access._ATTEMPTS.clear()


def authenticated_page(token):
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()',
                             default_timeout=20)
    app.query_params['page'] = token
    app.run()
    assert not app.exception and PRIVATE_ALERT not in page_text(app)
    app.text_input(key='sq_admin_password').set_value(PASSWORD)
    next(button for button in app.button if button.label == '로그인').click().run()
    return app


@pytest.mark.parametrize('page,token', [('시스템·설정', 'system'), ('매매 내역', 'trades')])
@pytest.mark.parametrize('leave', ['logout', 'expired'])
def test_private_pages_use_real_login_and_remove_content_after_logout_or_expiry(live_pages, page, token, leave):
    from sessionquant.dashboard import access

    _, reads = live_pages
    app = authenticated_page(token)
    assert not app.exception
    assert app.radio(key='dashboard_page').value == page
    assert PRIVATE_ALERT in page_text(app)
    assert '모의' not in page_text(app)
    assert RAW_BODY not in page_text(app)
    assert ('page', page) in reads
    app.toggle(key='dashboard_raw_data').set_value(True).run()
    assert not app.exception and RAW_BODY not in page_text(app)
    before = len(reads)
    if leave == 'logout':
        app.button(key='sq_logout').click().run()
    else:
        expiry, signature = app.session_state[access._GRANT]
        app.session_state[access._GRANT] = (expiry - access.SESSION_SECONDS - 1, signature)
        app.run()
    assert not app.exception
    assert len(reads) == before
    assert PRIVATE_ALERT not in page_text(app) and RAW_BODY not in page_text(app)
    assert not app.get('download_button') and not app.json
    assert not any(item.key == 'dashboard_raw_data' for item in app.toggle)


def test_system_page_queries_compact_pipeline_and_trades_keep_acceptance_separate(live_pages):
    _, reads = live_pages
    app = authenticated_page('system')
    assert not app.exception
    summaries = [item for item in reads if item[0] == 'pipeline_summary']
    assert summaries and all(limit <= 100 and size < 4096 for _, limit, size in summaries)
    assert not any(item[:2] == ('recent', 'pipeline_status') for item in reads)
    assert not any(item[0] == 'recent' and item[1] in {'orders', 'executions', 'positions'} for item in reads)
    assert app.session_state['dashboard_auto_refresh'] is True
    assert any('수동으로 갱신' in item.value for item in app.caption)

    app.radio(key='dashboard_page').set_value('매매 내역').run()
    assert not app.exception
    orders = next(frame.value for frame in app.dataframe if '주문 ID' in frame.value.columns)
    row = orders.loc[orders['주문 ID'] == 'accepted-live-order'].iloc[0]
    assert row['상태'] == '접수 · 체결 확인 중'
    assert row['체결 수량'] == '0'
    assert '현재 실계좌 전략 장부에서 조회된 체결 기록이 없습니다.' in page_text(app)
    assert '모의' not in page_text(app) and RAW_BODY not in page_text(app)
    assert app.button(key='trading-start').disabled
    assert app.button(key='trading-stop').disabled
    app.radio(key='dashboard_page').set_value('시스템·설정').run()
    assert not app.exception and PRIVATE_ALERT in page_text(app)
