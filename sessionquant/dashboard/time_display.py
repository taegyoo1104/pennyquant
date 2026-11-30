"""저장 시각의 정밀도는 유지하고 화면에서만 한국시간 시·분으로 표시한다."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')
_ISO_CLOCK = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\Z')


def is_timestamp(value):
    """본문·식별자를 바꾸지 않도록 날짜와 시각이 모두 있는 값만 구분한다."""
    return isinstance(value, datetime) or isinstance(value, str) and bool(_ISO_CLOCK.fullmatch(value))


def timestamp(value, *, format='%m.%d %H:%M KST'):
    """초를 반올림하지 않고 감춘다. 시간대가 없으면 임의로 추정하지 않는다."""
    if value is None or value == '':
        return '—'
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return '시간대 확인 필요'
        return parsed.astimezone(KST).strftime(format)
    except (TypeError, ValueError, OverflowError):
        return '시각 확인 필요'
