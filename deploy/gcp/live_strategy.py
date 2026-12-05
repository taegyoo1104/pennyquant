#!/usr/bin/env python3
"""공개 Paper 환경을 바꾸지 않는 수동 실계좌 사전 검사·실행·백업 진입점."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import fcntl
import getpass
import gzip
import hashlib
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
from uuid import uuid4


ROOT = Path('/opt/sessionquant')
ETC = Path('/etc/sessionquant')
DATA = Path('/var/lib/sessionquant/live')
CONTAINER = 'sessionquant-live-manual'
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
LOCKS = tuple(Path('/run') / f'sessionquant-{name}.lock'
              for name in ('lifecycle', 'update', 'stop', 'backup', 'live-manual'))
STORAGE_RESERVE = 2 * 1024 ** 3
STORAGE_POLL_SECONDS = 5
LIVE_CD_PROTOCOL = 1


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=30, **kwargs).stdout.strip()


def environment_file(path: Path, *, owner_uid=0):
    """Compose raw 형식의 값을 읽되 비밀값을 진단 메시지에 포함하지 않는다."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError(f'{path.name}: 소유자 root, 권한 600인 일반 파일이 필요합니다.')
    if info.st_size > 65536:
        raise ValueError(f'{path.name}: 설정 파일이 너무 큽니다.')
    result = {}
    for raw in path.read_text().splitlines():
        if not raw.strip() or raw.lstrip().startswith('#'):
            continue
        key, separator, value = raw.partition('=')
        if not separator or not re.fullmatch(r'[A-Z][A-Z0-9_]*', key) or key in result:
            raise ValueError(f'{path.name}: 중복 없는 KEY=value 형식을 사용하세요.')
        result[key] = value
    return result


def validate_environment(etc=ETC, *, owner_uid=0):
    app = environment_file(etc / 'live.env', owner_uid=owner_uid)
    db = environment_file(etc / 'live-db.env', owner_uid=owner_uid)
    for key in ('TOSS_CLIENT_ID', 'TOSS_CLIENT_SECRET', 'SQ_MYSQL_DATABASE', 'SQ_MYSQL_USER', 'SQ_MYSQL_PASSWORD'):
        if not app.get(key, '').strip():
            raise ValueError(f'live.env: {key} 설정이 필요합니다.')
    for key in ('MYSQL_DATABASE', 'MYSQL_USER', 'MYSQL_PASSWORD', 'MYSQL_ROOT_PASSWORD'):
        if not db.get(key, '').strip():
            raise ValueError(f'live-db.env: {key} 설정이 필요합니다.')
    if app.get('SQ_DB_NAMESPACE') or app.get('PQ_DB_NAMESPACE'):
        raise ValueError('실계좌 DB 이름은 별도 경로로 결정합니다. namespace 덮어쓰기를 제거하세요.')
    if not re.fullmatch(r'scrypt\$[0-9a-f]{32}\$[0-9a-f]{128}', app.get('SQ_DASHBOARD_ADMIN_HASH', '')):
        raise ValueError('live.env: 실계좌 전용 관리자 비밀번호 해시를 설정하세요.')
    if app['SQ_MYSQL_DATABASE'] != 'sessionquant_live' or db['MYSQL_DATABASE'] != 'sessionquant_live':
        raise ValueError('독립 실계좌 DB 이름은 sessionquant_live를 사용하세요.')
    if (app['SQ_MYSQL_USER'] != db['MYSQL_USER'] or app['SQ_MYSQL_PASSWORD'] != db['MYSQL_PASSWORD']
            or app['SQ_MYSQL_USER'].lower() == 'root' or db['MYSQL_PASSWORD'] == db['MYSQL_ROOT_PASSWORD']):
        raise ValueError('실계좌 앱 전용 DB 계정과 root 계정을 구분하고 두 파일의 앱 접속 정보를 맞추세요.')
    # 호스트 Docker 소켓, Paper 계정 환경 파일이나 임의 실행 명령은 전달하지 않는다.
    return app, db


