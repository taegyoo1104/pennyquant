"""입출금이 있는 장부·부분 조회·공개 화면에서 성과와 자금 변경을 구분한다."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.capital_display import capital_amounts
from sessionquant.dashboard.capital_panel import adjustment_amount
from sessionquant.dashboard.home_returns import account_returns
from sessionquant.dashboard.performance_display import daily_performance_points, daily_performance_rows
from sessionquant.database.repository import Repository


NOW = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)


def funded_state(**changes):
    broker = {'mode':'live', 'account_seq':7, 'settings':{'initial_cash':'100'},
        'cash':'1010', 'equity':'1010', 'day_start_equity':'100', 'reserved_cash':'0',
        'session_date':'2026-12-07', 'initial_capital':'100', 'net_contributions':'1000',
        'net_pnl':'10', 'total_return':'0.10', 'daily_return':'0.10', 'daily_pnl':'10',
        'return_index':'1.10', 'capital_revision':1, 'positions':{}, **changes}
    return {'environment':'LIVE_LOCAL', 'broker':broker}


def test_deposit_does_not_appear_as_nine_hundred_percent_profit():
    state = funded_state()
    before = deepcopy(state)
    rows = account_returns(state, state['broker'], NOW, execution_mode='live')
    assert [row['value'] for row in rows] == ['+10.00%', '+10.00%']
    assert '시간가중' in rows[1]['caption']
    assert '계좌 전체 수익률과 다릅니다' in rows[1]['help']
    assert capital_amounts(state, state['broker']) == {'initial_capital':Decimal('100'),
        'net_contributions':Decimal('1000'), 'net_pnl':Decimal('10')}
    assert state == before


def test_withdrawal_changes_assets_without_erasing_prior_performance():
    state = funded_state(cash='10', equity='10', net_contributions='0', total_return='0.10', daily_return='0')
    rows = account_returns(state, state['broker'], NOW, execution_mode='live')
    assert [row['value'] for row in rows] == ['0.00%', '+10.00%']
    assert capital_amounts(state, state['broker'])['net_pnl'] == 10


@pytest.mark.parametrize('value', [None, True, 'NaN', 'Infinity', 'invalid', '1E1000001'])
def test_broken_cashflow_return_never_falls_back_to_raw_assets(value):
    state = funded_state(total_return=value, daily_return=value)
    assert [row['value'] for row in account_returns(state, state['broker'], NOW)] == ['—', '—']


def test_missing_new_summary_does_not_reinvent_legacy_return():
    state = funded_state()
    del state['broker']['total_return']
    del state['broker']['daily_return']
    assert [row['value'] for row in account_returns(state, state['broker'], NOW)] == ['—', '—']
    state['broker']['session_date'] = '2026-12-06'
    state['broker']['total_return'] = '0.10'
    assert [row['value'] for row in account_returns(state, state['broker'], NOW)] == ['—', '+10.00%']


def test_daily_csv_keeps_deposits_dollar_profit_and_return_separate():
    state = funded_state()
    row = {**state['broker'], 'id':'2026-12-07', 'timestamp':NOW.isoformat(), 'realized_pnl':'10', 'halted':False}
    points = daily_performance_points([row], NOW)
    assert points[0]['총자산'] == 1010
    assert points[0]['일간 수익률'] == 10
    shown = daily_performance_rows(points)[0]
    assert shown['순투입 자금 ($)'] == '$1,000.00'
    assert shown['입출금 제외 투자손익 ($)'] == '+$10.00'
    assert shown['일간 투자손익 ($)'] == '+$10.00'
    assert shown['일간 수익률 (%)'] == '+10.00%'
    assert shown['입출금 제외 누적 수익률 (%)'] == '+10.00%'
    assert shown['마지막 기록 (KST)'] == '2026-12-08 01:00'
    row['daily_return'] = None
    assert daily_performance_points([row], NOW)[0]['수익률 표시'] == '—'


def test_small_dashboard_projection_keeps_cashflow_summary_without_history(tmp_path):
    state = funded_state()
    state['broker']['capital'] = {'events':[{'unused':'x'*1000}]*3000}
    with closing(Repository(tmp_path/'projection.db', backend='sqlite')) as repo:
        repo.save_state(state)
        projected = repo.load_dashboard_state()
        assert len(json.dumps(projected)) < 2000
        assert projected['broker']['capital'] == {}
        assert projected['broker']['capital_revision'] == 1
        assert projected['broker']['net_contributions'] == '1000'
        assert account_returns(projected, projected['broker'], NOW) == account_returns(state, state['broker'], NOW)
        assert repo.load_state() == state


@pytest.mark.parametrize('marker', [{'capital':{'capital_revision':1}}, {'version':3}])
def test_projection_of_partial_capital_ledger_never_computes_raw_return(tmp_path, marker):
    state = {'broker':{'cash':'1010', 'equity':'1010', 'day_start_equity':'100',
        'settings':{'initial_cash':'100'}, 'session_date':'2026-12-07',
        **marker}}
    with closing(Repository(tmp_path/'partial.db', backend='sqlite')) as repo:
        repo.save_state(state)
        projected = repo.load_dashboard_state()
    assert [row['value'] for row in account_returns(projected, projected['broker'], NOW)] == ['—', '—']


def test_cumulative_chart_uses_flow_neutral_performance_and_missing_values_break_line():
    from sessionquant.dashboard.performance_display import daily_chart_spec
    spec = daily_chart_spec('누적 수익률')
    assert spec['encoding']['y']['field'] == '누적 수익률'
    assert spec['encoding']['tooltip'][1]['field'] == '누적 수익률 표시'
    assert spec['mark']['invalid'] == 'break-paths-show-domains'


@pytest.mark.parametrize('value,direction,expected', [
    ('900', '추가 배정', '900.00'), ('0.01', '배정 회수', '-0.01'), ('900.10', '추가 배정', '900.10'),
])
def test_ui_amount_parser_preserves_cents(value, direction, expected):
    assert adjustment_amount(value, direction) == expected


@pytest.mark.parametrize('value', ['', '-1', '0', '1.001', 'NaN', 'Infinity', True, '1,000', '1E3000'])
def test_ui_rejects_invalid_amount_before_enqueuing(value):
    with pytest.raises(ValueError):
        adjustment_amount(value, '추가 배정')


def panel_script(path, *, revision=1, running=False):
    return f'''
from datetime import datetime, timezone
from types import SimpleNamespace
from sessionquant.dashboard.capital_panel import render_capital_panel
data = SimpleNamespace(connected=True, error=None,
    context={{'environment':'LIVE_LOCAL','execution_mode':'live','strategy':'pullback_simple'}},
    state={{'broker':{{'initial_capital':'100','net_contributions':'100','net_pnl':'0', 'capital_revision':{revision!r}}}}},
    engine_state={{'mode':'live','run_id':'capital-run','armed':True,'running':{running!r},
        'draining':False,'heartbeat':datetime.now(timezone.utc).isoformat()}})
render_capital_panel(data, {{'account':data.state['broker'],'positions':[]}}, {str(path)!r})
'''


def test_capital_panel_does_not_reveal_finances_or_open_db_before_login(monkeypatch, tmp_path):
    from sessionquant.dashboard import access
    monkeypatch.setattr(access, 'is_admin', lambda: False)
    monkeypatch.setattr(Repository, '__init__', lambda *a, **kw: pytest.fail('로그인 전 계좌 조회'))
    app = AppTest.from_string(panel_script(tmp_path/'private.db')).run()
    assert not app.exception
    assert not app.metric and not app.caption and not app.text_input and not app.button


@pytest.mark.parametrize('revision,running', [(None, False), (True, False), (1, True)])
def test_capital_panel_disables_unverified_or_running_engine(monkeypatch, tmp_path, revision, running):
    from sessionquant.dashboard import access
    monkeypatch.setattr(access, 'is_admin', lambda: True)
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    path = tmp_path/'private.db'
    with closing(Repository(path, backend='sqlite')):
        pass
    app = AppTest.from_string(panel_script(path, revision=revision, running=running)).run()
    assert not app.exception
    assert next(button for button in app.button if button.label == '자금 변경 요청').disabled


def test_capital_panel_submits_only_after_confirmation_with_revision_and_signed_amount(monkeypatch, tmp_path):
    from sessionquant.dashboard import access
    from sessionquant import capital_controls
    monkeypatch.setattr(access, 'is_admin', lambda: True)
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    path = tmp_path/'panel.db'
    with closing(Repository(path, backend='sqlite')):
        pass
    sent = []
    def request(repo, **kwargs):
        sent.append(kwargs)
        return {'id':kwargs['command_id']}
    monkeypatch.setattr(capital_controls, 'request_capital_adjustment', request)
    app = AppTest.from_string(panel_script(path)).run()
    assert not app.exception and not sent
    app.text_input[0].set_value('900.00')
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert not app.exception and not sent
    app.checkbox[0].check()
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert not app.exception and len(sent) == 1
    assert sent[0]['amount'] == '900.00'
    assert sent[0]['expected_revision'] == 1 and sent[0]['run_id'] == 'capital-run'
    assert sent[0]['environment'] == 'LIVE_LOCAL'
    first_id = sent[0]['command_id']
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert sent[-1]['command_id'] == first_id
    assert not app.exception


@pytest.mark.parametrize('status,new_id', [('rejected', True), ('expired', True), ('pending', False), ('accepted', False)])
def test_capital_panel_renews_only_confirmed_unapplied_requests(monkeypatch, tmp_path, status, new_id):
    from sessionquant.dashboard import access
    from sessionquant import capital_controls
    monkeypatch.setattr(access, 'is_admin', lambda: True)
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    path = tmp_path/'receipt.db'
    with closing(Repository(path, backend='sqlite')):
        pass
    sent = []
    def request(repo, **kwargs):
        sent.append(kwargs)
        row = {'id':kwargs['command_id'], 'kind':'dashboard_command', 'action':'adjust_capital',
            'run_id':kwargs['run_id'], 'status':status, 'requested_at':datetime.now(timezone.utc).isoformat()}
        repo.record('order_intents', row)
        return row
    monkeypatch.setattr(capital_controls, 'request_capital_adjustment', request)
    app = AppTest.from_string(panel_script(path)).run()
    app.text_input[0].set_value('900.00')
    app.checkbox[0].check()
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert not app.exception and len(sent) == 1
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert not app.exception and len(sent) == 2
    assert (sent[0]['command_id'] != sent[1]['command_id']) is new_id


def test_capital_panel_does_not_renew_unconfirmed_delivery(monkeypatch, tmp_path):
    from sessionquant.dashboard import access
    from sessionquant import capital_controls
    monkeypatch.setattr(access, 'is_admin', lambda: True)
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    path = tmp_path/'unknown.db'
    with closing(Repository(path, backend='sqlite')):
        pass
    sent = []
    def request(repo, **kwargs):
        sent.append(kwargs)
        raise RuntimeError('결과 미확인')
    monkeypatch.setattr(capital_controls, 'request_capital_adjustment', request)
    app = AppTest.from_string(panel_script(path)).run()
    app.text_input[0].set_value('900.00')
    app.checkbox[0].check()
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    next(button for button in app.button if button.label == '자금 변경 요청').click().run()
    assert not app.exception and len(sent) == 2
    assert sent[0]['command_id'] == sent[1]['command_id']


def render_infeasible_validation_fixture():
    from sessionquant.dashboard.app import analysis_tab
    analysis_tab({'strategies':{'pullback':{'trades':3, 'net_pnl':10, 'return_pct':5,
        'net_contributions':500, 'validation':{'status':'INFEASIBLE',
            'reason':'CAPITAL_SCHEDULE_INFEASIBLE', 'event_id':'withdraw-in-validation'}}}})


def test_backtest_marks_infeasible_split_without_inventing_zero_profit():
    import pandas as pd
    app = AppTest.from_function(render_infeasible_validation_fixture).run()
    assert not app.exception
    frame = app.dataframe[0].value
    assert frame.iloc[0]['검증 구간 상태'] == '입출금 일정 적용 불가'
    assert pd.isna(frame.iloc[0]['검증 구간 거래'])
    assert pd.isna(frame.iloc[0]['검증 구간 순손익 ($)'])
    assert frame.iloc[0]['순손익 ($)'] == 10
    assert any('전체 기간 결과는 별도로 유지' in row.value for row in app.info)
