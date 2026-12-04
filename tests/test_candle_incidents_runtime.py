"""실제 실행기의 지연된 스트림 연결 순서에서도 제한된 분봉 진단을 보관한다."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from sessionquant.market.candle_incidents import CONTROL, MAX_BYTES, MAX_EVENT_BYTES, encoded
from sessionquant.market.candle_revisions import SOURCE
from sessionquant.market.source import TossSessionSource
from sessionquant.models import Bar
from test_watchlist_source import Market
from watchlist_fixtures import NOW, context


async def test_runtime_attaches_stream_after_source_creation_and_records_conflicts(tmp_path, monkeypatch):
    repo, _, _, _, manager = context(tmp_path)
    clock = SimpleNamespace(now=NOW+timedelta(minutes=5, seconds=1))
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: [])
    stamp = NOW+timedelta(minutes=4)
    old = Bar('T001', stamp, stamp+timedelta(seconds=2), 100, 102, 99, 101, 100,
              source=SOURCE, price_adjustment='raw')
    requests = []

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            requests.append(clock.now)
            return [replace(old, volume=100+len(requests), received_at=clock.now),
                    replace(old, timestamp=clock.now.replace(second=0), received_at=clock.now)], None

    try:
        # 공통 실행기는 수집기를 먼저 만들고 같은 클라이언트의 스트림을 나중에 연결한다.
        source = TossSessionSource(Client(lambda: clock.now), clock=lambda: clock.now, watchlist=manager,
            include_benchmarks=False, current_session_only=True, history_pages_per_cycle=0)
        source.restore_seen({'T001': [old]})
        source.quote_feed = SimpleNamespace(latest=lambda *args: None)
        await source.poll([], priority_symbols=['T001'])
        archive = repo.get_control(CONTROL)
        assert archive is not None
        event = archive['events'][0]
        assert event['reasons'] == ['CANDLE_CONFLICT']
        assert event['symbols'][0]['symbol'] == 'T001'
        assert event['symbols'][0]['conflict_at'] == [stamp.isoformat()]
        assert event['symbols'][0]['conflicts'] == [{'minute_at': stamp.isoformat(),
            'changed_fields': ['volume'], 'latest_received_at': clock.now.isoformat(),
            'confirmation_count': 1, 'reason': 'AWAITING_REPEAT'}]
        assert manager.state['candle_conflicts_v1']['T001']['count'] == 1
        saved_state = repo.get_control('watchlist_scan_state_v1')
        assert saved_state['candle_conflicts_v1'] == manager.state['candle_conflicts_v1']
        assert saved_state['candle_conflicts_status_v1'] == {
            'status': 'READY', 'observed_at': clock.now.isoformat()}
        recorder = source._candle_incidents

        # 매 폴링마다 기록기를 새로 만들거나 같은 문제를 계속 저장하지 않는다.
        for seconds in (1, 9, 10, 20, 299):
            clock.now = NOW+timedelta(minutes=5, seconds=1+seconds)
            await source.poll([], priority_symbols=['T001'])
            assert source._candle_incidents is recorder
            assert len(repo.get_control(CONTROL)['events']) == 1
        clock.now = NOW+timedelta(minutes=10, seconds=1)
        await source.poll([], priority_symbols=['T001'])
        saved = repo.get_control(CONTROL)
        assert len(saved['events']) == 2
        assert len(encoded(saved)) <= MAX_BYTES
        assert all(len(encoded(item)) <= MAX_EVENT_BYTES for item in saved['events'])
        assert repo.all('orders') == []
    finally:
        repo.close()


async def test_rest_only_source_does_not_enable_stream_incident_recording(tmp_path, monkeypatch):
    repo, _, _, _, manager = context(tmp_path)
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: [])
    now = NOW+timedelta(minutes=5, seconds=1)
    try:
        source = TossSessionSource(Market(lambda: now), clock=lambda: now, watchlist=manager,
            include_benchmarks=False, current_session_only=True, history_pages_per_cycle=0)
        await source.poll([])
        assert source._candle_incidents is None
        assert repo.get_control(CONTROL) is None
        assert 'candle_conflicts_v1' not in manager.state
        assert 'candle_conflicts_status_v1' not in manager.state
        assert repo.all('orders') == []
    finally:
        repo.close()


@pytest.mark.parametrize('failure', ['summary', 'initialization', 'record'])
async def test_diagnostic_failure_preserves_market_batch_and_throttles_private_free_warning(
        tmp_path, monkeypatch, caplog, failure):
    repo, _, _, _, manager = context(tmp_path)
    clock = SimpleNamespace(now=NOW+timedelta(minutes=5, seconds=1))
    monkeypatch.setattr(manager, 'light_symbols', lambda now: [])
    monkeypatch.setattr(manager, 'focus', lambda now: [])
    stamp = NOW+timedelta(minutes=4)
    old = Bar('T001', stamp, stamp+timedelta(seconds=2), 100, 102, 99, 101, 100,
              source=SOURCE, price_adjustment='raw')
    requests = []

    class Client(Market):
        async def candles(self, symbol, **kwargs):
            requests.append(clock.now)
            return [replace(old, volume=100+len(requests), received_at=clock.now),
                    replace(old, timestamp=clock.now.replace(second=0), received_at=clock.now)], None

    def broken(*args, **kwargs):
        raise RuntimeError('PRIVATE diagnostic exception body')

    try:
        source = TossSessionSource(Client(lambda: clock.now), clock=lambda: clock.now, watchlist=manager,
            include_benchmarks=False, current_session_only=True, history_pages_per_cycle=0)
        source.restore_seen({'T001': [old]})
        source.quote_feed = SimpleNamespace(latest=lambda *args: None)
        manager.state['candle_conflicts_v1'] = {'OLD': {'count': 999}}
        with monkeypatch.context() as patch:
            if failure == 'summary':
                patch.setattr('sessionquant.market.candle_revisions.revision_diagnostic', broken)
            elif failure == 'initialization':
                patch.setattr('sessionquant.market.candle_incidents.CandleIncidents', broken)
            else:
                patch.setattr('sessionquant.market.candle_incidents.CandleIncidents.observe', broken)
            batch = await source.poll([], priority_symbols=['T001'])
            assert len(batch.bars) == 2 and batch.observed_at == clock.now
            assert not batch.errors
            saved = repo.get_control('watchlist_scan_state_v1')
            if failure == 'summary':
                assert 'candle_conflicts_v1' not in saved
                assert saved['candle_conflicts_status_v1'] == {
                    'status': 'UNKNOWN', 'observed_at': clock.now.isoformat()}
            else:
                assert saved['candle_conflicts_v1']['T001']['count'] == 1
                assert saved['candle_conflicts_status_v1']['status'] == 'READY'
            for seconds in (1, 2, 3):
                clock.now = NOW+timedelta(minutes=5, seconds=1+seconds)
                await source.poll([], priority_symbols=['T001'])
        warnings = [record for record in caplog.records if record.name == 'sessionquant.market.source']
        assert len(warnings) == 1 and 'PRIVATE' not in caplog.text
        clock.now = NOW+timedelta(minutes=5, seconds=12)
        resumed = await source.poll([], priority_symbols=['T001'])
        assert resumed.bars
        saved = repo.get_control('watchlist_scan_state_v1')
        assert saved['candle_conflicts_status_v1'] == {'status': 'READY', 'observed_at': clock.now.isoformat()}
        assert saved['candle_conflicts_v1']['T001']['count'] == 1
        assert repo.get_control(CONTROL)['events'][-1]['symbols'][0]['symbol'] == 'T001'
        assert repo.all('orders') == []
    finally:
        repo.close()