def setup(etc=ETC):
    """비밀값을 터미널에 출력하지 않고 별도 설정 파일만 처음 만든다."""
    targets = (etc / 'live.env', etc / 'live-db.env', etc / 'live/strategy.yaml')
    if any(path.exists() or path.is_symlink() for path in targets):
        raise ValueError('실계좌 설정이 이미 있습니다. 자동으로 덮어쓰거나 비밀번호를 바꾸지 않습니다.')
    client_id = getpass.getpass('토스 Client ID (화면에 표시하지 않음): ')
    client_secret = getpass.getpass('토스 Client Secret (화면에 표시하지 않음): ')
    password = getpass.getpass('실계좌 대시보드 관리자 비밀번호 (16~256자): ')
    confirm = getpass.getpass('관리자 비밀번호 다시 입력: ')
    if not 16 <= len(password) <= 256 or not secrets.compare_digest(password.encode(), confirm.encode()):
        raise ValueError('관리자 비밀번호 길이 또는 재입력을 확인하세요.')
    if any(not value.strip() or '\n' in value or '\r' in value for value in (client_id, client_secret)):
        raise ValueError('API 인증값을 확인하세요.')
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1).hex()
    admin_hash = f'scrypt${salt.hex()}${digest}'
    app_password, root_password = secrets.token_hex(32), secrets.token_hex(32)
    app = {'TOSS_CLIENT_ID': client_id, 'TOSS_CLIENT_SECRET': client_secret,
           'SQ_MYSQL_DATABASE': 'sessionquant_live', 'SQ_MYSQL_USER': 'sessionquant_live',
           'SQ_MYSQL_PASSWORD': app_password, 'SQ_DASHBOARD_ADMIN_HASH': admin_hash}
    db = {'MYSQL_DATABASE': 'sessionquant_live', 'MYSQL_USER': 'sessionquant_live',
          'MYSQL_PASSWORD': app_password, 'MYSQL_ROOT_PASSWORD': root_password}
    config = ('base_config: /app/config/sessionquant.strategy-lab-websocket.example.yaml\n'
              'db_path: /app/data/sessionquant-live-pullback-v1.db\n'
              'allowed_symbols: []\nminimum_amount: null\neligibility_checked_at: null\n'
              'eligibility_evidence: ""\npoll_seconds: 2.0\n')
    directory = etc / 'live'
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chown(directory, 0, 1000)
    os.chmod(directory, 0o750)
    created = []
    try:
        for path, body, mode in (
                (targets[0], ''.join(f'{key}={value}\n' for key, value in app.items()), 0o600),
                (targets[1], ''.join(f'{key}={value}\n' for key, value in db.items()), 0o600),
                (targets[2], config, 0o640)):
            with path.open('x') as handle:
                created.append(path)
                handle.write(body)
            os.chmod(path, mode)
        os.chown(targets[2], 0, 1000)
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    print('실계좌 전용 설정을 만들었습니다. 계좌 조회·DB 시작·실주문은 실행하지 않았습니다.')
    print('감시 종목 중 실제 계좌에서 확인한 소수점 주문 가능 종목을 최대 50개까지 함께 등록하세요.')
    print('빈 목록은 미설정 상태입니다. 최소 금액·확인 시각·근거를 작성하기 전에는 신규 매수를 막습니다.')


@contextmanager
def lifecycle_locks(paths=LOCKS):
    """실행이 끝날 때까지 CD·모의 기동·마감·백업과 동일한 호스트 잠금을 유지한다."""
    with ExitStack() as stack:
        descriptors = []
        for path in paths:
            handle = stack.enter_context(path.open('a'))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError('다른 시작·배포·마감·백업·실계좌 작업이 진행 중입니다.') from None
            descriptors.append(handle.fileno())
        yield tuple(descriptors)


