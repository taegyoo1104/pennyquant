"""대기 사유는 실제 저장 근거로 구분하고 과거 통과 단계를 숨긴다."""
from copy import deepcopy
from datetime import timedelta

import pytest

from sessionquant.dashboard.assessment_status import assessment_freshness
from sessionquant.dashboard.focus_summary import focus_rows
from sessionquant.dashboard.home_cards import focus_cards, focus_cards_html
from test_home_cards import NOW, snapshots


@pytest.mark.parametrize('case,code,title', [
    ('empty', 'NO_ASSESSMENT', '분석 기록 대기'),
    ('stale', 'EVALUATION_STALE', '분석 갱신 지연'),
    ('future', 'EVALUATION_TIME_UNKNOWN', '판단 시각 미확인'),
    ('old_five', 'BAR_UPDATE_WAIT', '새 확정봉 대기'),
    ('old_fifteen', 'BAR_UPDATE_WAIT', '새 확정봉 대기'),
    ('missing_basis', 'BAR_TIME_UNKNOWN', '분봉 기준 미확인'),
    ('data_wait', 'BARS_INCOMPLETE', '분봉 준비 중'),
    ('conflict', 'BAR_CONFLICT', '분봉 값 충돌'),
    ('bar_after_evaluation', 'BAR_TIME_INVALID', '판단 자료 확인 필요'),
])
def test_wait_reasons_follow_evidence_without_retaining_passed_steps(case, code, title):
    state, assessments = snapshots()
    saved = assessments['rows'][0]
    if case == 'empty':
        assessments['rows'] = []
    elif case == 'stale':
        saved['evaluated_at'] = (NOW-timedelta(minutes=3)).isoformat()
    elif case == 'future':
        saved['evaluated_at'] = (NOW+timedelta(seconds=1)).isoformat()
    elif case == 'old_five':
        saved['progress'].update(five_at=NOW.replace(minute=40).isoformat(),
                                 fifteen_at=NOW.replace(minute=30).isoformat())
    elif case == 'old_fifteen':
        saved['progress']['fifteen_at'] = NOW.replace(minute=30).isoformat()
    elif case == 'missing_basis':
        saved['progress']['five_at'] = None
    elif case == 'data_wait':
        saved['progress'] = {'stage': 'DATA_WAIT', 'entry_history_ready': False}
    elif case == 'conflict':
        saved['bar_conflicts'] = 1
    elif case == 'bar_after_evaluation':
        saved['evaluated_at'] = NOW.replace(minute=44, second=30).isoformat()
    original = deepcopy((state, assessments))
    card = focus_cards(state, assessments, now=NOW)[0]
    assert (card['assessment_code'], card['title']) == (code, title)
    assert not card['stage_fresh'] and card['stage'] is None
    assert all(step['state'] == 'pending' for step in card['steps'])
    assert (state, assessments) == original


def test_current_quote_does_not_disguise_old_strategy_evaluation():
    state, assessments = snapshots()
    assessments['rows'][0]['evaluated_at'] = (NOW-timedelta(minutes=3, seconds=8)).isoformat()
    card = focus_cards(state, assessments, now=NOW)[0]
    assert card['price_fresh']
    assert card['title'] == '분석 갱신 지연'
    assert '3분' in card['explanation']
    assert '최근 판단 11.20 00:42 KST' == card['evaluation_label']
    assert '00:45 KST' in card['time_label']
    html = focus_cards_html([card])
    assert card['evaluation_label'] in html
    assert '00:42:52' not in html and '00:45:52' not in html


def test_precise_boundary_validation_remains_even_when_labels_hide_seconds():
    _, assessments = snapshots()
    saved = assessments['rows'][0]
    assert assessment_freshness(saved, now=NOW)['current']
    saved['progress']['five_at'] = NOW.replace(minute=45, second=1).isoformat()
    result = assessment_freshness(saved, now=NOW)
    assert result['code'] == 'BAR_UPDATE_WAIT' and not result['current']


