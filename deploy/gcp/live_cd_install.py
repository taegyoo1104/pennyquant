#!/usr/bin/env python3
"""검사된 main의 호스트 코드를 고정해 실계좌 CD를 명시적으로 설치한다."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen

# 고정 번들 안에 인터프리터 캐시가 생성되어 재설치 무결성 검사와 충돌하지 않게 한다.
sys.dont_write_bytecode = True

REPO = 'taegyoo1104/pennyquant'
ETC = Path('/etc/sessionquant')
STATE = Path('/var/lib/sessionquant/live-cd')
UNITS = Path('/etc/systemd/system')
RUNTIME = 'sessionquant-live-controller.service'
SERVICE = 'sessionquant-live-cd.service'
TIMER = 'sessionquant-live-cd.timer'
REQUIRED = frozenset({'live_continuous_delivery.py', 'continuous_delivery.py', 'live_strategy.py',
    'live_update_guard.py', 'compose.yaml', 'compose.live.yaml', SERVICE, TIMER, 'live_cd_install.py'})


class InstallError(ValueError):
    """설치기 내부에서 정한 비밀값 없는 검증 안내만 화면에 전달한다."""


def failure_message(error):
    if isinstance(error, InstallError):
        return str(error)
    return '실계좌 CD 설정을 완료하지 못했습니다. 검사된 main·설정 파일 권한·관리 서비스 상태를 확인하세요.'


def run(args, *, cwd=None, binary=False):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True,
                          text=not binary, timeout=30).stdout


def host_check():
    if os.geteuid() != 0 or os.uname().nodename.split('.')[0] != 'sessionquant-paper':
        raise InstallError('sessionquant-paper 서버에서 sudo로 실행하세요.')


def api(path):
    request = Request('https://api.github.com/repos/'+REPO+'/'+path,
        headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'SessionQuant-Live-CD-Installer'})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def checked_source(root, revision=None):
    """작업 폴더의 수정 파일 대신 검사된 커밋의 일반 파일만 읽는다."""
    if revision is not None and not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise InstallError('설치할 버전은 40자리 Git 커밋으로 지정하세요.')
    resolved = run(['git', 'rev-parse', (revision or 'HEAD')+'^{commit}'], cwd=root).strip()
    if revision is not None and resolved != revision:
        raise InstallError('요청한 Git 커밋을 확인하지 못했습니다.')
    revision = resolved
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise InstallError('설치할 Git 커밋을 확인하지 못했습니다.')
    if api('commits/main').get('sha') != revision:
        raise InstallError('설치 파일이 현재 main과 다릅니다. 검사된 main 커밋에서 다시 실행하세요.')
    # 이미 사용 중인 정확한 CI 판정 계약을 설치기에서도 동일하게 적용한다.
    policy_source = run(['git', 'show', revision+':deploy/gcp/continuous_delivery.py'], cwd=root, binary=True)
    policy = {'__name__': 'live_cd_ci_policy'}
    exec(compile(policy_source, 'continuous_delivery.py', 'exec'), policy)
    runs = api('actions/workflows/ci.yml/runs?branch=main&event=push&head_sha='+revision+'&per_page=20')
    if not policy['ci_passed'](runs.get('workflow_runs', []), revision):
        raise InstallError('현재 main의 CI 통과를 확인하지 못했습니다. 검사 완료 후 다시 실행하세요.')
    entries = run(['git', 'ls-tree', '-r', '-z', revision, '--', 'deploy/gcp'], cwd=root, binary=True)
    files = {}
    total = 0
    for entry in entries.split(b'\0'):
        if not entry:
            continue
        metadata, raw_path = entry.split(b'\t', 1)
        mode, kind, _ = metadata.decode().split()
        path = raw_path.decode()
        if (mode not in {'100644', '100755'} or kind != 'blob' or not path.startswith('deploy/gcp/')
                or any(part in {'.', '..'} for part in Path(path).parts)):
            raise InstallError('배포 폴더에는 일반 파일만 설치할 수 있습니다.')
        content = run(['git', 'show', revision+':'+path], cwd=root, binary=True)
        total += len(content)
        if len(files) >= 256 or total > 8*1024*1024:
            raise InstallError('고정할 배포 파일의 수 또는 크기가 예상 범위를 넘었습니다.')
        files[path] = content
    if not {str(Path('deploy/gcp')/name) for name in REQUIRED}.issubset(files):
        raise InstallError('실계좌 CD에 필요한 배포 파일이 없습니다.')
    if Path(__file__).read_bytes() != files.get('deploy/gcp/live_cd_install.py'):
        raise InstallError('설치기가 Git 커밋과 다릅니다. 수정되지 않은 설치기를 사용하세요.')
    return revision, files


def secure_directory(path, *, owner_uid=0):
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise InstallError('CD 경로에 심볼릭 링크를 사용할 수 없습니다.')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner_uid:
        raise InstallError('CD 디렉터리 소유자를 확인하세요.')
    path.chmod(0o700)


def install_bundle(state, revision, files, *, owner_uid=0):
    """같은 커밋의 번들은 덮어쓰지 않고 내용·권한이 정확히 같은지 검사한다."""
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise InstallError('고정할 CD 커밋을 확인하세요.')
    if any(not name.startswith('deploy/gcp/') or '..' in Path(name).parts for name in files):
        raise InstallError('CD 파일 경로가 올바르지 않습니다.')
    secure_directory(state, owner_uid=owner_uid)
    controllers = state/'controller'
    secure_directory(controllers, owner_uid=owner_uid)
    destination = controllers/revision
    manifest = {'revision': revision, 'files': {name: sha256(content).hexdigest() for name, content in sorted(files.items())}}
    expected = {**files, 'manifest.json': (json.dumps(manifest, sort_keys=True)+'\n').encode()}
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_dir():
            raise InstallError('기존 CD 번들 경로를 확인하세요.')
        observed = {str(path.relative_to(destination)) for path in destination.rglob('*') if not path.is_dir()}
        if observed != set(expected):
            raise InstallError('기존 CD 번들의 파일 구성이 다릅니다. 덮어쓰지 않았습니다.')
        for name, content in expected.items():
            path = destination/name
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                    or stat.S_IMODE(info.st_mode) != 0o600 or path.read_bytes() != content):
                raise InstallError('기존 CD 번들의 내용 또는 권한이 다릅니다. 덮어쓰지 않았습니다.')
        for path in (destination, *[p for p in destination.rglob('*') if p.is_dir()]):
            info = path.lstat()
            if path.is_symlink() or info.st_uid != owner_uid or stat.S_IMODE(info.st_mode) != 0o700:
                raise InstallError('기존 CD 번들 디렉터리 권한을 확인하세요.')
        return destination
    temporary = Path(tempfile.mkdtemp(prefix='.install-', dir=controllers))
    try:
        for name, content in expected.items():
            target = temporary/name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            target.write_bytes(content)
            target.chmod(0o600)
        for path in (temporary, *[p for p in temporary.rglob('*') if p.is_dir()]):
            path.chmod(0o700)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return destination


def validate_runtime(bundle, etc=ETC, *, owner_uid=0):
    helper = runpy.run_path(str(bundle/'deploy/gcp/live_strategy.py'))
    helper['validate_environment'](etc, owner_uid=owner_uid)
    config = etc/'live/strategy.yaml'
    info = config.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
            or stat.S_IMODE(info.st_mode) not in {0o600, 0o640} or not 0 < info.st_size <= 65536):
        raise InstallError('실계좌 설정은 root 소유의 600 또는 640 권한인 일반 파일이어야 합니다.')
    if run(['systemctl', 'is-active', RUNTIME]).strip() != 'active':
        raise InstallError('관리 서비스로 실행 중인 실계좌 프로그램을 먼저 확인하세요.')
    if run(['systemctl', 'show', RUNTIME, '--property=User', '--value']).strip() not in {'', 'root'}:
        raise InstallError('실계좌 관리 서비스의 실행 사용자를 확인하세요.')
    if run(['systemctl', 'show', RUNTIME, '--property=Transient', '--value']).strip() != 'yes':
        raise InstallError('실계좌 CD는 현재 systemd-run 관리 서비스만 지원합니다. 기존 서비스를 중지하지 않았습니다.')
    if run(['systemctl', 'show', RUNTIME, '--property=Restart', '--value']).strip() != 'no':
        raise InstallError('실계좌 관리 서비스의 자동 재시작을 사용하지 않는 상태여야 합니다.')
    active = json.loads(run(['docker', '--host', 'unix:///var/run/docker.sock', 'inspect',
                            '--format', '{{json .State.Running}}', 'sessionquant-live-manual']))
    if active is not True:
        raise InstallError('실계좌 프로그램의 실행 상태를 확인하세요.')


def atomic_write(path, body, mode):
    if path.is_symlink():
        raise InstallError('설치 대상에 심볼릭 링크를 사용할 수 없습니다.')
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def enable(root, *, revision=None, etc=ETC, state=STATE, units=UNITS, owner_uid=0):
    # 설치 중 실행 중인 CD의 코드를 바꾸거나 작업을 중단하지 않는다.
    active = subprocess.run(['systemctl', 'is-active', '--quiet', SERVICE], timeout=15)
    if active.returncode == 0:
        raise InstallError('실계좌 CD가 진행 중입니다. 완료 후 설치하세요.')
    revision, files = checked_source(root, revision=revision)
    bundle = install_bundle(state, revision, files, owner_uid=owner_uid)
    validate_runtime(bundle, etc, owner_uid=owner_uid)
    for name in (SERVICE, TIMER):
        body = files['deploy/gcp/'+name].decode().replace('@CONTROLLER_ROOT@', str(bundle))
        if '@CONTROLLER_ROOT@' in body:
            raise InstallError('CD 서비스 경로를 확인하지 못했습니다.')
        atomic_write(units/name, body.encode(), 0o644)
    atomic_write(etc/'live-cd-enabled', (revision+'\n').encode(), 0o600)
    run(['systemctl', 'daemon-reload'])
    run(['systemctl', 'enable', '--now', TIMER])
    print('실계좌 CD 활성화: main 검사 통과 + 정규장 외 + 매매 중지·보유·미체결 없음 확인 후 배포합니다.')
    print('호스트 제어 버전: '+revision)
    print('실행 중인 프로그램·API 설정·Tailscale 주소를 바꾸지 않았습니다. 배포 후에도 매매 시작은 직접 요청합니다.')


def disable(*, etc=ETC):
    marker = etc/'live-cd-enabled'
    if marker.is_symlink():
        raise InstallError('실계좌 CD 활성화 파일 경로를 확인하세요.')
    marker.unlink(missing_ok=True)
    run(['systemctl', 'disable', '--now', TIMER])
    print('실계좌 CD의 다음 자동 확인을 해제했습니다. 진행 중인 배포와 실계좌 프로그램은 중단하지 않았습니다.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('enable', 'disable'), nargs='?', default='enable')
    parser.add_argument('--source-root', type=Path, help='Git 객체를 읽을 저장소 경로. 체크아웃은 변경하지 않습니다.')
    parser.add_argument('--revision', help='검사된 현재 main의 40자리 커밋. 생략하면 저장소 HEAD를 사용합니다.')
    args = parser.parse_args(argv)
    host_check()
    os.umask(0o077)
    if args.action == 'disable':
        if args.source_root is not None or args.revision is not None:
            raise InstallError('해제할 때는 소스·버전 옵션이 필요하지 않습니다.')
        disable()
    else:
        with installation_lock():
            root = args.source_root.resolve() if args.source_root is not None else Path(__file__).resolve().parents[2]
            enable(root, revision=args.revision)


@contextmanager
def installation_lock(path=Path('/run/sessionquant-live-cd.lock')):
    """타이머 확인과 설치의 경쟁을 막으며 실행 중인 작업을 기다리거나 종료하지 않는다."""
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError('실계좌 CD가 진행 중입니다. 완료 후 설치하세요.') from None
        yield


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError, KeyError) as error:
        # 명령의 출력·환경 파일·원문 인증 오류를 터미널에 전달하지 않는다.
        print(failure_message(error))
        raise SystemExit(1) from None