@contextmanager
def inherited_lifecycle_locks(value, paths=LOCKS, *, owner_uid=0):
    """부모 CD의 잠금을 주문 없는 사전 검사에만 전달한다. 경로와 inode를 다시 확인한다."""
    try:
        descriptors = tuple(int(part) for part in value.split(','))
        if (len(descriptors) != len(paths) or len(set(descriptors)) != len(paths)
                or any(fd < 3 for fd in descriptors)):
            raise ValueError
        for descriptor, path in zip(descriptors, paths):
            info, expected = os.fstat(descriptor), path.lstat()
            if (not stat.S_ISREG(info.st_mode) or not stat.S_ISREG(expected.st_mode)
                    or info.st_uid != owner_uid
                    or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino)
                    or Path(os.readlink(f'/proc/self/fd/{descriptor}')) != path):
                raise ValueError
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (ValueError, OSError):
        raise ValueError('CD가 전달한 수명주기 잠금을 확인하지 못했습니다.') from None
    # LOCK_UN을 호출하면 부모의 같은 open-file-description 잠금도 풀리므로 해제하지 않는다.
    yield descriptors


def deployment_root(value, *, releases=Path('/var/lib/sessionquant/live-cd/releases'), owner_uid=0):
    """실계좌 CD의 검토한 고정 소스만 허용한다. 모의매매 checkout을 바꾸지 않는다."""
    path = Path(value)
    if path.parent != releases or not re.fullmatch(r'[0-9a-f]{40}', path.name) or path.resolve() != path:
        raise ValueError('검토한 실계좌 CD 소스 경로가 아닙니다.')
    directories = (releases, path, path / 'deploy', path / 'deploy/gcp')
    files = (path / 'deploy/gcp/live_strategy.py', path / 'deploy/gcp/compose.live.yaml',
             path / 'deploy/gcp/compose.yaml')
    for target in (*directories, *files):
        info = target.lstat()
        if (target.is_symlink() or info.st_uid != owner_uid or info.st_mode & 0o022
                or not (stat.S_ISDIR(info.st_mode) if target in directories else stat.S_ISREG(info.st_mode))):
            raise ValueError('실계좌 CD 소스 소유자·권한을 확인하지 못했습니다.')
    return path


def verify_idle(root=ROOT, etc=ETC):
    if any((etc / name).exists() for name in
           ('maintenance', 'storage-blocked', 'projection-preparation-blocked')):
        raise ValueError('기존 저장 공간·복구 점검 표시를 먼저 확인하세요.')
    paper = DOCKER + ['compose', '--project-name', 'sessionquant', '-f', str(root / 'deploy/gcp/compose.yaml')]
    active = run(paper + ['ps', '--status', 'running', '--services', 'app'])
    if active:
        command = run(DOCKER + ['inspect', 'sessionquant-app-1', '--format', '{{json .Config.Cmd}}'])
        if active != 'app' or command != '["python","-m","sessionquant.inspection_dashboard"]':
            raise ValueError('Paper 수집·매매 프로그램이 실행 중입니다. 먼저 정상 종료를 확인하세요.')
    # 종료된 컨테이너도 자동 삭제하지 않는다. 이전 작업의 종료 상태를 먼저 검토한다.
    if run(DOCKER + ['ps', '-a', '--filter', f'name=^/{CONTAINER}$', '--format', '{{.ID}}']):
        raise ValueError('이전 수동 실계좌 컨테이너가 남아 있습니다. 종료·주문·잔고를 먼저 확인하세요.')
    others = run(DOCKER + ['ps', '--filter', 'label=com.docker.compose.project=sessionquant-live',
                  '--filter', 'label=com.docker.compose.service=live-app', '--format', '{{.ID}}'])
    if others:
        raise ValueError('다른 실계좌 프로그램이 실행 중입니다.')


