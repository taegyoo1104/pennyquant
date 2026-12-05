"""실계좌 공개 화면은 로그인·탐색·만료 경계에서도 계좌 자료를 읽지 않는다."""
from copy import deepcopy
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest


PASSWORD = 'live public dashboard test password'
PRIVATE = 'PRIVATE_ACCOUNT_AND_EXECUTION_SENTINEL'


@pytest.fixture
def public_screen(monkeypatch, tmp_path):
    from sessionquant.dashboard import access, live_public, live_public_market, public_view, session_app, shared_read
    from sessionquant.database import repository
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_DB', str(tmp_path / 'never-open-private.db'))
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    access._ATTEMPTS.clear()
    safe = {'connected': True, 'available': True, 'updated_at': '2026-12-04T12:34:56+00:00',
            'focus': [], 'benchmarks': [], 'news': [], 'status': {},
            'account': {'account_seq': PRIVATE, 'cash': PRIVATE, 'positions': PRIVATE},
            'orders': [PRIVATE], 'executions': [PRIVATE], 'raw_error': PRIVATE,
            'strategy_explanation': {'facts': PRIVATE, 'sections': {'trades': PRIVATE}}}
    read = Mock(side_effect=lambda *args, **kwargs: deepcopy(safe))
    monkeypatch.setattr(live_public, 'read_public_data', read)
    from sessionquant.dashboard import live_public_news
    monkeypatch.setattr(live_public_news, 'read_news_data', read)
    def market_read(*args, **kwargs):
        value = read(*args, **kwargs)
        return {**value, 'rows': value.get('focus', []), 'metrics': {}, 'loaded': [kwargs.get('panel')]}
    monkeypatch.setattr(live_public_market, 'read_public_market_data', market_read)
    forbidden = Mock(side_effect=AssertionError(PRIVATE))
    monkeypatch.setattr(session_app, 'load_database', forbidden)
    monkeypatch.setattr(shared_read, 'read_page', forbidden)
    monkeypatch.setattr(public_view, 'snapshot', forbidden)
    monkeypatch.setattr(repository, 'Repository', forbidden)
    yield read, forbidden
    access._ATTEMPTS.clear()


def text_content(app):
    groups = ('caption', 'markdown', 'info', 'warning', 'error', 'success', 'text', 'metric', 'json')
    values = [str(getattr(row, 'value', '')) for name in groups for row in getattr(app, name)]
    values.extend(frame.value.to_string() for frame in app.dataframe)
    return '\n'.join(values)


def assert_public(app, forbidden):
    assert not app.exception
    assert PRIVATE not in text_content(app)
    assert not app.get('download_button')
    assert not any(button.key and (button.key.startswith(('trading-', 'sell-'))
                   or button.key in {'save-openai-deposit', 'manual-credit-save'}) for button in app.button)
    assert not app.json
    forbidden.assert_not_called()


@pytest.mark.parametrize('role', ['admin', 'shared'])
def test_actual_main_browses_public_pages_without_loading_private_database(public_screen, monkeypatch, role):
    from sessionquant.dashboard.live_public import PUBLIC_PAGES
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', role)
    read, forbidden = public_screen
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=20)
    assert_public(app, forbidden)
    navigator = next(row for row in app.radio if row.options == list(PUBLIC_PAGES))
    assert '매매 내역' in navigator.options
    for page in PUBLIC_PAGES:
        app.radio(key=navigator.key).set_value(page).run(timeout=20)
        assert_public(app, forbidden)
    assert read.call_count


@pytest.mark.parametrize('role', ['admin', 'shared'])
@pytest.mark.parametrize('private_page,panel', [('매매 내역', None), ('뉴스·LLM', None),
                                              ('시장·종목', '매수 판단')])
def test_direct_renderer_never_uses_requested_private_page_or_panel(public_screen, monkeypatch,
                                                                  role, private_page, panel):
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', role)
    read, forbidden = public_screen
    source = f'''
import streamlit as st
from sessionquant.dashboard.session_app import render_dashboard
st.session_state['dashboard_raw_data'] = True
st.session_state['llm-show-saved-body'] = True
render_dashboard('private.db', selected_page={private_page!r}, panel={panel!r})
'''
    app = AppTest.from_string(source).run(timeout=20)
    assert_public(app, forbidden)
    assert not any(row.key == 'dashboard_raw_data' for row in app.toggle)
    assert read.call_count == (0 if private_page == '매매 내역' else 1)


