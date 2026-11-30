"""아직 실행 중인 업데이트 프로그램에서 systemd 시작 단계로 한 번만 인계한다.

보존 정책 처리 완료나 백업 재사용을 입증하지는 않는다. PARTIAL 결과를 포함해
동일한 업데이트 및 시작 작업에서 정리를 두 번 시도하지 않도록 할 뿐이다.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

ROOT = Path('/opt/sessionquant')
ETC = Path('/etc/sessionquant')
DATA = Path('/var/lib/sessionquant/health')
APP_DATA = Path('/var/lib/sessionquant/app')
MARKER = Path('/run/sessionquant-startup-prepared.json')
UPDATE_LOCK = Path('/run/sessionquant-update.lock')


def process_identity(pid):
    # 괄호로 묶인 comm 뒤는 3번째 필드부터 시작하며 starttime은 22번째 필드다.
    value = Path(f'/proc/{pid}/stat').read_text()
    return value[value.rindex(')') + 2:].split()[19]


def fingerprint():
    paths = [ETC / 'app.env', ETC / 'db.env', ETC / 'backup-status',
             DATA / 'startup-retention-last.json']
    # 쓰기 가능한 /app/data 마운트에서도 설정을 선택할 수 있다.
    # 검사 범위를 제한하고 심볼릭 링크는 거부해 다른 위치의 파일을 따라가지 않는다.
    paths += sorted(APP_DATA.rglob('*'))
    values = {}
    total = 0
    for path in paths:
        if path.is_symlink():
            raise ValueError('시작 확인 파일의 심볼릭 링크를 사용할 수 없습니다.')
        if path.is_dir():
            continue
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('일반 시작 확인 파일만 사용할 수 있습니다.')
        total += info.st_size
        if total > 256 * 1024 * 1024:
            raise ValueError('시작 확인 파일의 크기 한도를 넘었습니다.')
        values[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    values['revision'] = subprocess.check_output(
        ['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
    values['image'] = subprocess.check_output(
        ['docker', 'image', 'inspect', 'sessionquant:local', '--format', '{{.Id}}'],
        text=True, timeout=10).strip()
    return values


def updater_holds_lock(pid):
    fd = Path(f'/proc/{pid}/fd/9')
    if fd.resolve(strict=True) != UPDATE_LOCK:
        return False
    with UPDATE_LOCK.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def create():
    pid = os.getppid()
    if not updater_holds_lock(pid):
        raise ValueError('업데이트 잠금을 확인할 수 없습니다.')
    report = json.loads((DATA / 'startup-retention-last.json').read_text())
    if report.get('status') not in {'CLEAR', 'PENDING', 'UNKNOWN', 'DISABLED'}:
        raise ValueError('이번 시작 전 정리 확인이 완료되지 않았습니다.')
    payload = {'pid': pid, 'process': process_identity(pid),
               'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
               'at': time.monotonic(), 'fingerprint': fingerprint(), 'status': report['status']}
    MARKER.unlink(missing_ok=True)
    fd = os.open(MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(payload, stream)


def consume():
    try:
        info = MARKER.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            return False
        payload = json.loads(MARKER.read_text())
        # 만료되었거나 유효하지 않은 표시도 소비해 이후 시작을 허가하는 데 쓰이지 않게 한다.
        MARKER.unlink()
        if not (0 <= time.monotonic() - payload['at'] <= 120
                and payload['boot'] == Path('/proc/sys/kernel/random/boot_id').read_text().strip()
                and payload['process'] == process_identity(payload['pid'])
                and updater_holds_lock(payload['pid'])
                and payload['fingerprint'] == fingerprint()):
            return False
        print('이번 업데이트의 시작 전 정리 확인을 사용합니다: ' + payload['status'])
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def main():
    if os.geteuid() != 0 or len(sys.argv) != 2:
        raise SystemExit('관리자 시작 확인 명령이 필요합니다.')
    if sys.argv[1] == 'create':
        create()
    elif sys.argv[1] == 'consume':
        raise SystemExit(0 if consume() else 1)
    else:
        raise SystemExit('알 수 없는 시작 확인 명령')


if __name__ == '__main__':
    main()
