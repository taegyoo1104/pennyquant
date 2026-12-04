"""호스트 저장 공간 감시의 만료·실행 구분과 신규 매수 차단을 검사한다."""
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.live.storage import StorageGate
from sessionquant.live.strategy_session import submission_guard
from test_live_strategy_execution import NOW, buy, sell


def status_file(tmp_path, **changes):
    path = tmp_path / 'storage.json'
    data = {'version': 1, 'run_id': 'host-run', 'status': 'OK', 'checked_at': NOW.isoformat()}
    data.update(changes)
    path.write_text(json.dumps(data))
    return path


def test_fresh_status_and_normal_refresh_race_allow_buys(tmp_path):
    for checked in (NOW, NOW + timedelta(seconds=1), NOW - timedelta(seconds=30)):
        gate = StorageGate(path=status_file(tmp_path, checked_at=checked.isoformat()), run_id='host-run')
        assert gate.permits(NOW)


@pytest.mark.parametrize('change', [
    {'run_id': 'previous-run'}, {'version': True}, {'version': 2}, {'status': 'BLOCKED'},
    {'status': 'UNKNOWN'}, {'checked_at': (NOW - timedelta(seconds=31)).isoformat()},
    {'checked_at': (NOW + timedelta(seconds=6)).isoformat()}, {'checked_at': None},
])
def test_invalid_health_latches_new_buy_block_even_after_file_recovers(tmp_path, change):
    path = status_file(tmp_path, **change)
    gate = StorageGate(path=path, run_id='host-run')
    assert not gate.permits(NOW)
    status_file(tmp_path)
    assert not gate.permits(NOW)
    assert '신규 매수' in gate.reason


@pytest.mark.parametrize('payload', [None, 'not json', '[]', 'x' * 8193])
def test_missing_or_invalid_file_cannot_authorize_buy(tmp_path, payload):
    path = tmp_path / 'storage.json'
    if payload is not None:
        path.write_text(payload)
    assert not StorageGate(path=path, run_id='host-run').permits(NOW)


def test_partial_host_configuration_fails_closed(tmp_path, monkeypatch):
    monkeypatch.delenv('SQ_LIVE_HEALTH_PATH', raising=False)
    monkeypatch.delenv('SQ_LIVE_HEALTH_RUN_ID', raising=False)
    assert StorageGate().permits(NOW)
    assert not StorageGate(path=status_file(tmp_path), run_id='').permits(NOW)
    assert not StorageGate(path='', run_id='host-run').permits(NOW)


def test_failed_storage_blocks_buy_but_keeps_confirmed_quantity_sell(tmp_path):
    gate = StorageGate(path=status_file(tmp_path, status='BLOCKED'), run_id='host-run')
    engine = SimpleNamespace(failed=False, broker=SimpleNamespace(failed=False,
        positions={'AAPL': SimpleNamespace(qty=1)}))
    guard = submission_guard(engine, None, None, gate)
    with pytest.raises(CapabilityUnavailable, match='저장 공간'):
        guard(buy(), NOW)
    assert guard(sell(qty='1'), NOW)
    with pytest.raises(CapabilityUnavailable, match='관리 잔량'):
        guard(sell(qty='2'), NOW)
