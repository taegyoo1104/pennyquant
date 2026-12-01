"""값 정정 확인은 다음 분까지 불필요하게 기다리지 않으며 기존 요청 제한을 지킨다."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from sessionquant.market.candle_revisions import SOURCE, selected_version
from sessionquant.market.engine import MarketEngine
from sessionquant.market.source import TossSessionSource
from sessionquant.models import Bar
from test_watchlist_source import Market
from watchlist_fixtures import NOW, context


def original(stamp):
    return Bar('T001', stamp, stamp+timedelta(seconds=2), 100, 102, 99, 101, 100,
               source=SOURCE, price_adjustment='raw')


async def test_revised_bar_reaches_engine_after_bounded_confirmation_without_waiting_next_minute(tmp_path, monkeypatch):
    repo, _, _, _, manager = context(tmp_path)
    clock = SimpleNamespace(now=NOW+timedelta(minutes=5, seconds=1))
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: [])
    old = original(NOW+timedelta(minutes=4))
    engine = MarketEngine(None)
    engine.on_bar(old)
    attempts = []

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            attempts.append(clock.now)
            return [replace(old, volume=101, received_at=clock.now),
                    replace(original(clock.now.replace(second=0)), received_at=clock.now)], None

    def delivered(batch):
        for bar in batch.bars:
            engine.on_bar(bar)

    try:
        source = TossSessionSource(Client(lambda: clock.now), clock=lambda: clock.now, watchlist=manager,
            include_benchmarks=False, current_session_only=True, history_pages_per_cycle=0,
            on_priority_batch=delivered, quote_feed=SimpleNamespace(latest=lambda *a: object()))
        source.restore_seen(engine.bars)
        await source.poll([], priority_symbols=['T001'])
        assert manager.state['candle_refresh_v1']['T001']['status'] == 'AWAITING_CONFIRMATION'
        minute = lambda: [b for b in engine.bars['T001'] if b.timestamp == old.timestamp]
        assert selected_version(minute(), clock.now) is None
        clock.now += timedelta(seconds=9)
        await source.poll([], priority_symbols=['T001'])
        assert len(attempts) == 1
        clock.now += timedelta(seconds=1)
        await source.poll([], priority_symbols=['T001'])
        assert len(attempts) == 2
        assert selected_version(minute(), clock.now).volume == 101
        assert manager.state['candle_refresh_v1']['T001']['status'] == 'RECEIVED'
        retained = len(engine.bars['T001'])
        clock.now += timedelta(seconds=20)
        await source.poll([], priority_symbols=['T001'])
        assert len(attempts) == 2 and len(engine.bars['T001']) == retained
        assert repo.all('orders') == []
    finally:
        repo.close()


@pytest.mark.parametrize('case', ['unsettled', 'not_returned', 'other_source', 'resolved', 'previous_session'])
def test_unhelpful_confirmation_reads_are_not_scheduled(case):
    now = NOW+timedelta(minutes=5, seconds=1)
    old = original(now.replace(second=0)-timedelta(minutes=2))
    if case == 'unsettled':
        old = original(now.replace(second=0))
    if case == 'other_source':
        old = replace(old, source='OTHER')
    if case == 'previous_session':
        old = original(old.timestamp-timedelta(days=1))
    changed = replace(old, volume=101, received_at=now-timedelta(seconds=10))
    if case == 'unsettled':
        old = replace(old, received_at=now)
        changed = replace(changed, received_at=now)
    source = TossSessionSource(client=object())
    rows = [old, changed]
    if case == 'resolved':
        rows.append(replace(changed, received_at=now))
    source.restore_seen({'T001': rows})
    response = [] if case == 'not_returned' else [replace(changed, received_at=now)]
    assert source._pending_confirmations('T001', response, now) == []


@pytest.mark.parametrize('mode', ['changing', 'mixed', 'cached', 'throttle'])
async def test_confirmation_retries_share_cap_backoff_and_survive_source_restart(tmp_path, monkeypatch, mode):
    repo, _, _, _, manager = context(tmp_path)
    clock = SimpleNamespace(now=NOW+timedelta(minutes=5, seconds=1))
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: [])
    old = original(NOW+timedelta(minutes=4))
    engine = MarketEngine(None)
    engine.on_bar(old)
    attempts = []
    receipt = clock.now

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            attempts.append(clock.now)
            if mode == 'throttle' and len(attempts) == 2:
                httpx.Response(429, headers={'Retry-After': '120'},
                    request=httpx.Request('GET', 'https://fake.test/candles')).raise_for_status()
            changed = replace(old, volume=100+len(attempts) if mode == 'changing' else 101,
                              received_at=receipt if mode == 'cached' else clock.now)
            rows = [changed, replace(original(clock.now.replace(second=0)), received_at=clock.now)]
            if mode == 'mixed':
                rows.append(replace(old, received_at=clock.now))
            return rows, None

    try:
        for offset in (0, 10, 20, 30, 40, 50):
            clock.now = receipt+timedelta(seconds=offset)
            source = TossSessionSource(Client(lambda: clock.now), clock=lambda: clock.now, watchlist=manager,
                include_benchmarks=False, current_session_only=True, history_pages_per_cycle=0, max_api_calls=8,
                quote_feed=SimpleNamespace(latest=lambda *a: object()))
            source.restore_seen(engine.bars)
            batch = await source.poll([], priority_symbols=['T001'])
            for bar in batch.bars:
                engine.on_bar(bar)
            assert manager.state['last_cycle_calls'] <= 8
        assert len(attempts) == (2 if mode == 'throttle' else 3)
        rows = [b for b in engine.bars['T001'] if b.timestamp == old.timestamp]
        assert selected_version(rows, clock.now) is None
        assert repo.all('orders') == []
    finally:
        repo.close()


async def test_confirmation_retry_yields_to_focus_symbol_not_yet_fetched_this_minute(tmp_path, monkeypatch):
    repo, _, _, _, manager = context(tmp_path)
    now = NOW+timedelta(minutes=5, seconds=20)
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: ['T001', 'T002'])
    earlier = now-timedelta(seconds=15)
    manager.state['last_bars_fetch'] = {'T001': earlier.isoformat()}
    manager.state['last_candle_attempt'] = {'T001': earlier.isoformat()}
    manager.state['candle_refresh_v1'] = {'T001': {
        'target_at':now.replace(second=0).isoformat(), 'attempted_at':earlier.isoformat(),
        'attempts':1, 'status':'AWAITING_CONFIRMATION'}}
    requests = []

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            requests.append(symbol)
            return [replace(original(now.replace(second=0)), symbol=symbol, received_at=now)], None

    try:
        source = TossSessionSource(Client(lambda: now), clock=lambda: now, watchlist=manager,
            candidates_per_cycle=1, include_benchmarks=False, current_session_only=True,
            history_pages_per_cycle=0, quote_feed=SimpleNamespace(latest=lambda *a: object()))
        await source.poll([])
        assert requests == ['T002']
        await source.poll([])
        assert requests == ['T002', 'T001']
        assert manager.state['last_cycle_calls'] <= source.max_api_calls
    finally:
        repo.close()
