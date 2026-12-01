"""새 판단이 없는 처리 회차에서도 브리핑은 실제 최근 평가와 원래 시각을 사용한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sessionquant.database.repository import Repository
from sessionquant.market.universe import UniverseStore
from sessionquant.models import Quote, jsonable
from sessionquant.session_engine import SessionEngine
from sessionquant.strategy_explanation import fingerprint, snapshot


NOW = datetime(2026, 12, 1, 17, 30, tzinfo=timezone.utc)


def frame_row(symbol='AAPL', at=NOW):
    return {'symbol':symbol, 'evaluated_at':at.isoformat(),
            'indicators':{'strategy_pattern':{'checks':[{'key':'rebound', 'label':'반등', 'passed':False}]}},
            'blockers':['simple_rebound_missing'], 'portfolio_status':'BLOCKED',
            'order_intent_id':None, 'news_score_signal':{'status':'UNKNOWN'}}


def saved_row(symbol='AAPL', at=NOW):
    row = frame_row(symbol, at)
    return {'symbol':symbol, 'evaluated_at':row['evaluated_at'],
            'checks':row['indicators']['strategy_pattern']['checks'], 'blockers':row['blockers'],
            'order_status':row['portfolio_status'], 'order_intent_id':row['order_intent_id'],
            'llm_status':row['news_score_signal']['status']}


def fixture_engine(*, frame=None, saved=None, strategy='pullback_simple'):
    return SimpleNamespace(selection_frame=frame, _lab_rows=saved or [], strategy=strategy,
                           synthetic=True, broker=SimpleNamespace(fills=[]))


def unavailable(data, reason):
    assert len(data['strategy']) == 1
    row = data['strategy'][0]
    assert row['id'] == 'strategy:unavailable' and row['status'] == 'NO_CURRENT_DECISION'
    assert row['reason'] == reason
    assert 'checks' not in row and 'blockers' not in row and 'order_status' not in row
    return row


def test_real_engine_quote_tick_and_restart_keep_assessment_without_extra_database_reads(tmp_path):
    repo = Repository(tmp_path/'briefing-context.db', backend='sqlite')
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=NOW-timedelta(days=1))
    options = {'strategy':'pullback_simple', 'synthetic':True, 'use_market_filter':False,
               'use_news':False, 'candidate_settings':{'enabled':True, 'use_sector_score':False}}
    try:
        engine = SessionEngine(repo, universe, **options)
        quote = Quote('AAPL', NOW, NOW, 100, 101, 100, 100, False, False, 'NASDAQ')
        engine.apply_batch([{'kind':'quote', 'data':jsonable(quote)}], NOW)
        initial = snapshot(engine, None, NOW)
        assert initial['strategy'][0]['id'] == 'decision:AAPL'
        assert initial['strategy'][0]['order_status'] == 'BLOCKED'
        engine.tick(NOW+timedelta(seconds=1))
        assert engine.selection_frame is None and len(engine._lab_rows) == 1
        after_tick = snapshot(engine, None, NOW+timedelta(seconds=1))
        assert after_tick['strategy'] == initial['strategy']
        assert fingerprint(after_tick) == fingerprint(initial)
        engine = SessionEngine(repo, universe, restore=True, **options)
        original = deepcopy(engine._lab_rows)
        ledger = deepcopy(engine.broker.to_state())

        statements = []
        repo.db.set_trace_callback(statements.append)
        restarted = snapshot(engine, None, NOW+timedelta(seconds=2))
        repo.db.set_trace_callback(None)
        assert statements == []
        assert restarted['strategy'] == initial['strategy']
        assert engine._lab_rows == original and engine.broker.to_state() == ledger
        assert repo.all('orders') == [] and repo.all('executions') == []
    finally:
        repo.close()


@pytest.mark.parametrize('empty_frame', [None, {}, {'rows':[]}])
def test_frame_and_saved_projection_have_identical_facts_and_fingerprints(empty_frame):
    current = fixture_engine(frame={'rows':[frame_row()]})
    cached = fixture_engine(frame=empty_frame, saved=[saved_row()])
    expected = snapshot(current, None, NOW)
    actual = snapshot(cached, None, NOW+timedelta(seconds=1))
    assert actual['strategy'] == expected['strategy']
    assert actual['strategy'][0]['evaluated_at'] == NOW.isoformat()
    assert fingerprint(actual) == fingerprint(expected)
    newer = saved_row(at=NOW+timedelta(seconds=10))
    assert fingerprint(snapshot(fixture_engine(saved=[newer]), None, NOW+timedelta(seconds=10))) == fingerprint(expected)


def test_current_assessment_and_latest_blockers_take_precedence_over_successful_history():
    older = saved_row(at=NOW-timedelta(seconds=30))
    older.update(order_status='APPROVED', blockers=[], order_intent_id='old-order')
    current = frame_row()
    current['blockers'] = ['bar_revisions_unresolved']
    engine = fixture_engine(frame={'rows':[current]}, saved=[older])
    assert snapshot(engine, None, NOW)['strategy'][0]['blockers'] == ['bar_revisions_unresolved']
    latest = saved_row()
    latest.update(blockers=['bar_revisions_unresolved'], last_valid_assessment=older,
                  progress={'stage':'DATA_WAIT'}, indicators={'unneeded':'not-for-briefing'})
    engine = fixture_engine(saved=[latest])
    before = deepcopy(latest)
    fact = snapshot(engine, None, NOW)['strategy'][0]
    assert fact['blockers'] == ['bar_revisions_unresolved'] and fact['order_status'] == 'BLOCKED'
    assert fact['order_intent_id'] is None
    assert not {'last_valid_assessment', 'progress', 'indicators'} & fact.keys()
    assert latest == before


@pytest.mark.parametrize('from_cache', [True, False])
def test_snapshot_detaches_nested_facts_from_live_engine_records(from_cache):
    source = saved_row() if from_cache else frame_row()
    engine = (fixture_engine(saved=[source]) if from_cache
              else fixture_engine(frame={'rows':[source]}))
    before = deepcopy(source)
    fact = snapshot(engine, None, NOW)['strategy'][0]
    fact['checks'][0]['passed'] = True
    fact['blockers'].append('not-a-live-blocker')
    assert source == before


@pytest.mark.parametrize('fault', ['missing_time', 'malformed_time', 'naive_time', 'future_time', 'invalid_row'])
def test_invalid_current_frame_never_resurrects_older_saved_approval(fault):
    row = frame_row()
    if fault == 'missing_time': row.pop('evaluated_at')
    elif fault == 'malformed_time': row['evaluated_at'] = {'broken':True}
    elif fault == 'naive_time': row['evaluated_at'] = NOW.replace(tzinfo=None).isoformat()
    elif fault == 'future_time': row['evaluated_at'] = (NOW+timedelta(seconds=1)).isoformat()
    elif fault == 'invalid_row': row = None
    old = saved_row(at=NOW-timedelta(seconds=1))
    old.update(order_status='APPROVED', blockers=[], order_intent_id='old-order')
    engine = fixture_engine(frame={'rows':[row]}, saved=[old])
    unavailable(snapshot(engine, None, NOW), 'TIME_UNKNOWN')


@pytest.mark.parametrize('age, fresh', [(119, True), (120, True), (121, False)])
def test_saved_assessment_expiry_preserves_original_time_and_omits_old_conditions(age, fresh):
    row = saved_row(at=NOW-timedelta(seconds=age))
    data = snapshot(fixture_engine(saved=[row]), None, NOW)
    if fresh:
        assert data['strategy'][0]['id'] == 'decision:AAPL'
        assert data['strategy'][0]['evaluated_at'] == row['evaluated_at']
    else:
        assert unavailable(data, 'STALE')['last_evaluated_at'] == row['evaluated_at']


def test_previous_session_is_distinct_from_absent_history():
    row = saved_row(at=NOW-timedelta(days=1))
    data = snapshot(fixture_engine(saved=[row]), None, NOW)
    assert unavailable(data, 'PREVIOUS_SESSION')['last_evaluated_at'] == row['evaluated_at']
    empty = snapshot(fixture_engine(), None, NOW)
    assert empty['strategy'] == [{'id':'strategy:none', 'status':'NO_RECORDED_DECISION'}]


def test_unavailable_calendar_does_not_claim_the_record_is_from_another_session(monkeypatch):
    monkeypatch.setattr('sessionquant.market.bars.session_bounds', lambda now: None)
    data = snapshot(fixture_engine(saved=[saved_row()]), None, NOW)
    unavailable(data, 'TIME_UNKNOWN')


def test_session_classification_does_not_reset_at_korean_midnight():
    before_midnight = datetime(2026, 6, 4, 14, 59, 30, tzinfo=timezone.utc)
    after_midnight = before_midnight+timedelta(seconds=60)
    data = snapshot(fixture_engine(saved=[saved_row(at=before_midnight)]), None, after_midnight)
    assert data['strategy'][0]['evaluated_at'] == before_midnight.isoformat()
    assert data['strategy'][0]['id'] == 'decision:AAPL'


def test_other_strategy_does_not_reuse_pullback_display_cache():
    engine = fixture_engine(saved=[saved_row()], strategy='momentum')
    assert snapshot(engine, None, NOW)['strategy'] == [{'id':'strategy:none', 'status':'NO_RECORDED_DECISION'}]


def test_saved_projection_skips_unavailable_rows_deduplicates_and_emits_at_most_five():
    rows = [saved_row('OLD', NOW-timedelta(minutes=3)), saved_row('AAPL'), saved_row('AAPL'),
            *[saved_row(f'T{i}') for i in range(10)]]
    engine = fixture_engine(saved=rows)
    before = deepcopy(rows)
    facts = snapshot(engine, None, NOW)['strategy']
    assert len(facts) == 5 and len({row['symbol'] for row in facts}) == 5
    assert all(row['symbol'] != 'OLD' for row in facts)
    assert rows == before


def test_saved_projection_never_searches_past_twenty_records():
    rows = [saved_row(f'OLD{i}', NOW-timedelta(minutes=3)) for i in range(20)]
    rows.append(saved_row('SHOULD_NOT_BE_READ'))
    data = snapshot(fixture_engine(saved=rows), None, NOW)
    unavailable(data, 'STALE')
    assert 'SHOULD_NOT_BE_READ' not in str(data)


@pytest.mark.parametrize('from_cache', [True, False])
def test_recorded_checks_and_blockers_are_bounded_without_changing_engine_inputs(from_cache):
    source = saved_row() if from_cache else frame_row()
    checks = [{'key':f'check_{i}', 'label':f'조건 {i}', 'passed':False} for i in range(50)]
    if from_cache:
        source['checks'] = checks
    else:
        source['indicators']['strategy_pattern']['checks'] = checks
    source['blockers'] = [f'blocker_{i}' for i in range(50)]
    engine = (fixture_engine(saved=[source]) if from_cache
              else fixture_engine(frame={'rows':[source]}))
    before = deepcopy(source)
    fact = snapshot(engine, None, NOW)['strategy'][0]
    assert len(fact['checks']) == len(fact['blockers']) == 20
    assert source == before
