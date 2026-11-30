"""압축된 SQL을 다시 압축하지 않고 기존 .tar.gz 구조를 유지한다."""

import gzip
from pathlib import Path
import sys
import tarfile


def package(database, app, destination):
    database, app, destination = map(Path, (database, app, destination))
    if not database.is_file() or not database.stat().st_size or not app.is_dir():
        raise ValueError("압축 DB와 앱 자료 디렉터리를 확인하세요.")
    # SQL은 backup.sh에서 이미 압축하고 검증했다. 압축 수준 0의
    # gzip 외피를 사용해 복원 및 검토 도구와의 호환성을 유지하면서
    # 큰 SQL 아카이브를 다시 압축하지 않는다.
    with destination.open("xb") as output:
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", compresslevel=0, mtime=0) as packed:
            with tarfile.open(fileobj=packed, mode="w|") as archive:
                archive.add(database, arcname="database.sql.gz")
                archive.add(app, arcname="app")


if __name__ == "__main__":
    package(*sys.argv[1:])
