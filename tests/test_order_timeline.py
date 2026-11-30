"""주문 상세는 저장된 순서와 정확한 연결을 지키며 클릭 전에는 조회하지 않는다."""
from copy import deepcopy
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.order_timeline import read_order_details, timeline, timeline_html
from sessionquant.database.repository import Repository

NOW = datetime(2026, 11, 25, 16, 11, 12, 123456, tzinfo=timezone.utc)


def order_fixture(side='buy'):
    return {'client_id':'o1', 'symbol':'AAPL', 'side':side, 'status':'filled',
            'created_at':NOW.isoformat(), 'submitted_at':NOW.isoformat(), 'accepted_at':NOW.isoformat(),
            'amount':'20' if side == 'buy' else None, 'qty':'1' if side == 'sell' else None,
            'filled_qty':'1', 'filled_notional':'20', 'reason':'stop_loss' if side == 'sell' else '전략 조건 확인',
            'lifecycle':[
                {'event':'submitted', 'status':'submitted', 'observed_at':NOW.isoformat()},
                {'event':'accepted', 'status':'accepted', 'observed_at':NOW.isoformat()},
                {'event':'fill', 'status':'filled', 'observed_at':NOW.isoformat()}]}


def fill_fixture(at=NOW, qty='1', side='buy', fid='f1'):
    return {'id':fid, 'client_id':'o1', 'symbol':'AAPL', 'side':side, 'qty':qty, 'price':'20', 'timestamp':at.isoformat()}


def test_immediate_order_keeps_fact_order_and_minute_display_without_mutation():
    order = order_fixture()
    intent = {'client_id':'o1', 'symbol':'AAPL', 'side':'buy', 'signal_id':'s1', 'strategy':'pullback_simple'}
    signal = {'id':'s1', 'symbol':'AAPL', 'timestamp':NOW.isoformat(), 'strategy':'pullback_simple'}
    before = deepcopy((order, intent, signal))
    model = timeline(order, intent=intent, signal=signal, executions=[fill_fixture()])
    assert [event['label'] for event in model['events']] == ['매수 신호 기준봉', '주문 제출', '모의 접수', '모의 체결']
    html = timeline_html(model)
    assert '11.26 01:11 KST' in html and '01:11:12' not in html and '123456' not in html
    assert (order, intent, signal) == before
    assert model['remaining'] == '$0.00'


def test_partial_sell_then_cancel_retains_filled_and_remaining_quantity():
    order = order_fixture('sell')
    order.update(status='cancelled', filled_qty='0.3', filled_notional='6')
    order['lifecycle'][0]['order_audit'] = {'cancel_reason':'assumed_order_timeout', 'cancel_unfilled_reason':'liquidity_partial'}
    order['lifecycle'][2]['status'] = 'partial'
    order['lifecycle'] += [
        {'event':'cancel_pending', 'status':'cancel_pending', 'observed_at':(NOW+timedelta(minutes=1)).isoformat()},
        {'event':'cancelled', 'status':'cancelled', 'observed_at':(NOW+timedelta(minutes=1)).isoformat()}]
    model = timeline(order, executions=[fill_fixture(qty='0.3', side='sell')])
    assert model['filled'] == '0.3주' and model['remaining'] == '0.7주'
    assert model['reason'] == '손절 기준 가격 도달'
    assert [r['label'] for r in model['events']][-3:] == ['일부 체결', '취소 요청', '취소 완료']
    assert '주문 대기 시간 초과' in model['events'][-1]['detail']
    assert not any('신호' in r['label'] for r in model['events'])


def test_observed_lifecycle_time_wins_over_scheduled_acceptance_or_cancellation():
    order = order_fixture()
    order.update(status='cancel_pending', accepted_at=(NOW+timedelta(seconds=1)).isoformat(),
                 cancel_effective_at=(NOW+timedelta(seconds=20)).isoformat())
    order['lifecycle'] = order['lifecycle'][:2]
    order['lifecycle'][1]['observed_at'] = (NOW+timedelta(seconds=8)).isoformat()
    model = timeline(order)
    assert model['events'][1]['at'] == NOW+timedelta(seconds=8)
    assert not any(r['label'] == '취소 완료' for r in model['events'])
    order['lifecycle'] = []
    assert [r['label'] for r in timeline(order)['events']] == ['주문 제출']


@pytest.mark.parametrize('field,value', [('client_id','other'), ('symbol','TSLA'), ('side','sell')])
def test_unrelated_fill_is_not_linked(field, value):
    order = order_fixture()
    fill = fill_fixture()
    fill[field] = value
    model = timeline(order, executions=[fill])
    assert '현재 조회 범위에 없어요' in model['events'][-1]['detail']
    assert '1주 · 체결가' not in timeline_html(model)


