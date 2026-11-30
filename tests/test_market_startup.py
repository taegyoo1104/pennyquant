"""자동 운영 전환은 거래소 달력과 한국시간의 날짜 변경을 따른다."""
from datetime import datetime

import pytest

from sessionquant.market_startup import operating_window


@pytest.mark.parametrize('stamp,eligible,day,closing', [
    ('2026-11-30T22:29:59+09:00', False, '2026-11-30', '2026-11-30T21:00:00+00:00'),
    ('2026-11-30T22:30:00+09:00', True, '2026-11-30', '2026-11-30T21:00:00+00:00'),
    ('2026-12-01T01:00:00+09:00', True, '2026-11-30', '2026-11-30T21:00:00+00:00'),
    ('2026-12-01T06:00:00+09:00', False, '2026-11-30', '2026-11-30T21:00:00+00:00'),
    ('2026-07-08T21:30:00+09:00', True, '2026-07-08', '2026-07-08T20:00:00+00:00'),
    ('2026-11-28T02:59:59+09:00', True, '2026-11-27', '2026-11-27T18:00:00+00:00'),
    ('2026-11-28T03:00:00+09:00', False, '2026-11-27', '2026-11-27T18:00:00+00:00'),
])
def test_window_respects_dst_close_and_new_york_day(stamp, eligible, day, closing):
    result = operating_window(datetime.fromisoformat(stamp))
    assert result['eligible'] is eligible
    assert result['session_date'] == day
    assert result['closes_at'] == closing


@pytest.mark.parametrize('stamp', ['2026-11-26T23:30:00+09:00', '2026-11-29T23:30:00+09:00'])
def test_holidays_and_weekends_do_not_start(stamp):
    result = operating_window(datetime.fromisoformat(stamp))
    assert not result['eligible'] and result['reason'] == 'HOLIDAY'


def test_calendar_failure_does_not_allow_start(monkeypatch):
    def failed(year):
        raise RuntimeError('달력 확인 실패')
    monkeypatch.setattr('sessionquant.market_startup.calendar', failed)
    with pytest.raises(RuntimeError):
        operating_window(datetime.fromisoformat('2026-11-30T14:00:00+00:00'))


def test_runtime_still_requires_a_new_manual_trading_start(tmp_path):
    from sessionquant.database.repository import Repository
    from sessionquant.trading_controls import begin_session, KEY, pending
    repo = Repository(tmp_path/'paper.db', backend='sqlite')
    try:
        now = datetime.fromisoformat('2026-11-30T14:30:00+00:00')
        repo.set_control(KEY, {'run_id': 'yesterday', 'running': True, 'status': 'RUNNING'})
        repo.record('order_intents', {'id': 'old', 'kind': 'dashboard_command', 'action': 'start',
                    'run_id': 'yesterday', 'account_seq': None, 'requested_at': now.isoformat(), 'status': 'pending'})
        state = begin_session(repo, mode='paper', now=now)
        assert not state['running'] and state['status'] == 'WAITING'
        assert pending(repo, state, now) == []
    finally:
        repo.close()
