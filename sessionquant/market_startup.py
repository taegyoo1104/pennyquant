"""외부 조회 없이 거래일의 운영 모드 자동 전환 시간을 계산한다."""
from datetime import datetime, timedelta, timezone
import json

from .market.bars import NY, calendar
from .models import utc


def operating_window(now):
    now = utc(now)
    day = now.astimezone(NY).date()
    cal = calendar(day.year)
    result = {'session_date': day.isoformat(), 'eligible': False,
              'opens_at': None, 'closes_at': None, 'reason': 'HOLIDAY'}
    # 달력 오류는 휴장으로 간주하지 않고 호출자에게 전달한다.
    if not cal.is_session(str(day)):
        return result
    opened = cal.session_open(str(day)).to_pydatetime()
    closed = cal.session_close(str(day)).to_pydatetime()
    eligible = opened - timedelta(hours=1) <= now < closed
    return {**result, 'opens_at': opened.isoformat(), 'closes_at': closed.isoformat(),
            'eligible': eligible, 'reason': 'READY' if eligible else 'OUTSIDE_WINDOW'}


def main():
    print(json.dumps(operating_window(datetime.now(timezone.utc))))


if __name__ == '__main__':
    main()
