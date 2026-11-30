"""종목 상세는 선택할 때만 조회하며 분봉 공백과 저장된 판단을 구분한다."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.symbol_detail import assessment_rows, chart_html, chart_points, read_chart
from sessionquant.market.bars import session_bounds
from sessionquant.market.history import SOURCE

NOW = datetime(2026, 11, 25, 16, 0, tzinfo=timezone.utc)
BOUNDS = session_bounds(NOW)


def history():
    bars = []
    for minute in (1, 2, 4):
        at = BOUNDS[0]+timedelta(minutes=minute)
        bars.append({'symbol':'AAPL', 'timestamp':at.isoformat(), 'received_at':at.isoformat(),
                     'open':100, 'high':102, 'low':99, 'close':101, 'volume':100,
                     'source':SOURCE, 'price_adjustment':'raw'})
    return {'symbol':'AAPL', 'session':'2026-11-25', 'source':SOURCE, 'price_adjustment':'raw', 'bars':bars}


def test_chart_keeps_missing_and_conflicting_minutes_empty():
    record = history()
    points = chart_points(record, 'AAPL', BOUNDS, NOW)
    html = chart_html(points, 'AAPL', BOUNDS)
    assert len(points) == 3 and html.count('<polyline') == 1
    assert '11.25 23:30 KST' in html and '11.26 06:00 KST' in html
    assert ':00:00' not in html
    record['bars'].append({**record['bars'][0], 'close':102})
    assert len(chart_points(record, 'AAPL', BOUNDS, NOW)) == 2
    record['bars'][1]['received_at'] = (NOW+timedelta(minutes=1)).isoformat()
    assert len(chart_points(record, 'AAPL', BOUNDS, NOW)) == 1


def test_chart_rejects_wrong_day_symbol_and_oversized_history():
    from sessionquant.dashboard.detail_read import DetailTooLarge
    for field, value in [('symbol','TSLA'), ('session','2026-11-24'), ('source','unknown')]:
        with pytest.raises(ValueError):
            chart_points({**history(), field:value}, 'AAPL', BOUNDS, NOW)
    record = history()
    record['bars'] *= 600
    with pytest.raises(DetailTooLarge):
        chart_points(record, 'AAPL', BOUNDS, NOW)
    assert chart_points(None, 'AAPL', BOUNDS, NOW) == []
    assert '&lt;img' in chart_html(chart_points(history(), 'AAPL', BOUNDS, NOW), '<img>', BOUNDS)


def test_checks_never_infer_missing_passes_or_recompute_a_signal():
    rows = assessment_rows({'checks':[{'key':'trend', 'passed':True}, {'key':'rebound','passed':'yes'},
                                     {'key':['trend'], 'passed':True}]})
    assert [row['저장된 평가'] for row in rows] == ['충족','기록 없음','기록 없음']


def detail_fixture():
    import streamlit as st
    from datetime import datetime, timezone
    from sessionquant.dashboard.session_app import DashboardData
    from sessionquant.dashboard.symbol_detail import render_symbol_details
    card = {'symbol':'AAPL','name':'애플','title':'분석 갱신 지연', 'explanation':'마지막 판단을 확인해요.', 'stage_fresh':False}
    data = DashboardData(context={'strategy_lab':{'rows':None}})
    render_symbol_details(data, [card], 'unused.db', now=datetime(2026,11,25,16,tzinfo=timezone.utc))
    st.write('다른 화면 이용 가능')


def test_unselected_detail_reads_nothing_and_failure_does_not_block_page(monkeypatch):
    load = Mock(side_effect=TimeoutError('PRIVATE database error'))
    monkeypatch.setattr('sessionquant.dashboard.symbol_detail.read_chart', load)
    app = AppTest.from_function(detail_fixture).run()
    assert not app.exception
    load.assert_not_called()
    app.selectbox(key='home_symbol_detail').set_value('AAPL').run()
    assert not app.exception and load.call_count == 1
    assert any('불러오지 못했어요' in row.value for row in app.info)
    assert not any('PRIVATE' in row.value for row in app.info)
    assert any('다른 화면 이용 가능' in row.value for row in app.markdown)
    app.selectbox(key='home_symbol_detail').set_value('').run()
    assert load.call_count == 1


def test_same_selected_chart_is_cached_and_scope_changes_invalidate(tmp_path, monkeypatch):
    from contextlib import closing
    from sessionquant.database.repository import Repository
    from sessionquant.market.history import record_id
    path = tmp_path/'chart.db'
    monkeypatch.setenv('SQ_DB_BACKEND','sqlite')
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.import_record('market_history_sessions', history(), record_id('AAPL','2026-11-25'))
    import sessionquant.dashboard.symbol_detail as module
    spy = Mock(wraps=module.exact_record)
    monkeypatch.setattr(module, 'exact_record', spy)
    read_chart.clear()
    try:
        first = read_chart(str(path), 'AAPL', '2026-11-25', 'scope1')
        first['record']['bars'].clear()
        assert len(read_chart(str(path), 'AAPL', '2026-11-25', 'scope1')['record']['bars']) == 3
        assert spy.call_count == 1
        read_chart(str(path), 'AAPL', '2026-11-25', 'scope2')
        assert spy.call_count == 2
    finally:
        read_chart.clear()


def test_chart_failure_is_cached_without_repeating_db_connection(monkeypatch):
    load = Mock(side_effect=TimeoutError('PRIVATE database error'))
    monkeypatch.setattr('sessionquant.database.repository.Repository', load)
    read_chart.clear()
    try:
        for _ in range(3):
            assert read_chart('unused.db', 'AAPL', '2026-11-25', 'scope') == {'status':'UNAVAILABLE'}
        assert load.call_count == 1
    finally:
        read_chart.clear()
