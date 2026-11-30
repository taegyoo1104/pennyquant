from copy import deepcopy
from datetime import datetime, timezone

import pytest

from sessionquant.dashboard.labels import display_rows
from sessionquant.dashboard.time_display import timestamp


@pytest.mark.parametrize('value,expected', [
    ('2026-11-29T15:59:59.999999Z', '11.30 00:59 KST'),
    ('2026-11-29T10:12:47.123456-05:00', '11.30 00:12 KST'),
    (datetime(2026, 11, 29, 15, 59, 59, 999999, tzinfo=timezone.utc), '11.30 00:59 KST'),
    ('2026-11-29T15:59:59.123', '시간대 확인 필요'),
    (None, '—'), ('', '—'), ('bad clock', '시각 확인 필요'),
])
def test_clock_display_preserves_minute_without_rounding_or_assuming_timezone(value, expected):
    assert timestamp(value) == expected


def test_table_times_are_readable_without_changing_source_or_identifiers():
    at = '2026-11-29T15:59:59.123456Z'
    rows = [{'observed_at': at, 'finished_at': datetime.fromisoformat(at),
             'timestamp': '2026-11-29T15:59:59', 'id': at, '제목': at,
             'data': {'received_at': at}, 'events': [at], 'latency': 0.12345}]
    original = deepcopy(rows)
    visible, _ = display_rows(rows)
    assert rows == original
    assert visible[0]['확인 시각'] == visible[0]['완료 시각'] == '11.30 00:59 KST'
    assert visible[0]['시각'] == '시간대 확인 필요'
    assert visible[0]['기록 번호'] == visible[0]['제목'] == at
    assert any('수신 시각: 11.30 00:59 KST' == value for value in visible[0].values())
    assert any(value == '11.30 00:59 KST' for value in visible[0].values())
    assert 0.12345 in visible[0].values()


def test_session_and_legacy_helpers_use_the_same_minute_precision():
    from sessionquant.dashboard.app import timestamp as legacy_timestamp
    from sessionquant.dashboard.session_app import timestamp as session_timestamp
    at = '2026-11-29T15:59:59.999999Z'
    assert session_timestamp(at) == '11.30 00:59 KST'
    assert legacy_timestamp(at) == '2026.11.30 00:59 KST'
    assert legacy_timestamp(at, short=True) == '11.30 00:59'