def test_signal_requires_exact_intent_signal_symbol_strategy_connection():
    order = order_fixture()
    intent = {'client_id':'o1', 'symbol':'AAPL', 'side':'buy', 'signal_id':'wanted', 'strategy':'pullback_simple'}
    signal = {'id':'other', 'symbol':'AAPL', 'timestamp':NOW.isoformat(), 'strategy':'pullback_simple'}
    assert not any(r['label'] == '매수 신호 기준봉' for r in timeline(order, intent=intent, signal=signal)['events'])
    signal['id'] = 'wanted'
    signal['strategy'] = 'other'
    assert not any(r['label'] == '매수 신호 기준봉' for r in timeline(order, intent=intent, signal=signal)['events'])


@pytest.mark.parametrize('stamp', [None, 'invalid', '2026-11-25T16:11:12'])
def test_missing_or_naive_event_time_never_uses_another_time(stamp):
    order = order_fixture()
    order['lifecycle'][1]['observed_at'] = stamp
    model = timeline(order)
    event = next(r for r in model['events'] if r['label'] == '모의 접수')
    assert event['at'] is None and '시각 기록 없음' in timeline_html(model)


def test_actual_order_preserved_when_different_seconds_display_same_minute():
    order = order_fixture()
    order['lifecycle'][1]['observed_at'] = (NOW+timedelta(seconds=8)).isoformat()
    order['lifecycle'][2]['observed_at'] = (NOW+timedelta(seconds=15)).isoformat()
    model = timeline(order, executions=[fill_fixture(NOW+timedelta(seconds=15))])
    assert [r['label'] for r in model['events']] == ['주문 제출', '모의 접수', '모의 체결']
    assert model['events'][0]['at'] < model['events'][1]['at'] < model['events'][2]['at']


def test_timeline_escapes_text_and_bounds_event_count():
    order = order_fixture()
    order['lifecycle'] = [{'status':'unknown', 'observed_at':(NOW+timedelta(minutes=i)).isoformat()} for i in range(300)]
    model = timeline(order)
    assert len(model['events']) == 30 and any('200개' in note for note in model['notes'])
    model['events'][0]['detail'] = '<img src=x onerror=1>'
    assert '<img' not in timeline_html(model)


@pytest.fixture
def sqlite_env(monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'PAPER_LOCAL')
    read_order_details.clear()
    yield
    read_order_details.clear()


def test_detail_reads_exact_three_keys_and_no_research_or_state(sqlite_env, tmp_path, monkeypatch):
    path = tmp_path/'db.sqlite'
    with closing(Repository(path)) as repo:
        repo.record('orders', order_fixture())
        repo.record('order_intents', {'client_id':'o1', 'symbol':'AAPL', 'side':'buy', 'signal_id':'s1', 'strategy':'pullback_simple'})
        repo.record('signals', {'id':'s1', 'symbol':'AAPL', 'strategy':'pullback_simple', 'timestamp':NOW.isoformat()})
    from sessionquant.dashboard import order_timeline
    original = order_timeline.exact_record
    calls = []
    def read(repo, kind, key, **kwargs):
        calls.append((kind, key))
        return original(repo, kind, key, **kwargs)
    monkeypatch.setattr(order_timeline, 'exact_record', read)
    result = read_order_details(str(path), 'o1', 'namespace')
    assert result['status'] == 'OK'
    assert calls == [('orders','o1'), ('order_intents','o1'), ('signals','s1')]
    assert result['signal']['id'] == 's1'
    again = read_order_details(str(path), 'o1', 'namespace')
    assert again == result and len(calls) == 3


def test_detail_big_order_and_failure_are_cached(sqlite_env, tmp_path, monkeypatch):
    path = tmp_path/'db.sqlite'
    with closing(Repository(path)) as repo:
        repo.record('orders', {**order_fixture(), 'large':'x'*300_000})
    assert read_order_details(str(path), 'o1', 'namespace')['status'] == 'TOO_LARGE'
    from sessionquant.dashboard import order_timeline
    fail = Mock(side_effect=RuntimeError('private database error'))
    monkeypatch.setattr(order_timeline, 'exact_record', fail)
    first = read_order_details(str(path), 'o2', 'namespace')
    second = read_order_details(str(path), 'o2', 'namespace')
    assert first == second == {'status':'UNAVAILABLE'} and fail.call_count == 1


def timeline_app(path):
    from sessionquant.dashboard.session_app import DashboardData
    from sessionquant.dashboard.order_timeline import render_order_timeline
    data = DashboardData(connected=True)
    data.tables['executions'] = [{'id':'f1', 'client_id':'o1', 'symbol':'AAPL', 'side':'buy', 'qty':'1', 'price':'20',
                                'timestamp':'2026-11-25T16:11:12.123456+00:00'}]
    render_order_timeline(data, path)