def test_forged_navigation_and_old_admin_widget_state_do_not_restore_private_page(public_screen):
    from sessionquant.dashboard.live_public import PUBLIC_PAGES
    read, forbidden = public_screen
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()')
    app.query_params['page'] = 'trades'
    app.query_params['panel'] = 'selection'
    app.session_state['dashboard_page'] = '매매 내역'
    app.session_state['dashboard_raw_data'] = True
    app.session_state['llm-show-saved-body'] = True
    app.session_state['_dashboard_navigation'] = {'page': '매매 내역'}
    app.run(timeout=20)
    assert_public(app, forbidden)
    assert any(row.options == list(PUBLIC_PAGES) for row in app.radio)
    read.assert_not_called()
    assert any('로그인 후 확인' in row.value for row in app.info)


@pytest.mark.parametrize('page,expected', [('대시보드', 'AAPL'), ('시장·종목', 'AAPL'),
                                         ('뉴스·LLM', 'PUBLIC_NEWS_HEADLINE')])
def test_market_cards_and_news_render_allowlisted_values_without_extra_private_fields(public_screen,
                                                                                     page, expected):
    read, forbidden = public_screen
    payload = {'connected': True, 'updated_at': '2026-12-04T12:34:56+00:00',
        'focus': [{'symbol': 'AAPL', 'name': '애플', 'price': 123.45, 'change_pct': 1.23, 'focused': True,
                   'price_at': '2026-12-04T12:34:56+00:00', 'stage': 'REBOUND',
                   'evaluated_at': '2026-12-04T12:34:56+00:00', 'order_id': PRIVATE}],
        'benchmarks': [{'symbol': 'SPY', 'price': 600, 'price_at': '2026-12-04T12:34:56+00:00',
                        'points': [[1796387640000, 599], [1796387700000, 600]], 'account': PRIVATE}],
        'news': [{'title': 'PUBLIC_NEWS_HEADLINE', 'published_at': '2026-12-04T12:34:56+00:00',
                  'symbols': ['AAPL'], 'url': 'https://example.com/article', 'raw_body': PRIVATE}],
        'account': PRIVATE, 'executions': [PRIVATE]}
    read.side_effect = lambda *args, **kwargs: deepcopy(payload)
    app = AppTest.from_string(f'''
from sessionquant.dashboard.live_public import render_live_public
render_live_public('private.db', selected_page={page!r}, auto_refresh=False)
''').run(timeout=20)
    assert_public(app, forbidden)
    assert expected in text_content(app)
    assert not any('잠시 후 다시 확인' in row.value for row in app.info)


@pytest.mark.parametrize('role', ['admin', 'shared'])
@pytest.mark.parametrize('leave', ['logout', 'expired'])
def test_login_then_logout_or_expiry_removes_private_rendered_content(public_screen, monkeypatch, role, leave):
    import streamlit as st
    from sessionquant.dashboard import access, session_app
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', role)
    _, forbidden = public_screen
    def private_page(*args, **kwargs):
        assert access.is_admin()
        st.markdown(PRIVATE)
    monkeypatch.setattr(session_app, 'render_dashboard', private_page)
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=20)
    assert_public(app, forbidden)
    app.text_input(key='sq_admin_password').set_value(PASSWORD)
    next(row for row in app.button if row.label == '로그인').click().run(timeout=20)
    assert not app.exception and PRIVATE in text_content(app)
    if leave == 'logout':
        app.button(key='sq_logout').click().run(timeout=20)
    else:
        expiry, signature = app.session_state[access._GRANT]
        app.session_state[access._GRANT] = (expiry - access.SESSION_SECONDS - 1, signature)
        app.run(timeout=20)
    assert_public(app, forbidden)


def test_expired_private_fragment_restarts_app_before_old_private_content_can_remain(public_screen):
    _, forbidden = public_screen
    source = f'''
import streamlit as st
from sessionquant.dashboard.session_app import main, render_dashboard
if not st.session_state.get('_expiry_fixture_started'):
    st.session_state['_expiry_fixture_started'] = True
    st.session_state['_sq_live_private_view'] = True
    render_dashboard('private.db', selected_page='매매 내역')
    st.error({PRIVATE!r})
else:
    main()
'''
    app = AppTest.from_string(source).run(timeout=20)
    assert_public(app, forbidden)


def test_public_read_failure_uses_generic_message_without_exception_or_secret(public_screen):
    read, forbidden = public_screen
    read.side_effect = RuntimeError('password=private-key ' + PRIVATE)
    app = AppTest.from_string('from sessionquant.dashboard.session_app import main\nmain()').run(timeout=20)
    assert_public(app, forbidden)
    assert 'private-key' not in text_content(app)
    assert app.info or app.warning
