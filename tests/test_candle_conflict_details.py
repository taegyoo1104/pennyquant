"""충돌 진단은 고정 필드의 작은 요약이며 분봉 확정 정책이나 원본 값을 바꾸지 않는다."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sessionquant.market.candle_incidents import (
    CONTROL, MAX_BYTES, MAX_EVENT_BYTES, CandleIncidents, encoded, revision_details,
)
from sessionquant.market.candle_revisions import SOURCE, VALUE_FIELDS, revision_diagnostic, selected_version
from sessionquant.market.source import TossSessionSource
from sessionquant.models import Bar
from test_candle_incidents import Repo


STAMP = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)


def bar(**values):
    return replace(Bar('T001', STAMP, STAMP+timedelta(seconds=2), 100, 102, 99, 101, 100,
                       source=SOURCE, price_adjustment='raw'), **values)


@pytest.mark.parametrize(('field', 'value'), [
    ('open', 100.5), ('high', 103), ('low', 98), ('close', 101.5), ('volume', 101),
    ('source', 'PRIVATE_SOURCE_BODY'), ('price_adjustment', 'adjusted'),
])
def test_diagnostic_identifies_changed_field_without_values_or_source_body(field, value):
    now = STAMP+timedelta(seconds=61)
    rows = [bar(), bar(**{field: value}, received_at=now)]
    saved = deepcopy(rows)
    assert selected_version(rows, now) is None
    result = revision_diagnostic(rows, now)
    assert result['changed_fields'] == [field]
    assert result['latest_received_at'] == now.isoformat()
    assert result['reason'] == ('SOURCE_MISMATCH' if field in {'source', 'price_adjustment'} else 'AWAITING_REPEAT')
    assert result['confirmation_count'] == (0 if field in {'source', 'price_adjustment'} else 1)
    assert set(result) == {'minute_at', 'changed_fields', 'latest_received_at', 'confirmation_count', 'reason'}
    assert b'PRIVATE_SOURCE_BODY' not in encoded(result)
    assert rows == saved and selected_version(rows, now) is None


def test_diagnostic_distinguishes_settling_repeat_and_same_receipt_mismatch():
    early = STAMP+timedelta(seconds=10)
    rows = [bar(), bar(volume=101, received_at=early)]
    assert revision_diagnostic(rows, early)['reason'] == 'SETTLING'
    assert revision_diagnostic(rows, early)['confirmation_count'] == 0
    mature = STAMP+timedelta(seconds=61)
    assert revision_diagnostic(rows, mature)['reason'] == 'AWAITING_REPEAT'
    assert revision_diagnostic(rows, mature)['confirmation_count'] == 0
    rows.append(bar(volume=101, received_at=mature))
    assert revision_diagnostic(rows, mature)['confirmation_count'] == 1
    too_close = [*rows, bar(volume=101, received_at=mature+timedelta(seconds=3))]
    assert selected_version(too_close, mature+timedelta(seconds=3)) is None
    assert revision_diagnostic(too_close, mature+timedelta(seconds=3))['reason'] == 'MIN_INTERVAL_WAIT'
    assert revision_diagnostic(too_close, mature+timedelta(seconds=3))['confirmation_count'] == 2
    mixed = [*rows, bar(volume=102, received_at=mature)]
    assert revision_diagnostic(mixed, mature)['reason'] == 'MIXED_LATEST'
    assert selected_version(mixed, mature) is None
    confirmed = mature+timedelta(seconds=5)
    rows.append(bar(volume=101, received_at=confirmed))
    assert selected_version(rows, confirmed).volume == 101
    assert revision_diagnostic(rows, confirmed) is None
    assert revision_diagnostic(rows, mature)['confirmation_count'] == 1
    assert revision_diagnostic([], confirmed) is None
    assert revision_diagnostic([bar()], confirmed) is None


def test_source_and_archive_bound_representatives_and_strip_unlisted_fields():
    now = STAMP+timedelta(minutes=6)
    symbols = [f'T{i:03}' for i in range(10)]
    source = TossSessionSource(object())
    source.watchlist = SimpleNamespace(state={'focus': [{'ticker': symbol} for symbol in symbols]})
    rows = {}
    for symbol in symbols:
        rows[symbol] = []
        for minutes in range(5):
            stamp = STAMP+timedelta(minutes=minutes)
            rows[symbol].extend([
                bar(symbol=symbol, timestamp=stamp, received_at=stamp+timedelta(seconds=2)),
                bar(symbol=symbol, timestamp=stamp, received_at=now,
                    open=100.5, high=103, low=98, close=101.5, volume=101,
                    source='PRIVATE_SOURCE_BODY', price_adjustment='adjusted'),
            ])
    source.restore_seen(rows)
    source._publish_conflicts(now)
    state = source.watchlist.state
    for symbol in symbols:
        conflict = state['candle_conflicts_v1'][symbol]
        assert conflict['count'] == 5
        assert len(conflict['minutes']) == len(conflict['details']) == 3
        assert conflict['details'][0]['changed_fields'] == list(VALUE_FIELDS)
        for detail in conflict['details']:
            detail.update(raw_response='PRIVATE_RESPONSE_BODY', open=100.5)
            detail['changed_fields'].append('PRIVATE_FIELD_NAME')
        conflict['details'].append({'minute_at': now.isoformat(), 'raw_response': 'PRIVATE_FOURTH'})
    repo = Repo()
    recorder = CandleIncidents(repo)
    recorder.observe(state, {'elapsed_seconds': 1}, now)
    saved = repo.saved[CONTROL]
    event = saved['events'][0]
    assert event['affected_count'] == 10
    assert 1 <= len(event['symbols']) <= 3
    assert all(len(item['conflicts']) <= 3 for item in event['symbols'])
    assert len(encoded(event)) <= MAX_EVENT_BYTES and len(encoded(saved)) <= MAX_BYTES
    assert b'PRIVATE' not in encoded(saved)
    assert all(set(detail) == {'minute_at', 'changed_fields', 'latest_received_at', 'confirmation_count', 'reason'}
               for item in event['symbols'] for detail in item['conflicts'])
    recorder.observe(state, {'elapsed_seconds': 1}, now+timedelta(seconds=299))
    assert len(repo.writes) == 1


def test_archive_diagnostic_sanitizer_rejects_invalid_fields():
    assert revision_details(None) == []
    assert revision_details({}) == []
    result = revision_details([None, {}, {'minute_at': STAMP.isoformat(), 'changed_fields': 'volume',
        'latest_received_at': 'PRIVATE_TIME', 'confirmation_count': True, 'reason': ['PRIVATE_REASON']}])
    assert result == [{'minute_at': STAMP.isoformat(), 'changed_fields': [], 'latest_received_at': None,
                       'confirmation_count': None, 'reason': None}]
