"""원래 백업의 유효 시간이 부족하면 추가 삭제 처리를 연기한다."""
from datetime import datetime, timezone
from pathlib import Path
import re
import sys


def has_window(current, previous, now):
    match = re.fullmatch(r'UPLOADED (\S+) (sessionquant-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9-]+\.tar\.gz)', current)
    if match is None or current == previous:
        raise ValueError('이번 작업의 성공한 백업 기록을 확인할 수 없습니다.')
    stamp = datetime.fromisoformat(match[1].replace('Z', '+00:00'))
    if stamp.tzinfo is None or now < stamp:
        raise ValueError('백업 기록의 시각을 확인할 수 없습니다.')
    # 작업 프로세스 하나에 제한 시간 120초와 종료 유예 15초를 준다.
    # 1시간 시한 이후에 확인 기록 검사에 도달할 가능성이 있는 추가 처리는 시작하지 않는다.
    return (now - stamp).total_seconds() <= 3600 - 150


if __name__ == '__main__':
    try:
        current = Path('/etc/sessionquant/backup-status').read_text().strip()
        enough = has_window(current, sys.argv[1], datetime.now(timezone.utc))
        if not enough:
            print('백업 유효시간이 부족하여 추가 삭제를 보류합니다. 남은 자료는 다음 정리에서 확인합니다.')
        raise SystemExit(0 if enough else 3)
    except (ValueError, OSError, IndexError) as exc:
        raise SystemExit(str(exc)) from None
