"""실계좌 홈도 기존 카드 배치를 사용하되 인증과 작은 조회 범위를 지킨다."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.session_app import DashboardData
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import begin_session


PASSWORD = 'live home layout regression password'


def visible_text(app):
    return '\n'.join(str(getattr(row, 'value', ''))
                     for kind in ('markdown', 'caption', 'text', 'info', 'warning', 'metric')
                     for row in getattr(app, kind))


@pytest.fixture
def live_home(monkeypatch, tmp_path):
    from sessionquant.dashboard import access, live_public, shared_read
    from sessionquant.dashboard import summary_panels, operations_overview

    path = tmp_path / 'live-layout.db'
    # 장중 카드 배치 검사는 실행 날짜와 무관해야 한다. 미국 자정 이후에는
    # 실제 화면이 이전 거래일 마감 자료를 사용하므로 토요일 현재 자료와 섞지 않는다.
    now = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
    class DisplayClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(operations_overview, 'datetime', DisplayClock)
    stamp = now.isoformat()
    broker = {'mode': 'live', 'account_seq': 7, 'cash': '83.45', 'equity': '103.45',
              'reserved_cash': '0', 'realized_pnl': '3.45', 'day_start_equity': '102',
              'settings': {'initial_cash': '100', 'max_positions': 3},
              'session_date': now.astimezone(ZoneInfo('America/New_York')).date().isoformat(),
              'positions': {'NVDA': {'qty': '0.1', 'avg_price': '200'}}, 'orders': {},
              'exit_intents': {}}
    state = {'environment': 'LIVE_LOCAL', 'strategy': 'pullback_simple', 'last_time': stamp,
             'broker': broker}
    with closing(Repository(path, backend='sqlite')) as repo:
        control = begin_session(repo, mode='live', account_seq=7, now=now)
        repo.set_control('runtime_kind', 'live_strategy')
        repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
        repo.set_control('live_portfolio_v1', broker)
        repo.save_state(state)
    data = DashboardData(connected=True, state=state, engine_state=control,
        context={'environment': 'LIVE_LOCAL', 'execution_mode': 'live',
                 'strategy': 'pullback_simple', 'updated_at': stamp,
                 'market_reference_symbols': ['SPY', 'QQQ', 'SOXX']},
        watchlist_state={'status': 'VALID', 'updated_at': stamp, 'items': [{
            'ticker': 'NVDA', 'focused': True, 'name': '엔비디아',
            'focus_monitor_until': (now + timedelta(minutes=30)).isoformat()}]})
    data.tables['quote_snapshots'] = [{'symbol': 'NVDA', 'bid': '200', 'ask': '200.1',
                                      'timestamp': stamp, 'received_at': stamp}]
    data.tables['executions'] = [{'id': 'confirmed-fill', 'client_id': 'confirmed-order',
        'symbol': 'NVDA', 'side': 'buy', 'qty': '0.1', 'price': '200', 'fee': '0.01',
        'timestamp': stamp, 'execution_mode': 'live', 'fill_model_version': 'toss_actual_v1'}]
    private_read = Mock(side_effect=lambda *args, **kwargs: deepcopy(data))
    monkeypatch.setattr(shared_read, 'read_page', private_read)
    monkeypatch.setattr(live_public, 'read_public_data', lambda *args, **kwargs: {
        'connected': True, 'updated_at': stamp, 'focus': [], 'benchmarks': [], 'news': []})
    monkeypatch.setattr(summary_panels, 'open_cost_repository', lambda *args, **kwargs: None)
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_DB', str(path))
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    monkeypatch.setattr('sys.argv', ['session_app.py', '--db', str(path)])
    access._ATTEMPTS.clear()
    yield data, private_read, path
    access._ATTEMPTS.clear()


def logged_in_app():
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()')
    app.run(timeout=30)
    app.text_input(key='sq_admin_password').set_value(PASSWORD)
    next(row for row in app.button if row.label == '로그인').click().run(timeout=30)
    return app


def test_authenticated_live_home_has_paper_section_order_and_confirmed_trade_cards(live_home):
    _, _, path = live_home
    app = logged_in_app()
    assert not app.exception and not app.error
    html = '\n'.join(row.value for row in app.markdown)
    sections = ['<h1>SESSIONQUANT</h1>', '<h2>시장 흐름</h2>', '<h2>집중 감시</h2>',
                '<h2>보유 종목</h2>', '<h2>매매 기록</h2>']
    assert all(section in html for section in sections)
    positions = [html.index(section) for section in sections]
    assert positions == sorted(positions)
    benchmarks = next(row.value for row in app.markdown if '<div class="sq-benchmark-grid">' in row.value)
    assert all(symbol in benchmarks for symbol in ('SPY', 'QQQ', 'SOXX'))
    assert '<div class="sq-focus-grid">' in html
    assert '<div class="sq-holdings">' in html
    assert '<article class="sq-trade">' in html
    assert not app.dataframe and not app.table
    assert '모의 체결' not in visible_text(app) and '모의 총자산' not in visible_text(app)
    assert any(metric.value == '$103.45' for metric in app.metric)
    assert any('실계좌' in row.value for row in app.markdown)
    with closing(Repository(path, backend='sqlite', initialize=False)) as repo:
        assert not repo.all('order_intents') and not repo.all('orders') and not repo.all('executions')


def test_live_home_fragments_do_not_reload_full_home_or_duplicate_news(live_home):
    _, read, _ = live_home
    app = logged_in_app()
    assert not app.exception
    assert [call.kwargs.get('panel') for call in read.call_args_list] == ['live', 'benchmarks', 'news']
    assert all(call.kwargs['page'] == '대시보드' for call in read.call_args_list)
    read.reset_mock()
    next(row for row in app.button if row.label == '화면 새로고침').click().run(timeout=30)
    assert not app.exception
    assert [call.kwargs.get('panel') for call in read.call_args_list] == ['live', 'benchmarks', 'news']


@pytest.mark.parametrize('leave', ['logout', 'expiry'])
def test_live_home_logout_or_expiry_removes_account_cards_before_private_reads(live_home, leave):
    from sessionquant.dashboard import access
    _, read, _ = live_home
    app = logged_in_app()
    assert not app.exception and '$103.45' in visible_text(app)
    read.reset_mock()
    if leave == 'logout':
        app.button(key='sq_logout').click().run(timeout=30)
    else:
        expiry, signature = app.session_state[access._GRANT]
        app.session_state[access._GRANT] = (expiry - access.SESSION_SECONDS - 1, signature)
        app.run(timeout=30)
    assert not app.exception
    assert '$103.45' not in visible_text(app)
    assert not any(row.key and row.key.startswith('trading-') for row in app.button)
    read.assert_not_called()


def test_expired_live_benchmark_fragment_restarts_app_before_reading(monkeypatch):
    import streamlit as st
    from sessionquant.dashboard import access, home_benchmarks, shared_read

    class RestartRequested(Exception):
        pass

    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setattr(access, 'is_admin', lambda: False)
    monkeypatch.setattr(st, 'fragment', lambda **kwargs: lambda fn: fn)
    rerun = Mock(side_effect=RestartRequested)
    read = Mock(side_effect=AssertionError('인증 만료 후 DB를 읽으면 안 됩니다.'))
    monkeypatch.setattr(st, 'rerun', rerun)
    monkeypatch.setattr(shared_read, 'read_page', read)
    with pytest.raises(RestartRequested):
        home_benchmarks.render_live_benchmarks('never-open.db')
    rerun.assert_called_once_with(scope='app')
    read.assert_not_called()
