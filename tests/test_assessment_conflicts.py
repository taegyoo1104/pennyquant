"""실제 분봉 평가·저장·화면 경로에서 수집 충돌과 전략 입력 충돌을 구분한다."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from sessionquant.dashboard.focus_summary import focus_rows
from sessionquant.dashboard.home_cards import focus_cards
from sessionquant.database.repository import Repository
from sessionquant.market.bars import session_bounds
from sessionquant.market.candle_revisions import SOURCE
from sessionquant.market.eligibility import toss_eligibility
from sessionquant.market.universe import UniverseStore
from sessionquant.models import Bar, Quote, jsonable
from sessionquant.session_engine import SessionEngine, event_time


NOW = datetime(2026, 11, 30, 16, 26, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize('conflict_minute,expected_conflicts,expected_five', [
    (116, 0, 25),  # 16:26 충돌은 아직 16:25 확정 5분봉에 포함되지 않는다.
    (114, 1, 20),  # 16:24 충돌로 사용 가능한 5분봉이 16:20으로 밀린다.
    (40, 1, 25),   # 이전 당일 분봉도 VWAP·지표 연속성의 입력이다.
])
def test_persisted_conflict_scope_matches_required_closed_bars(
        tmp_path, conflict_minute, expected_conflicts, expected_five):
    opened, _ = session_bounds(NOW)
    closes = [100+.1*i for i in range(20)]+[101.85, 101.8, 102.05, 102.05]
    bars = []
    for minute in range(1, 117):
        close = closes[(minute-1)//5]
        bars.append(Bar('TSLA', opened+timedelta(minutes=minute),
                        opened+timedelta(minutes=minute, seconds=2),
                        close, close+.15, close-.15, close, 80_000,
                        source=SOURCE, price_adjustment='raw'))
    bars.append(replace(bars[conflict_minute-1], volume=80_001,
                        received_at=NOW-timedelta(seconds=1)))
    # 과거 거래일의 충돌은 당일 전략 충돌 수에 포함하지 않는다.
    prior = replace(bars[0], timestamp=bars[0].timestamp-timedelta(days=3),
                    received_at=bars[0].received_at-timedelta(days=3))
    bars.extend([prior, replace(prior, volume=80_002)])
    universe = UniverseStore()
    universe.refresh(['TSLA'], source='SYNTHETIC_FIXTURE', observed_at=opened-timedelta(days=1))
    repo = Repository(tmp_path/'conflict-display.db', backend='sqlite')
    try:
        engine = SessionEngine(repo, universe, strategy='pullback_simple', synthetic=True,
            strict_market_data=True, paper_data_policy='observed_paper_v1', use_market_filter=False,
            use_news=False, candidate_settings={'enabled':True, 'use_sector_score':False})
        events = [{'kind':'bar', 'data':jsonable(bar)} for bar in bars]
        events.append({'kind':'eligibility', 'data':jsonable(toss_eligibility('TSLA',
            {'symbol':'TSLA', 'status':'ACTIVE', 'market':'NASDAQ', 'currency':'USD'}, opened))})
        events.append({'kind':'quote', 'data':jsonable(
            Quote('TSLA', NOW, NOW, 102.04, 102.06, 1000, 1000, False, False, 'NASDAQ'))})
        engine.apply_batch(sorted(events, key=event_time), NOW)
        assessments = repo.get_control('sessionquant_context')['strategy_lab']
        saved = assessments['rows'][0]
        quality = engine.market.quality_rows['TSLA']
        assert saved['bar_conflicts'] == quality['bars']['conflicting_minutes'] == 1
        assert saved['strategy_bar_conflicts'] == expected_conflicts
        assert saved['progress']['five_at'] == NOW.replace(minute=expected_five, second=0).isoformat()
        state = {'status':'VALID', 'updated_at':NOW.isoformat(), 'items':[{
            'ticker':'TSLA', 'focused':True, 'last_price':'102.05', 'last_price_at':NOW.isoformat(),
            'focus_monitor_until':(NOW+timedelta(minutes=20)).isoformat()}]}
        card = focus_cards(state, assessments, now=NOW)[0]
        table = focus_rows(state, NOW, assessments=assessments)[0]
        if expected_conflicts:
            assert 'last_valid_assessment' not in saved
            assert card['title'] == table['판단 상태'] == '분봉 값 충돌'
            assert card['assessment_code'] == 'BAR_CONFLICT' and not card['stage_fresh']
            assert saved['order_status'] == 'BLOCKED' and not repo.all('order_intents')
        else:
            assert saved['last_valid_assessment']['stage'] == 'REBOUND'
            assert quality['strategy_bars']['status'] == 'COMPLETE'
            assert card['assessment_code'] == 'CURRENT' and card['stage_fresh']
            assert table['판단 상태'] == '최신 판단'
            assert card['stage'] == 'REBOUND' and saved['order_status'] == 'APPROVED'
            assert '보류' not in card['explanation'] and '승인' in table['주문 판단']
            assert len(repo.all('order_intents')) == 1
    finally:
        repo.close()
