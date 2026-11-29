"""웹소켓 집중 대상이 현재 봉을 받기 위해 수집기 5회 순환을 기다려서는 안 된다."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

from sessionquant.market.source import TossSessionSource
from sessionquant.session_config import load_session_config
from sessionquant.watchlist.selection import WatchlistManager
from test_watchlist_source import Market
from watchlist_fixtures import NOW, context, observe


async def test_websocket_profile_refreshes_all_ten_focus_bars_in_one_turn(tmp_path):
    repo, universe, config, provider, _ = context(tmp_path, size=50)
    config = replace(config, strategy='pullback_simple', focus_selection='turnover', focus_size=10)
    manager = WatchlistManager(repo, universe, config, provider=provider, clock=lambda: NOW, allow_synthetic=True)
    profile = load_session_config('config/sessionquant.strategy-lab-websocket.example.yaml')
    clock = lambda: NOW+timedelta(seconds=60)
    try:
        await manager.refresh(NOW)
        observe(manager)
        client = Market(clock)
        delivered = []
        source = TossSessionSource(client, clock=clock, watchlist=manager,
            candidates_per_cycle=profile.symbols_per_cycle, include_benchmarks=False,
            current_session_only=True, quote_feed=SimpleNamespace(latest=lambda *a: None),
            on_priority_batch=lambda batch: delivered.extend(batch.bars),
            history_pages_per_cycle=0, watchlist_candles_per_cycle=0)
        await source.poll([])
        focus = set(manager.focus(clock()))
        assert len(focus) == 10
        assert {b.symbol for b in delivered} == focus
        assert not [row for row in client.calls if row[0] == 'quote']
        assert manager.state['last_cycle_calls'] <= source.max_api_calls
        # 같은 분 구간에서는 동일한 확정봉을 반복해서 가져오지 않는다.
        client.calls.clear()
        await source.poll([])
        assert not [row for row in client.calls if row[0] == 'candles']
    finally:
        repo.close()


async def test_websocket_candle_attempts_stay_fair_when_deadline_crosses_minute(tmp_path, monkeypatch):
    import sessionquant.market.source as module
    repo, universe, config, provider, _ = context(tmp_path, size=50)
    config = replace(config, strategy='pullback_simple', focus_selection='turnover', focus_size=10)
    elapsed = [60.]
    clock = lambda: NOW+timedelta(seconds=elapsed[0])
    monkeypatch.setattr(module, 'monotonic', lambda: elapsed[0])
    manager = WatchlistManager(repo, universe, config, provider=provider, clock=clock, allow_synthetic=True)

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            result = await super().candles(symbol, **kwargs)
            elapsed[0] += 5  # 각 5초 구간에서는 호출을 한 번만 수행할 수 있다.
            return result

    try:
        await manager.refresh(NOW)
        observe(manager)
        client = Client(clock)
        source = TossSessionSource(client, clock=clock, watchlist=manager,
            candidates_per_cycle=10, include_benchmarks=False,
            quote_feed=SimpleNamespace(latest=lambda *a: None), max_cycle_seconds=5,
            history_pages_per_cycle=0, watchlist_candles_per_cycle=0)
        for _ in range(10):
            await source.poll([])
            # 회차 사이에 관련 없는 작업을 시뮬레이션한다. 모든 종목의 조회 시점이 다시 도래하므로,
            # 동일한 스트림 조회 시각으로 정렬하면 뒤쪽 종목이 계속 밀리게 된다.
            elapsed[0] += 60
        fetched = [symbol for kind, symbol in client.calls if kind == 'candles']
        assert len(fetched) == 10
        assert len(set(fetched)) == 10
    finally:
        repo.close()
