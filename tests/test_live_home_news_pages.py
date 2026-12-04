"""실계좌 홈과 뉴스의 모든 하위 화면을 실제 작은 장부로 탐색한다."""
from contextlib import closing
from unittest.mock import Mock

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository
from test_trade_history_environment import ledger_screen, visible_text


@pytest.mark.parametrize('page', ['대시보드', '뉴스·LLM'])
def test_live_home_and_all_news_tabs_keep_reads_bounded_and_do_not_place_orders(
        ledger_screen, monkeypatch, page):
    path, _, _ = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    forbidden_http = Mock(side_effect=AssertionError('페이지 열기로 외부 요청을 보내면 안 됩니다.'))
    monkeypatch.setattr(httpx.AsyncClient, 'request', forbidden_http)
    monkeypatch.setattr(httpx.Client, 'request', forbidden_http)
    recent_reads = []
    original = Repository.recent

    def bounded_recent(repo, kind, limit=100):
        recent_reads.append((kind, limit))
        assert kind not in {'market_bars', 'research_events'}
        assert 0 < limit <= 2000
        return original(repo, kind, limit=limit)

    monkeypatch.setattr(Repository, 'recent', bounded_recent)
    app = AppTest.from_string(
        'from sessionquant.dashboard.session_app import render_dashboard\n'
        f'render_dashboard({str(path)!r}, selected_page={page!r})').run(timeout=20)
    assert not app.exception and not app.error
    assert '모의 장부' not in visible_text(app) and '모의매매' not in visible_text(app)
    if page == '뉴스·LLM':
        for section, unused in [('기업 뉴스', 'macro_news'),
                                ('경제·정치·국제정세', 'news_events'), ('LLM 사용량', 'news_events')]:
            recent_reads.clear()
            app.radio(key='news_detail').set_value(section).run(timeout=20)
            assert not app.exception and not app.error
            assert unused not in {name for name, _ in recent_reads}
            assert '모의 체결' not in visible_text(app)
        assert any('프로그램 누적 비용' in metric.label for metric in app.metric)
    forbidden_http.assert_not_called()
    with closing(Repository(path, backend='sqlite', initialize=False)) as repo:
        for kind in ('orders', 'order_intents', 'executions', 'llm_calls'):
            assert not repo.all(kind)


def test_live_news_load_failure_is_not_a_claim_of_no_news(ledger_screen, monkeypatch):
    from sessionquant.database.dashboard_read import DashboardReadTimeout

    path, _, _ = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    original = Repository.recent

    def failed(repo, kind, limit=100):
        if kind == 'news_events':
            raise DashboardReadTimeout('PRIVATE database diagnostics')
        return original(repo, kind, limit=limit)

    monkeypatch.setattr(Repository, 'recent', failed)
    app = AppTest.from_string(
        'from sessionquant.dashboard.session_app import render_dashboard\n'
        f'render_dashboard({str(path)!r}, selected_page="뉴스·LLM")').run(timeout=20)
    assert not app.exception and app.error
    assert 'PRIVATE' not in '\n'.join(row.value for row in app.error)
    assert '기업 뉴스가 없습니다' not in visible_text(app)
    assert not app.get('download_button')