def image_environment(reference):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}', reference):
        raise ValueError('로컬 이미지 태그 또는 sha256 ID를 지정하세요.')
    image = run(DOCKER + ['image', 'inspect', reference, '--format', '{{.Id}}'])
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
        raise ValueError('검토한 로컬 이미지 ID를 확인할 수 없습니다.')
    return {**os.environ, 'SQ_LIVE_IMAGE': image}, image


def compose_command(root=ROOT):
    return DOCKER + ['compose', '--project-name', 'sessionquant-live', '-f', str(root / 'deploy/gcp/compose.live.yaml')]


def runtime_command(args, compose, *, run_id):
    command = compose + ['run', '--rm', '--no-deps', '-T', '--name', CONTAINER,
                         '--label', 'sessionquant.manual_run=' + run_id,
                         '--env', 'SQ_LIVE_HEALTH_RUN_ID=' + run_id,
                         'live-app', 'python', '-m', 'sessionquant', 'live-strategy',
                         '--config', '/app/live-config/strategy.yaml']
    if args.action == 'preflight':
        if args.execute or args.acknowledge_live_orders or args.confirm_account_seq is not None:
            raise ValueError('preflight에는 실주문 활성화 옵션을 사용할 수 없습니다.')
        return command + ['--no-dashboard']
    if args.action != 'run' or not args.execute or not args.acknowledge_live_orders or not args.confirm_account_seq:
        raise ValueError('수동 실주문 실행에는 --execute, --acknowledge-live-orders, --confirm-account-seq가 모두 필요합니다.')
    if args.confirm_account_seq < 1:
        raise ValueError('확인한 계좌 순번을 지정하세요.')
    return command + ['--execute', '--acknowledge-live-orders', '--confirm-account-seq',
                      str(args.confirm_account_seq), '--port', '8503']


def stop_owned_container(run_id):
    """CLI 연결이 끊겨도 실제 컨테이너 종료를 확인하기 전에는 호스트 잠금을 놓지 않는다."""
    command = DOCKER + ['ps', '-a', '--filter', f'name=^/{CONTAINER}$', '--format', '{{.ID}}']
    if not run(command):
        return
    owner = run(DOCKER + ['inspect', CONTAINER, '--format', '{{index .Config.Labels "sessionquant.manual_run"}}'])
    if owner != run_id:
        raise ValueError('컨테이너 실행 식별자가 다릅니다. 자동으로 종료하지 않습니다.')
    subprocess.run(DOCKER + ['stop', '-t', '180', CONTAINER], check=True, capture_output=True, timeout=210)
    if run(DOCKER + ['ps', '--filter', f'name=^/{CONTAINER}$', '--format', '{{.ID}}']):
        raise ValueError('실계좌 컨테이너 종료를 확인하지 못했습니다.')


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def mark_review(path, run_id, log_path, image):
    # 새 프로세스·호스트 재시작에도 유지한다. 검증된 정상 종료만 이 실행의 표시를 제거한다.
    with path.open('x') as handle:
        json.dump({'status': 'REVIEW_REQUIRED', 'run_id': run_id,
                   'started_at': datetime.now(timezone.utc).isoformat(),
                   'image_id': image, 'log': str(log_path)}, handle)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    sync_directory(path.parent)


def clear_own_review(path, run_id):
    value = json.loads(path.read_text())
    if value.get('run_id') != run_id:
        raise ValueError('다른 실행의 실계좌 점검 표시를 제거하지 않습니다.')
    path.unlink()
    sync_directory(path.parent)


def storage_problem(paths):
    """실제 자료 경로가 놓인 파일시스템의 여유 공간과 inode를 함께 확인한다."""
    try:
        for path in paths:
            existing = path
            while not existing.exists():
                existing = existing.parent
            if shutil.disk_usage(existing).free < STORAGE_RESERVE:
                return 'LOW_DISK_SPACE'
            info = os.statvfs(existing)
            if info.f_files and info.f_favail / info.f_files < 0.05:
                return 'LOW_INODES'
    except OSError:
        return 'STORAGE_CHECK_FAILED'
    return None


