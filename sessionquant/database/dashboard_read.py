"""화면 조회에만 짧은 시간 한도를 적용하고 거래 실행 연결은 변경하지 않는다."""
from contextlib import contextmanager
from time import monotonic


class DashboardReadTimeout(TimeoutError):
    """일부 자료가 늦어져 이번 화면의 추가 조회를 중단한다."""


@contextmanager
def read_budget(repo, *, seconds=6):
    """조회 전용 트랜잭션과 시간 한도. 연결은 호출자가 반드시 닫는다."""
    if not 0 < seconds <= 30:
        raise ValueError('화면 조회 한도는 0초 초과 30초 이하입니다.')
    if getattr(repo, '_dashboard_deadline', None) is not None:
        yield repo
        return
    deadline = monotonic() + seconds
    if getattr(repo, 'backend', None) == 'mysql':
        previous = (repo.db._read_timeout, repo.db._write_timeout)
        repo.db._read_timeout = min(previous[0] or 3, 3)
        repo.db._write_timeout = min(previous[1] or 3, 3)
        repo._dashboard_deadline = deadline
        try:
            with repo.transaction():
                yield repo
        finally:
            repo._dashboard_deadline = None
            repo.db._read_timeout, repo.db._write_timeout = previous
    elif getattr(repo, 'backend', None) == 'sqlite':
        # 화면을 읽으려고 쓰기 예약 잠금을 잡지 않는다. WAL에서 엔진 저장과 공존한다.
        previous = repo.db.execute('PRAGMA busy_timeout').fetchone()[0]
        repo.db.execute('PRAGMA busy_timeout=1000')
        repo.db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        repo._dashboard_deadline = deadline
        own_transaction = not repo._in_transaction
        try:
            if own_transaction:
                repo.db.execute('BEGIN')
                repo._in_transaction = True
            yield repo
            if own_transaction:
                repo.db.commit()
        except BaseException:
            repo.db.set_progress_handler(None, 0)
            if own_transaction:
                repo.db.rollback()
            raise
        finally:
            repo.db.set_progress_handler(None, 0)
            repo.db.execute(f'PRAGMA busy_timeout={int(previous)}')
            repo._dashboard_deadline = None
            if own_transaction:
                repo._in_transaction = False
    else:
        # 경량 저장소 대역도 조회 계획 테스트에서 사용할 수 있다.
        yield repo
