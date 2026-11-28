"""격리된 조회 전용 프로세스. 관리자 신원과 매매 API 인증정보를 갖지 않는다."""
import os
from pathlib import Path
import sys


def launch():
    # 전달 헤더·쿼리 매개변수·비밀번호·환경변수 덮어쓰기로 이 프로세스의 권한을 높이지 않는다.
    os.environ.update(SQ_DASHBOARD_ACCESS='viewer', SQ_DASHBOARD_READ_ONLY='1',
                      SQ_DB_BACKEND='mysql', SQ_ENVIRONMENT='PAPER_LOCAL')
    os.environ.pop('SQ_DASHBOARD_ADMIN_HASH', None)
    from .notifications import dashboard_environment
    app = Path(__file__).parent / 'dashboard' / 'session_app.py'
    return [sys.executable, '-m', 'streamlit', 'run', str(app), '--server.address', '127.0.0.1',
            '--server.port', '8502'], dashboard_environment(database=True)


if __name__ == '__main__':
    command, environment = launch()
    os.execve(sys.executable, command, environment)