def storage_health(path, run_id, reason=None):
    """비밀이 없는 운영 상태만 root 소유 파일로 기록하고 앱에는 읽기 권한만 준다."""
    value = {'version': 1, 'run_id': run_id, 'status': 'BLOCKED' if reason else 'OK',
             'checked_at': datetime.now(timezone.utc).isoformat(), 'reason': reason or 'READY'}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, prefix='.storage-', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle)
            handle.write('\n')
            handle.flush()
            os.fchown(handle.fileno(), 0, 1000)
            os.fchmod(handle.fileno(), 0o640)
            os.fsync(handle.fileno())
        temporary.replace(path)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def supervise_runtime(command, env, log, health, run_id, paths):
    """저용량 때 새 매수만 차단하며 취소·매도·대사를 수행하는 프로그램은 유지한다."""
    process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT)
    blocked = None
    announced = False
    try:
        while True:
            blocked = blocked or storage_problem(paths)
            try:
                storage_health(health, run_id, blocked)
            except OSError:
                # 상태 쓰기 실패도 정상으로 갱신하지 않는다. 앱은 마지막 상태가
                # 만료되면 새 매수를 차단하며 기존 주문의 대사는 계속한다.
                blocked = blocked or 'HEALTH_WRITE_FAILED'
            if blocked and not announced:
                print('저장 공간 보호: 신규 매수를 차단했습니다. 기존 주문·보유 대사는 계속하며 복구 확인이 필요합니다.',
                      flush=True)
                announced = True
            try:
                returncode = process.wait(timeout=STORAGE_POLL_SECONDS)
                return returncode, blocked
            except subprocess.TimeoutExpired:
                pass
    finally:
        # 운영자의 중단이나 예외 때만 Docker 클라이언트를 회수한다. 실제 컨테이너
        # 종료는 호출자의 stop_owned_container가 소유권을 확인한 뒤 수행한다.
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)


BACKUP_RESERVE = 2 * 1024 ** 3
BACKUP_CHUNK = 1024 ** 2


def backup_space(path, pending_bytes=0):
    """백업을 실제로 쓰는 파일시스템의 예비 공간과 inode를 보전한다."""
    info = os.statvfs(path)
    available = info.f_bavail * info.f_frsize
    inode_ok = not info.f_files or (info.f_favail >= 8 and info.f_favail / info.f_files >= 0.05)
    if available < BACKUP_RESERVE + pending_bytes or not inode_ok:
        raise ValueError('실계좌 백업 공간이 부족합니다. 여유 2GiB와 inode를 보전하고 이전 백업을 유지합니다.')


def stop_backup_process(process):
    """덤프 연결이 실패해도 호스트의 timeout·Docker 클라이언트를 함께 정리한다."""
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # 부모가 먼저 종료돼도 TERM을 무시한 같은 그룹의 자식은 남기지 않는다.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.wait(timeout=5)


