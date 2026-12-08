"""뉴스 브리핑은 계좌·전략 상태를 읽지 않고 최근 분석 뉴스만 사용한다."""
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


def story(identifier='recent', *, age=60, **changes):
    value = {'id': identifier, 'ticker': 'AAPL', 'category': 'earnings',
             'published_at': (NOW-timedelta(seconds=age)).isoformat(),
             'analyzed_at': NOW.isoformat(), 'reason': '회사가 실적을 발표했습니다.',
             'status': 'UNCERTAIN', 'requires_verification': True, 'llm_call_ids': ['analysis-call']}
    value.update(changes)
    return value


def news(*rows):
    return SimpleNamespace(_analyses={str(index): row for index, row in enumerate(rows)})


def test_real_engine_tick_and_restart_do_not_add_strategy_or_ledger_to_briefing(tmp_path):
    repo = Repository(tmp_path/'briefing-context.db', backend='sqlite')
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=NOW-timedelta(days=1))
    options = {'strategy': 'pullback_simple', 'synthetic': True, 'use_market_filter': False,
               'use_news': False, 'candidate_settings': {'enabled': True, 'use_sector_score': False}}
    try:
        engine = SessionEngine(repo, universe, **options)
        quote = Quote('AAPL', NOW, NOW, 100, 101, 100, 100, False, False, 'NASDAQ')
        engine.apply_batch([{'kind': 'quote', 'data': jsonable(quote)}], NOW)
        initial = snapshot(engine, news(story()), NOW)
        engine.tick(NOW+timedelta(seconds=1))
        assert engine.selection_frame is None and engine._lab_rows
        engine = SessionEngine(repo, universe, restore=True, **options)
        before_rows, before_ledger = deepcopy(engine._lab_rows), deepcopy(engine.broker.to_state())
        statements = []
        repo.db.set_trace_callback(statements.append)
        restored = snapshot(engine, news(story()), NOW+timedelta(seconds=2))
        repo.db.set_trace_callback(None)
        assert statements == []
        assert fingerprint(restored) == fingerprint(initial)
        assert set(restored) == {'as_of', 'synthetic', 'market'}
        assert engine._lab_rows == before_rows and engine.broker.to_state() == before_ledger
        assert not repo.all('orders') and not repo.all('executions')
    finally:
        repo.close()


def test_snapshot_never_reads_private_broker_or_strategy_properties():
    class Engine:
        synthetic = False

        def __getattr__(self, key):
            raise AssertionError('뉴스 브리핑에서 불필요한 엔진 속성을 읽었습니다: '+key)

    result = snapshot(Engine(), news(story()), NOW)
    assert result['market'][0]['summary'] == '회사가 실적을 발표했습니다.'
    assert set(result) == {'as_of', 'synthetic', 'market'}


@pytest.mark.parametrize('age, eligible', [(86399, True), (86400, True), (86401, False)])
def test_news_publication_age_not_analysis_time_controls_freshness(age, eligible):
    data = snapshot(SimpleNamespace(synthetic=False), news(story(age=age)), NOW)
    assert (data['market'][0]['id'] == 'news:recent') is eligible
    if not eligible:
        assert data['market'][0]['status'] == 'NO_RECENT_ANALYZED_NEWS'


@pytest.mark.parametrize('changes', [
    {'error': 'analysis failed'}, {'llm_call_ids': []}, {'published_at': None},
    {'published_at': 'not a timestamp'}, {'analyzed_at': 'not a timestamp'},
    {'published_at': NOW.replace(tzinfo=None).isoformat()},
    {'analyzed_at': (NOW+timedelta(seconds=1)).isoformat()},
    {'published_at': (NOW+timedelta(seconds=1)).isoformat()},
])
def test_unverified_or_invalid_news_is_not_used_as_a_market_fact(changes):
    data = snapshot(SimpleNamespace(synthetic=False), news(story(**changes)), NOW)
    assert data['market'][0]['status'] == 'NO_RECENT_ANALYZED_NEWS'
    assert 'summary' not in data['market'][0]


def test_news_selection_remains_bounded_and_preserves_source_time_and_uncertainty():
    rows = [story(str(index), analyzed_at=(NOW-timedelta(seconds=index)).isoformat(),
                  reason='가'*1000) for index in range(8)]
    owner = news(*reversed(rows))
    original = deepcopy(owner._analyses)
    result = snapshot(SimpleNamespace(synthetic=False), owner, NOW)
    assert [row['id'] for row in result['market']] == ['news:0', 'news:1', 'news:2', 'news:3']
    assert all(len(row['summary']) <= 800 and row['requires_verification'] is True for row in result['market'])
    assert result['market'][0]['published_at'] == rows[0]['published_at']
    assert result['market'][0]['analyzed_at'] == rows[0]['analyzed_at']
    assert owner._analyses == original


def test_quote_time_and_legacy_trading_context_do_not_change_news_fingerprint():
    first = snapshot(SimpleNamespace(synthetic=False), news(story()), NOW)
    later = deepcopy(first)
    later.update(as_of=(NOW+timedelta(hours=1)).isoformat(), strategy_name='other-strategy',
                 execution_mode='live', strategy=[{'blockers': ['changed']}],
                 trades=[{'price': '900', 'realized_pnl': '50'}])
    assert fingerprint(first) == fingerprint(later)
    later['market'][0]['summary'] = '회사가 정정 공시를 발표했습니다.'
    assert fingerprint(first) != fingerprint(later)