def test_closed_timeline_does_not_read_and_open_reads_one_order(sqlite_env, monkeypatch, tmp_path):
    from sessionquant.dashboard import order_timeline
    read = Mock(return_value={'status':'OK', 'order':order_fixture(), 'intent':None, 'signal':None})
    monkeypatch.setattr(order_timeline, 'read_order_details', read)
    app = AppTest.from_function(timeline_app, args=(str(tmp_path/'none.sqlite'),)).run()
    assert not app.exception
    read.assert_not_called()
    app.toggle(key='trade_home_timeline_open').set_value(True).run()
    assert not app.exception and read.call_count == 1
    assert read.call_args.args[1] == 'o1'
    assert any('저장된 주문 처리 과정' in element.value for element in app.markdown)
    app.toggle(key='trade_home_timeline_open').set_value(False).run()
    assert not app.exception and read.call_count == 1


def test_missing_submission_lifecycle_uses_saved_submission_before_same_time_acceptance():
    order = order_fixture()
    order['lifecycle'] = order['lifecycle'][1:]
    model = timeline(order, executions=[fill_fixture()])
    assert [row['label'] for row in model['events']] == ['주문 제출', '모의 접수', '모의 체결']


def test_signal_timestamp_is_described_as_closed_bar_basis_not_engine_observation():
    intent = {'client_id':'o1', 'symbol':'AAPL', 'side':'buy', 'signal_id':'s1', 'strategy':'pullback_simple'}
    signal = {'id':'s1', 'symbol':'AAPL', 'strategy':'pullback_simple', 'timestamp':NOW.isoformat()}
    model = timeline(order_fixture(), intent=intent, signal=signal)
    assert '확정봉의 마감 시각' in model['events'][0]['detail']


def test_malformed_lifecycle_status_or_audit_does_not_break_other_events():
    order = order_fixture()
    order['lifecycle'][0]['order_audit'] = ['invalid']
    order['lifecycle'].insert(1, {'status':[], 'observed_at':NOW.isoformat()})
    model = timeline(order, executions=[fill_fixture()])
    assert [row['label'] for row in model['events']] == ['주문 제출', '모의 접수', '모의 체결']


@pytest.mark.parametrize('value', ['1e1000000000', '1e-1000000000', '0e-1000000000', '1e16', '-1', 'NaN', True])
def test_extreme_numeric_text_is_unknown_without_large_allocation(value):
    from sessionquant.dashboard.order_timeline import _quantity, _usd
    assert _quantity(value) == '—' and _usd(value) == '—'
    order = order_fixture('sell')
    order.update(qty=value, filled_qty=value)
    model = timeline(order, executions=[fill_fixture(qty=value, side='sell') | {'price':value}])
    assert model['remaining'] == '기록 없음' and len(timeline_html(model)) < 5000


@pytest.mark.parametrize('side,total,used', [('sell','1','1.1'), ('sell','-1','0'), ('buy','20','21'), ('buy','20','-1')])
def test_inconsistent_remaining_values_are_unknown_not_clamped_to_zero(side, total, used):
    order = order_fixture(side)
    order.update({'qty':total, 'filled_qty':used} if side == 'sell' else {'amount':total, 'filled_notional':used})
    assert timeline(order)['remaining'] == '기록 없음'


def test_invalid_execution_id_does_not_erase_confirmed_lifecycle_fill():
    order = order_fixture()
    order['lifecycle'] = order['lifecycle'][-1:]
    order.pop('submitted_at')
    model = timeline(order, executions=[fill_fixture() | {'id':None}])
    assert model['events'][0]['label'] == '체결 완료'
    assert '현재 조회 범위에 없어요' in model['events'][0]['detail']


def malformed_timeline_app():
    from sessionquant.dashboard.session_app import DashboardData
    from sessionquant.dashboard.order_timeline import render_order_timeline
    data = DashboardData(connected=True)
    data.tables['executions'] = [None, 'invalid', [], {'id':'broken'}]
    render_order_timeline(data, '/tmp/not-accessed.sqlite')


def test_malformed_selector_rows_never_break_page_or_read(sqlite_env, monkeypatch):
    from sessionquant.dashboard import order_timeline
    read = Mock(side_effect=AssertionError('must not read'))
    monkeypatch.setattr(order_timeline, 'read_order_details', read)
    app = AppTest.from_function(malformed_timeline_app).run()
    app.toggle(key='trade_home_timeline_open').set_value(True).run()
    assert not app.exception
    assert '연결할 주문이 없어요' in app.info[0].value
    read.assert_not_called()
