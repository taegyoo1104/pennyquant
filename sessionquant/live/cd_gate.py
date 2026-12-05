"""배포 인계 표시는 실계좌 매매 시작과 신규 매수만 막는다."""
from pathlib import Path


MAINTENANCE_PATH = Path('/app/live-config/cd-maintenance.json')
MAINTENANCE_MESSAGE = '실계좌 배포 확인 중입니다. 완료 후 매매를 시작할 수 있습니다.'


def maintenance_blocked():
    """감독자가 지운 경우만 해제한다. 내용·소유자 오류를 해제 근거로 삼지 않는다."""
    try:
        # 끊어진 심볼릭 링크·디렉터리·빈 파일도 존재하는 인계 표시로 취급한다.
        # 파일을 열거나 JSON을 해석하지 않으므로 크기·형식과 무관하게 차단한다.
        MAINTENANCE_PATH.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True
