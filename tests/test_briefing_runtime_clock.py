"""뉴스 브리핑은 시세 수신 시각 대신 수집·처리 뒤의 실제 기준 시각을 사용한다."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sessionquant import session_runtime
from sessionquant.market.source import MarketBatch
from sessionquant.market.universe import UniverseStore
from sessionquant.models import Quote, utc
from sessionquant.session_config import SessionConfig
from sessionquant.session_engine import SessionEngine


async def test_runtime_briefing_uses_one_fresh_clock_after_market_batch_and_tick(tmp_path, monkeypatch):
    opened = datetime(2026, 11, 13, 16, tzinfo=timezone.utc)
    clock, monotonic = [opened], [0]
    engines, briefings = [], []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock[0]
            clock[0] += timedelta(seconds=1)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    def monotonic_now():
        monotonic[0] += 20
        return monotonic[0]

    def capture_engine(*args, **kwargs):
        engine = SessionEngine(*args, **kwargs)
        engines.append(engine)
        return engine

    class Market:
        async def poll(self, *args, **kwargs):
            return MarketBatch(quotes=[Quote('AAPL', opened, opened, 100, 100.01, 100, 100)])

        async def aclose(self):
            pass

    class Analyzer:
        def __init__(self, *args, **kwargs):
            pass

        async def aclose(self):
            pass

    class Explainer:
        def __init__(self, *args, **kwargs):
            pass

        async def refresh(self, data, now):
            engine = engines[0]
            briefings.append((data, now, engine.selection_frame, list(engine._lab_rows)))

    monkeypatch.setattr(session_runtime, 'datetime', Clock)
    # asyncio의 내부 시계는 바꾸지 않고 운영 루프의 예약만 빠르게 진행한다.
    monkeypatch.setattr(session_runtime, 'time', SimpleNamespace(monotonic=monotonic_now))
    monkeypatch.setattr(session_runtime, 'SessionEngine', capture_engine)
    monkeypatch.setattr(session_runtime, 'TossSessionSource', lambda **kwargs: Market())
    monkeypatch.setattr('sessionquant.macro.analysis.BudgetedAnalyzer', Analyzer)
    monkeypatch.setattr('sessionquant.strategy_explanation.StrategyExplainer', Explainer)
    universe = tmp_path/'universe.json'
    UniverseStore(universe).refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=opened)
    config = SessionConfig(database_backend='sqlite', db_path=tmp_path/'runtime.db', universe_path=universe,
        source='toss', strategy='pullback_simple', news_enabled=False, watchlist_enabled=False,
        actual_account_monitor_enabled=False, market_filter_enabled=False, recording_enabled=False,
        strategy_explanation={'enabled': True})

    await session_runtime.run_session(config, no_dashboard=True, max_cycles=1, desktop_notifications=False)

    captured = [(data, now, frame, saved) for data, now, frame, saved in briefings if saved]
    assert len(captured) == 1
    data, now, frame, saved = captured[0]
    assert frame is None  # 빈 점검 틱까지 처리한 이후에 브리핑 기준 시각을 읽는다.
    evaluated = utc(saved[0]['evaluated_at'])
    assert opened <= evaluated < utc(data['as_of']) == now
    assert set(data) == {'as_of', 'synthetic', 'market'}
    assert data['market'][0]['status'] == 'NO_RECENT_ANALYZED_NEWS'
    assert not engines[0].broker.orders and not engines[0].broker.fills
