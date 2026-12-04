"""저장된 소량의 충돌 진단을 사용자가 읽을 수 있는 항목으로 보여준다."""
from copy import deepcopy

from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.candle_incidents import conflict_rows


def event():
    return {'at':'2026-12-04T16:31:44+00:00', 'reasons':['CANDLE_CONFLICT'],
            'symbols':[{'symbol':'TSLA', 'conflicts':[{
                'minute_at':'2026-12-04T16:30:00+00:00',
                'changed_fields':['volume', 'private_field'],
                'latest_received_at':'2026-12-04T16:31:40+00:00',
                'confirmation_count':1, 'reason':'AWAITING_REPEAT', 'raw':'PRIVATE'}]}]}


def test_details_are_bounded_and_do_not_expose_raw_fields_or_seconds():
    item = event()
    item['symbols'][0]['conflicts'] *= 5
    item['symbols'] *= 5
    before = deepcopy(item)
    rows = conflict_rows(item)
    assert len(rows) == 9
    assert rows[0]['달라진 항목'] == '거래량'
    assert rows[0]['동일 값 확인'] == '1 / 2회'
    assert rows[0]['확인 상태'] == '동일 값 추가 확인 대기'
    assert rows[0]['충돌 봉'] == '12.05 01:30 KST'
    assert rows[0]['마지막 수신'] == '12.05 01:31 KST'
    assert 'PRIVATE' not in str(rows) and 'private_field' not in str(rows)
    assert before == item


def test_saved_conflict_is_shown_as_historical_and_legacy_details_are_unknown():
    for legacy in (False, True):
        item = event()
        if legacy:
            item['symbols'][0].pop('conflicts')
        archive = {'events':[item]}
        app = AppTest.from_string(
            'from sessionquant.dashboard.candle_incidents import render_incidents\n'
            f'render_incidents({archive!r})').run()
        assert not app.exception
        assert any('현재 상태와 다를 수 있습니다' in c.value for c in app.caption)
        assert len(app.get('download_button')) == 1
        if legacy:
            assert len(app.dataframe) == 1
            assert any('이전 기록에는 달라진 항목' in i.value for i in app.info)
        else:
            assert app.dataframe[1].value.iloc[0]['달라진 항목'] == '거래량'
