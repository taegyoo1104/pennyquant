"""공통 체결 카드는 실계좌의 실제 부분 체결을 모의 체결로 표시하지 않는다."""
from copy import deepcopy

from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.trade_cards import trade_cards_html


def test_live_partial_execution_displays_only_filled_quantity_and_broker_confirmation():
    row = {'symbol':'NVDA', 'side':'buy', 'qty':'0.03', 'price':'140.50',
           'timestamp':'2026-12-04T15:45:00+00:00', 'execution_mode':'live',
           'fill_model_version':'toss_actual_v1', 'buy_fill_timing':'submission_quote'}
    original = deepcopy(row)
    html = trade_cards_html([row], execution_mode='live')
    assert '0.03주' in html and '$140.50' in html and '$4.22' in html
    assert '증권사 확인 체결' in html and '모의' not in html
    assert row == original


def test_paper_trade_card_keeps_its_submission_quote_assumption():
    row = {'symbol':'NVDA', 'side':'buy', 'qty':'0.03', 'price':'140.50',
           'timestamp':'2026-12-04T15:45:00+00:00', 'buy_fill_timing':'submission_quote'}
    html = trade_cards_html([row])
    assert '주문 시점 호가 기준 모의 체결' in html
    assert '증권사 확인 체결' not in html


def test_live_empty_history_and_return_to_populated_pages_do_not_claim_paper_execution():
    app = AppTest.from_string('''
import streamlit as st
from sessionquant.dashboard.session_app import DashboardData
from sessionquant.dashboard.trade_cards import render_trade_history
data = DashboardData()
if not st.checkbox('체결 기록 없음', key='empty'):
    data.tables['executions'] = [
        {'id':str(i), 'symbol':'NVDA', 'side':'buy', 'qty':'0.03', 'price':'140.50',
         'timestamp':'2026-12-04T15:45:00+00:00', 'execution_mode':'live',
         'fill_model_version':'toss_actual_v1'} for i in range(31)]
render_trade_history(data, execution_mode='live')
''').run()
    assert not app.exception
    app.selectbox(key='trade_home_executions_page').set_value(3).run()
    app.checkbox(key='empty').check().run()
    assert not app.exception and not app.selectbox
    assert [item.value for item in app.info] == ['현재 실계좌 전략 장부에서 조회된 체결 기록이 없습니다.']
    assert '모의' not in '\n'.join(item.value for item in [*app.markdown, *app.info, *app.caption])
    app.checkbox(key='empty').uncheck().run()
    assert not app.exception
    assert app.selectbox(key='trade_home_executions_page').value == 1


def test_paper_empty_history_keeps_existing_message():
    app = AppTest.from_string('''
from sessionquant.dashboard.session_app import DashboardData
from sessionquant.dashboard.trade_cards import render_trade_history
render_trade_history(DashboardData())
''').run()
    assert not app.exception
    assert [item.value for item in app.info] == ['현재 모의 장부에서 조회된 체결 기록이 없습니다.']
