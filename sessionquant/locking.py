"""Windows·macOS·Linux용 비차단 프로세스 잠금.

Windows에서도 읽기를 계속할 수 있도록 데이터와 별도의 보조 파일을 잠근다.
협력하는 모든 프로세스는 같은 잠금 경로를 사용하며 잠금 파일을 삭제하지 않는다."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from filelock import FileLock, Timeout


@contextmanager
def exclusive_lock(path: str | Path, *, message: str,
                   error_type: type[Exception] = RuntimeError) -> Iterator[None]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(path), timeout=0, mode=0o600)
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise error_type(message) from exc
    try:
        yield
    finally:
        lock.release()