def backup(compose, env, image, data=DATA):
    """실계좌 앱이 멈춘 동안 전용 DB를 논리 백업한다. 증권사 상태나 코드를 변경하지 않는다."""
    active = run(compose + ['ps', '--status', 'running', '--services', 'live-db'], env=env)
    if active != 'live-db':
        raise ValueError('실행 중인 실계좌 DB가 없습니다. 빈 DB를 새로 만들어 백업하지 않습니다.')
    destination = data / 'backups'
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    backup_space(destination)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    with tempfile.NamedTemporaryFile(dir=destination, prefix=f'live-{stamp}-', suffix='.sql.gz.part', delete=False) as output:
        temporary = Path(output.name)
    target = temporary.with_suffix('')
    # mysql:8.4 이미지의 coreutils timeout을 사용한다. 명령이 없으면 실패하며,
    # 호스트 클라이언트 연결이 끊겨도 컨테이너 안의 덤프를 무제한 실행하지 않는다.
    command = compose + ['exec', '-T', 'live-db', 'sh', '-c',
        'MYSQL_PWD="$MYSQL_PASSWORD" exec timeout --kill-after=15 1800 mysqldump '
        '-u "$MYSQL_USER" --single-transaction --quick '
        '--no-tablespaces --set-gtid-purged=OFF "$MYSQL_DATABASE"']
    try:
        process = subprocess.Popen(['timeout', '--kill-after=15', '1800', *command], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            with gzip.open(temporary, 'wb', compresslevel=1) as packed:
                while chunk := process.stdout.read(BACKUP_CHUNK):
                    # 압축이 안 되는 데이터와 gzip 버퍼·꼬리 부분의 여유도 남긴다.
                    backup_space(destination, len(chunk) + 64 * 1024)
                    packed.write(chunk)
            backup_space(destination)
            result = process.poll()
            if result is None:
                result = process.wait(timeout=30)
            if result != 0:
                raise ValueError('실계좌 DB 백업에 실패했습니다. 이전 백업을 보존했습니다.')
        finally:
            try:
                process.stdout.close()
            finally:
                stop_backup_process(process)
        size = 0
        with gzip.open(temporary, 'rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                size += len(chunk)
        if not size:
            raise ValueError('빈 SQL 백업은 완료로 기록하지 않습니다.')
        backup_space(destination, 64 * 1024)
        with temporary.open('rb') as source:
            os.fsync(source.fileno())
        temporary.replace(target)
        digest = sha256()
        with target.open('rb') as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(chunk)
        manifest = {'status': 'LOCAL_ONLY', 'created_at': datetime.now(timezone.utc).isoformat(),
                    'image_id': image, 'database': 'sessionquant_live', 'archive': target.name,
                    'bytes': target.stat().st_size, 'sha256': digest.hexdigest()}
        with target.with_suffix(target.suffix + '.json').open('x') as handle:
            handle.write(json.dumps(manifest, ensure_ascii=False) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        sync_directory(destination)
        print('실계좌 로컬 백업 완료: ' + str(target))
        print('외부 업로드·복원 검증은 별도입니다. 이 백업으로 실제 매매가 취소되지는 않습니다.')
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('setup', 'preflight', 'run', 'backup'))
    parser.add_argument('--image', help='검토한 커밋으로 빌드한 로컬 이미지 태그 또는 ID')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--acknowledge-live-orders', action='store_true')
    parser.add_argument('--confirm-account-seq', type=int)
    parser.add_argument('--deployment-root', help='실계좌 CD가 검증한 고정 소스 경로')
    parser.add_argument('--lock-fds', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if os.geteuid() != 0 or os.uname().nodename.split('.')[0] != 'sessionquant-paper':
        raise ValueError('sessionquant-paper VM에서 sudo로 수동 실행하세요.')
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    os.umask(0o077)
    if args.lock_fds and args.action != 'preflight':
        raise ValueError('CD 잠금 전달은 주문 없는 preflight에만 허용합니다.')
    if args.deployment_root and args.action == 'setup':
        raise ValueError('setup에는 CD 소스 경로를 사용할 수 없습니다.')
    root = deployment_root(args.deployment_root) if args.deployment_root else ROOT
    if args.action == 'setup':
        if args.image or args.execute or args.acknowledge_live_orders or args.confirm_account_seq is not None:
            raise ValueError('setup에는 이미지·실주문 활성화 옵션을 사용할 수 없습니다.')
        with lifecycle_locks():
            setup()
        return
    if not args.image:
        raise ValueError('검토한 이미지 --image를 명시하세요.')
    compose = compose_command(root)
    # 실제 컨테이너를 띄우기 전에 옵션을 검사한다.
    run_id = uuid4().hex
    command = runtime_command(args, compose, run_id=run_id) if args.action != 'backup' else None
    if args.action == 'backup' and (args.execute or args.acknowledge_live_orders or args.confirm_account_seq is not None):
        raise ValueError('backup에는 실주문 활성화 옵션을 사용할 수 없습니다.')
    with (inherited_lifecycle_locks(args.lock_fds) if args.lock_fds else lifecycle_locks()):
        validate_environment()
        verify_idle(root=root)
        review = ETC / 'live-recovery-required'
        if args.action == 'run' and review.exists():
            raise ValueError('이전 실계좌 실행의 주문·잔고 확인이 필요합니다. 사전 검사와 복구 절차를 먼저 수행하세요.')
        env, image = image_environment(args.image)
        if args.action == 'backup':
            backup(compose, env, image)
            return
        config = ETC / 'live/strategy.yaml'
        if not config.is_file() or config.is_symlink():
            raise ValueError('전용 실계좌 설정 /etc/sessionquant/live/strategy.yaml을 준비하세요.')
        storage_paths = (DATA / 'state', DATA / 'mysql', DATA / 'reports', DATA / 'health')
        if storage_problem(storage_paths):
            raise ValueError('실계좌 준비에 필요한 디스크 여유 2GiB·inode를 확인하지 못했습니다.')
        state = DATA / 'state'
        state.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chown(state, 1000, 1000)
        reports = DATA / 'reports'
        reports.mkdir(mode=0o700, exist_ok=True)
        health_directory = DATA / 'health'
        health_directory.mkdir(mode=0o750, exist_ok=True)
        os.chown(health_directory, 0, 1000)
        os.chmod(health_directory, 0o750)
        health = health_directory / 'storage.json'
        subprocess.run(compose + ['up', '-d', '--wait', '--wait-timeout', '240', 'live-db'],
                       env=env, check=True, timeout=270, stdin=subprocess.DEVNULL)
        problem = storage_problem(storage_paths)
        storage_health(health, run_id, problem)
        if problem:
            raise ValueError('DB 준비 후 디스크 여유를 확인하지 못했습니다. 실계좌 프로그램을 시작하지 않습니다.')
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        with tempfile.NamedTemporaryFile(mode='w', prefix=f'{args.action}-{stamp}-', suffix='.log',
                                         dir=reports, delete=False) as log:
            print('실행 기록: ' + log.name, flush=True)
            print('대시보드: http://127.0.0.1:8503 · SSH 전달 또는 비공개 접속만 사용합니다.'
                  if args.action == 'run' else '계좌 사전 검사: 주문·청산·AI 생성 요청을 보내지 않습니다.', flush=True)
            if args.action == 'run':
                mark_review(review, run_id, log.name, image)
            try:
                returncode, blocked = supervise_runtime(command, env, log, health, run_id, storage_paths)
            except BaseException:
                # 클라이언트 종료만으로 컨테이너·체결 종료를 단정하지 않는다.
                print('실행이 중단됐습니다. 남은 컨테이너와 토스 주문·잔고를 확인하세요.', flush=True)
                raise
            finally:
                stop_owned_container(run_id)
            if returncode:
                raise ValueError('실계좌 작업이 완료되지 않았습니다. 위 실행 기록과 실제 주문·잔고를 확인하세요.')
            if blocked:
                raise ValueError('저장 공간 보호가 실행되었습니다. 신규 매수를 재개하기 전에 공간·주문·잔고를 확인하세요.')
            if args.action == 'run':
                clear_own_review(review, run_id)
            print('작업 종료. 실행 기록과 토스 계좌의 실제 주문·잔고를 확인하세요.', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        # 외부 명령의 원문·환경 변수·접속 문자열을 출력하지 않는다.
        print(str(exc) if isinstance(exc, ValueError) else '실계좌 준비 작업 실패: 파일·컨테이너 상태를 확인하세요.')
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print('수동 실행을 중단했습니다. 주문 취소·청산 완료를 의미하지 않습니다. 토스 주문·잔고를 확인하세요.')
        raise SystemExit(130) from None