@pytest.mark.parametrize('value', [None, True, -1, 1.0, '0', {}, []])
def test_invalid_strategy_conflict_scope_preserves_legacy_conflict_evidence(value):
    _, assessments = snapshots()
    saved = assessments['rows'][0]
    saved.update(bar_conflicts=1, strategy_bar_conflicts=value)
    assert assessment_freshness(saved, now=NOW)['code'] == 'BAR_CONFLICT'


def test_collection_only_conflict_does_not_override_bar_or_evaluation_freshness():
    _, assessments = snapshots()
    saved = assessments['rows'][0]
    saved.update(bar_conflicts=1, strategy_bar_conflicts=0)
    assert assessment_freshness(saved, now=NOW)['current']
    saved['progress'].update(five_at=NOW.replace(minute=40).isoformat(),
                             fifteen_at=NOW.replace(minute=30).isoformat())
    assert assessment_freshness(saved, now=NOW)['code'] == 'BAR_UPDATE_WAIT'
    saved['evaluated_at'] = (NOW-timedelta(minutes=3)).isoformat()
    assert assessment_freshness(saved, now=NOW)['code'] == 'EVALUATION_STALE'


def test_status_table_reports_same_delay_without_claiming_the_collector_is_running():
    state, assessments = snapshots()
    assessments['rows'][0]['evaluated_at'] = (NOW-timedelta(minutes=3)).isoformat()
    row = focus_rows(state, NOW, assessments=assessments)[0]
    assert row['판단 상태'] == '분석 갱신 지연'
    assert '현재 판단 미확인' in row['주문 판단']
    assert '새 판단 기록이 없어요' in row['판단 안내']
    assert 'API' not in row['판단 안내'] and 'DB' not in row['판단 안내']


def test_future_timestamp_is_never_presented_as_last_actual_judgment():
    state, assessments = snapshots()
    assessments['rows'][0]['evaluated_at'] = (NOW+timedelta(minutes=3)).isoformat()
    card = focus_cards(state, assessments, now=NOW)[0]
    assert card['evaluation_label'] == '판단 시각 미확인'


def test_last_judgment_label_is_html_escaped():
    card = {'evaluation_label': '<script>alert(1)</script>'}
    html = focus_cards_html([card])
    assert '<script>' not in html and '&lt;script&gt;' in html


@pytest.mark.parametrize('assessments', [
    {'rows': None}, {'rows': 'broken'}, {'rows': [None, [], {'symbol': []}]},
    {'rows': [{'symbol': 'AAPL', 'evaluated_at': NOW.isoformat(), 'progress': ['broken']}]},
    {'rows': [{'symbol': 'AAPL', 'evaluated_at': '9999-12-31T23:59:59-12:00'}]},
])
def test_malformed_old_assessment_does_not_break_cards_or_status_table(assessments):
    state, _ = snapshots()
    card = focus_cards(state, assessments, now=NOW)[0]
    row = focus_rows(state, NOW, assessments=assessments)[0]
    assert card['price_fresh'] and not card['stage_fresh']
    assert '현재 판단 미확인' in row['주문 판단']
    assert all(step['state'] == 'pending' for step in card['steps'])


def test_overflowing_bar_timestamp_does_not_crash_evidence_check():
    _, assessments = snapshots()
    saved = assessments['rows'][0]
    saved['progress']['five_at'] = '9999-12-31T23:59:59-12:00'
    assert assessment_freshness(saved, now=NOW)['code'] == 'BAR_TIME_UNKNOWN'


@pytest.mark.parametrize('fault', ['expired', 'pending', 'missing_deadline'])
def test_status_table_and_cards_hide_passed_stage_when_focus_is_not_current(fault):
    state, assessments = snapshots()
    if fault == 'expired':
        state['items'][0]['focus_monitor_until'] = NOW.isoformat()
    elif fault == 'pending':
        state['items'][0]['focus_refresh_pending'] = True
    else:
        state['items'][0].pop('focus_monitor_until')
    card = focus_cards(state, assessments, now=NOW)[0]
    row = focus_rows(state, NOW, assessments=assessments)[0]
    assert not card['stage_fresh'] and row['눌림목 단계'] == '판단 자료 갱신 대기'
    assert card['title'] == row['판단 상태']
    assert '현재 판단 미확인' in row['주문 판단']
