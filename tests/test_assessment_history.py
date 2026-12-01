"""과거 유효 단계는 충돌 중 참고 기록이며 현재 단계·주문 근거로 되살리지 않는다."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from sessionquant.assessment_history import remember_assessment, valid_snapshot
from sessionquant.dashboard.home_cards import focus_cards, focus_cards_html
from sessionquant.database.repository import Repository
from sessionquant.market.candle_revisions import SOURCE
from sessionquant.market.eligibility import toss_eligibility
from sessionquant.market.universe import UniverseStore
from sessionquant.models import Bar, Quote, jsonable
from sessionquant.session_engine import SessionEngine, event_time
from test_home_cards import NOW, snapshots


def previous(at=NOW-timedelta(minutes=10), stage='CORRECTION'):
    return {'symbol':'AAPL', 'stage':stage, 'evaluated_at':at.isoformat(),
            'five_at':(at.replace(second=0)-timedelta(minutes=at.minute%5)).isoformat(),
            'fifteen_at':(at.replace(second=0)-timedelta(minutes=at.minute%15)).isoformat()}


def conflict_view():
    state, assessments = snapshots()
    state['items'][0]['focus_since'] = (NOW-timedelta(minutes=20)).isoformat()
    assessments['rows'][0].update(strategy_bar_conflicts=1, last_valid_assessment=previous())
    return state, assessments


def test_old_same_session_stage_is_explicitly_historical_during_current_conflict():
    state, assessments = conflict_view()
    before = deepcopy((state, assessments))
    card = focus_cards(state, assessments, now=NOW)[0]
    assert card['title'] == '분봉 값 충돌' and '보류' in card['explanation']
    assert not card['stage_fresh'] and card['stage'] is None
    assert all(step['state'] == 'pending' for step in card['steps'])
    assert card['previous_assessment_label'] == '마지막 확인: 반등 대기 · 11.20 00:36 KST · 이전 평가'
    html = focus_cards_html([card])
    assert 'sq-focus-history' in html and card['previous_assessment_label'] in html
    assert '<li class="done">' not in html and '현재 전략 단계' in html
    assert (state, assessments) == before


@pytest.mark.parametrize('fault', [
    'missing', 'malformed', 'other_symbol', 'unknown_stage', 'bad_stage', 'future', 'old_session',
    'bad_basis', 'new_focus', 'missing_focus_since', 'bad_focus_since', 'future_focus_since',
    'pending_focus', 'stale_focus', 'stale_evaluation', 'current_valid',
])
def test_history_is_hidden_when_evidence_or_current_conflict_scope_is_invalid(fault):
    state, assessments = conflict_view()
    saved, focus = assessments['rows'][0], state['items'][0]
    history = saved['last_valid_assessment']
    if fault == 'missing': saved.pop('last_valid_assessment')
    elif fault == 'malformed': saved['last_valid_assessment'] = ['broken']
    elif fault == 'other_symbol': history['symbol'] = 'TSLA'
    elif fault == 'unknown_stage': history['stage'] = 'MADE_UP'
    elif fault == 'bad_stage': history['stage'] = []
    elif fault == 'future': history['evaluated_at'] = (NOW+timedelta(minutes=1)).isoformat()
    elif fault == 'old_session': saved['last_valid_assessment'] = previous(NOW-timedelta(days=1))
    elif fault == 'bad_basis': history['five_at'] = (NOW-timedelta(minutes=2)).isoformat()
    elif fault == 'new_focus': focus['focus_since'] = (NOW-timedelta(minutes=1)).isoformat()
    elif fault == 'missing_focus_since': focus.pop('focus_since')
    elif fault == 'bad_focus_since': focus['focus_since'] = 'broken'
    elif fault == 'future_focus_since': focus['focus_since'] = (NOW+timedelta(minutes=1)).isoformat()
    elif fault == 'pending_focus': focus['focus_refresh_pending'] = True
    elif fault == 'stale_focus': state['updated_at'] = (NOW-timedelta(minutes=3)).isoformat()
    elif fault == 'stale_evaluation': saved['evaluated_at'] = (NOW-timedelta(minutes=3)).isoformat()
    elif fault == 'current_valid': saved['strategy_bar_conflicts'] = 0
    assert focus_cards(state, assessments, now=NOW)[0]['previous_assessment_label'] == ''


def test_history_validation_uses_us_session_not_korean_calendar_date():
    at = datetime(2026, 6, 4, 14, 55, 10, tzinfo=timezone.utc)
    snapshot = previous(at)
    assert valid_snapshot(snapshot, 'AAPL', at+timedelta(minutes=10)) == snapshot
    assert valid_snapshot(snapshot, 'AAPL', at+timedelta(days=1)) is None


def test_history_html_is_escaped_and_extra_fields_are_not_retained():
    payload = '<script>alert(1)</script>'
    html = focus_cards_html([{'previous_assessment_label':payload}])
    assert '<script>' not in html and '&lt;script&gt;' in html
    snapshot = previous()
    assert valid_snapshot({**snapshot, 'last_valid_assessment':snapshot, 'orders':[payload]}, 'AAPL', NOW) == snapshot


def valid_inputs():
    _, assessments = snapshots()
    saved = assessments['rows'][0]
    saved['strategy_bar_conflicts'] = 0
    indicators = {'strategy_pattern':{'status':'SIGNAL'}, 'data_quality':{
        'observed_at':NOW.isoformat(), 'strategy_bars':{'observed_at':NOW.isoformat(),
            'status':'COMPLETE', 'cutoff_at':saved['progress']['five_at']}}}
    return saved, indicators


@pytest.mark.parametrize('fault', [
    'conflict', 'legacy_scope', 'quality_missing', 'quality_stale', 'bars_stale', 'cutoff_mismatch',
    'incomplete', 'pattern_unavailable', 'pattern_malformed', 'history_unready', 'basis_old',
    'stage_unknown', 'evaluation_future',
])
def test_only_current_complete_evidence_can_seed_history(fault):
    saved, indicators = valid_inputs()
    quality = indicators['data_quality']
    if fault == 'conflict': saved['strategy_bar_conflicts'] = 1
    elif fault == 'legacy_scope': saved.pop('strategy_bar_conflicts')
    elif fault == 'quality_missing': indicators.pop('data_quality')
    elif fault == 'quality_stale': quality['observed_at'] = (NOW-timedelta(seconds=1)).isoformat()
    elif fault == 'bars_stale': quality['strategy_bars']['observed_at'] = (NOW-timedelta(seconds=1)).isoformat()
    elif fault == 'cutoff_mismatch': quality['strategy_bars']['cutoff_at'] = (NOW-timedelta(minutes=6)).isoformat()
    elif fault == 'incomplete': quality['strategy_bars']['status'] = 'INCOMPLETE'
    elif fault == 'pattern_unavailable': indicators['strategy_pattern']['status'] = 'UNAVAILABLE'
    elif fault == 'pattern_malformed': indicators['strategy_pattern']['status'] = []
    elif fault == 'history_unready': saved['progress']['entry_history_ready'] = False
    elif fault == 'basis_old': saved['progress']['five_at'] = (NOW-timedelta(minutes=6)).isoformat()
    elif fault == 'stage_unknown': saved['progress']['stage'] = 'DATA_WAIT'
    elif fault == 'evaluation_future': saved['evaluated_at'] = (NOW+timedelta(seconds=1)).isoformat()
    # 이전 형식의 정상처럼 보이는 progress도 새 검증 근거 없이 이력으로 바꾸지 않는다.
    assert remember_assessment(saved, indicators, snapshots()[1]['rows'][0], NOW) is None


def test_valid_weaker_stage_replaces_rebound_without_requiring_order_approval():
    saved, indicators = valid_inputs()
    saved['progress']['stage'] = 'TREND_MISSING'
    saved['order_status'] = 'BLOCKED'
    indicators['strategy_pattern']['status'] = 'WAITING'
    result = remember_assessment(saved, indicators, {'last_valid_assessment':previous(stage='REBOUND')}, NOW)
    assert result['stage'] == 'TREND_MISSING' and result['evaluated_at'] == NOW.isoformat()
    assert set(result) == {'symbol', 'stage', 'evaluated_at', 'five_at', 'fifteen_at'}


def test_stale_source_frame_cannot_seed_history_even_when_its_original_bases_match():
    saved, indicators = valid_inputs()
    assert remember_assessment(saved, indicators, {}, NOW+timedelta(minutes=3)) is None


def run_lifecycle(path, *, clear_history=False):
    now = datetime(2026, 11, 30, 16, 26, 3, tzinfo=timezone.utc)
    opened = now.replace(hour=14, minute=30, second=0)
    closes = [100+.1*i for i in range(20)]+[101.85, 101.8, 102.05, 102.05]
    bars = [Bar('AAPL', opened+timedelta(minutes=i), opened+timedelta(minutes=i, seconds=2),
                closes[(i-1)//5], closes[(i-1)//5]+.15, closes[(i-1)//5]-.15, closes[(i-1)//5],
                80_000, source=SOURCE, price_adjustment='raw') for i in range(1, 117)]
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=opened-timedelta(days=1))
    options = dict(strategy='pullback_simple', synthetic=True, strict_market_data=True,
        paper_data_policy='observed_paper_v1', use_market_filter=False, use_news=False,
        candidate_settings={'enabled':True, 'use_sector_score':False})
    repo = Repository(path, backend='sqlite')
    try:
        engine = SessionEngine(repo, universe, **options)
        events = [{'kind':'bar', 'data':jsonable(bar)} for bar in bars]
        events += [{'kind':'eligibility', 'data':jsonable(toss_eligibility('AAPL',
            {'symbol':'AAPL', 'status':'ACTIVE', 'market':'NASDAQ', 'currency':'USD'}, opened))},
            {'kind':'quote', 'data':jsonable(Quote('AAPL', now, now, 102.04, 102.06, 1000, 1000, False, False, 'NASDAQ'))}]
        engine.apply_batch(sorted(events, key=event_time), now)
        initial = repo.get_control('sessionquant_context')['strategy_lab']['rows'][0]
        assert initial['last_valid_assessment']['stage'] == 'REBOUND'
        conflict_at = now+timedelta(seconds=7)
        conflict = replace(bars[113], volume=80_001, received_at=conflict_at)
        if clear_history: engine._lab_rows[0].pop('last_valid_assessment')
        engine.apply_batch([{'kind':'bar', 'data':jsonable(conflict)}], conflict_at)
        saved = repo.get_control('sessionquant_context')['strategy_lab']['rows'][0]
        if clear_history:
            assert 'last_valid_assessment' not in saved
        else:
            assert saved['last_valid_assessment'] == initial['last_valid_assessment']
        assert saved['strategy_bar_conflicts'] == 1 and saved['order_status'] == 'BLOCKED'
        engine.apply_batch([], conflict_at+timedelta(seconds=31))
        assert repo.get_control('sessionquant_context')['strategy_lab']['rows'][0] == saved
        engine = SessionEngine(repo, universe, restore=True, **options)
        assert engine._lab_rows[0] == saved
        # 재확인 뒤 새 15분봉이 상승 조건을 깨면 과거 반등도 새 대기 단계로 교체한다.
        recovered = now.replace(minute=30)
        confirmation = replace(conflict, received_at=recovered-timedelta(seconds=1))
        next_bars = [Bar('AAPL', opened+timedelta(minutes=i), opened+timedelta(minutes=i, seconds=2),
                        99, 99.15, 98.85, 99, 80_000, source=SOURCE, price_adjustment='raw') for i in range(117, 121)]
        events = [{'kind':'bar', 'data':jsonable(bar)} for bar in [*next_bars, confirmation]]
        events.append({'kind':'quote', 'data':jsonable(Quote('AAPL', recovered, recovered,
            98.99, 99.01, 1000, 1000, False, False, 'NASDAQ'))})
        engine.apply_batch(sorted(events, key=event_time), recovered)
        final = repo.get_control('sessionquant_context')['strategy_lab']['rows'][0]
        assert final['last_valid_assessment']['stage'] == 'TREND_MISSING'
        assert final['last_valid_assessment']['evaluated_at'] == recovered.isoformat()
        ledger = {'orders':repo.all('orders'), 'intents':repo.all('order_intents'),
                  'fills':repo.all('executions'), 'broker':jsonable(engine.broker.to_state())}
        engine.apply_batch([], recovered+timedelta(days=1))
        assert 'last_valid_assessment' not in repo.get_control('sessionquant_context')['strategy_lab']['rows'][0]
        return ledger
    finally:
        repo.close()


def test_real_conflict_heartbeat_restart_and_recovery_preserve_history_without_changing_orders(tmp_path):
    assert run_lifecycle(tmp_path/'with-history.db') == run_lifecycle(tmp_path/'without-history.db', clear_history=True)
