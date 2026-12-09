#!/usr/bin/env python3
"""실계좌 관리 서비스만 needrestart의 자동 재시작 선택에서 제외한다."""
from pathlib import Path
import os
import stat
import subprocess
import tempfile


POLICY_NAME = '99-sessionquant-live-controller.conf'
POLICY = '''# SessionQuant: 실계좌 서비스 재시작은 계좌 확인을 거친 관리 절차에서 수행합니다.
# 보안 업데이트 설치와 다른 서비스의 재시작 정책은 변경하지 않습니다.
$nrconf{override_rc}{qr(^sessionquant-live-controller(?:\\.service)?$)} = 0;
1;
'''.encode('utf-8')


def require(condition, code):
    if not condition:
        raise ValueError(code)


def trusted(path, *, directory=False, owner_uid=0):
    metadata = path.lstat()
    require(path.resolve() == path and metadata.st_uid == owner_uid
            and not metadata.st_mode & 0o022
            and (stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)),
            'UNSAFE_NEEDRESTART_PATH')
    return metadata


def validate_policy(content=POLICY):
    # 자체 설정만 Perl로 검사한다. needrestart 실행이나 서비스 조작은 하지 않는다.
    code = b'our %nrconf;\n' + content
    result = subprocess.run(['/usr/bin/perl', '-c', '-'], input=code, capture_output=True, timeout=10)
    require(result.returncode == 0, 'INVALID_NEEDRESTART_POLICY')


def install(root=Path('/etc/needrestart'), *, owner_uid=0):
    root = Path(root)
    trusted(root, directory=True, owner_uid=owner_uid)
    config = root / 'needrestart.conf'
    metadata = trusted(config, owner_uid=owner_uid)
    require(metadata.st_size <= 1024 * 1024, 'NEEDRESTART_CONFIG_TOO_LARGE')
    # 표준 conf.d 포함 경로가 제거된 환경에는 효력이 없는 파일을 설치하지 않는다.
    expected_directory = root / 'conf.d'
    require(str(expected_directory) in config.read_text(), 'NEEDRESTART_SNIPPETS_NOT_CONFIGURED')
    validate_policy()
    directory_created = False
    try:
        expected_directory.mkdir(mode=0o755)
        directory_created = True
    except FileExistsError:
        pass
    trusted(expected_directory, directory=True, owner_uid=owner_uid)
    target = expected_directory / POLICY_NAME
    if target.exists() or target.is_symlink():
        metadata = trusted(target, owner_uid=owner_uid)
        require(metadata.st_size == len(POLICY) and target.read_bytes() == POLICY,
                'EXISTING_NEEDRESTART_POLICY_DIFFERS')
        return 'UNCHANGED'
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=expected_directory, prefix='.sessionquant-', delete=False) as output:
            temporary = Path(output.name)
            os.fchmod(output.fileno(), 0o644)
            output.write(POLICY)
            output.flush()
            os.fsync(output.fileno())
        # 이미 존재하는 다른 파일을 교체하지 않고 완성된 설정을 원자적으로 연결한다.
        os.link(temporary, target)
        descriptor = os.open(expected_directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        require(target.read_bytes() == POLICY, 'NEEDRESTART_POLICY_VERIFY_FAILED')
        return 'INSTALLED'
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        # 설치한 설정은 실패 시에도 임의 삭제하지 않는다.
        if directory_created and not target.exists():
            try:
                expected_directory.rmdir()
            except OSError:
                pass


def main():
    require(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper',
            'WRONG_HOST_OR_USER')
    trusted(Path('/usr/sbin/needrestart'))
    status = install()
    print('needrestart 실계좌 서비스 자동 재시작 제외: ' + status)
    print('실계좌 프로그램 재시작은 계좌·주문 상태를 확인한 관리 절차에서 수행합니다.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('needrestart 설정 중단: ' + (str(error) if type(error) is ValueError else type(error).__name__))
        raise SystemExit(1) from None
