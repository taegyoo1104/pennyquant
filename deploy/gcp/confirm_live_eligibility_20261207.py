#!/usr/bin/env python3
"""2026-12-07 사용자의 명시적 자격 재확인만 기록한다. 앱·API·DB에 접속하지 않는다."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo

REVISION = '5e974a793e31f24ac5f78f42c178b99038579abc'
CONFIRMED_AT = '2026-12-07T13:38:13+00:00'
EVIDENCE = ('2026-12-07 사용자 응답으로 등록된 허용 종목 전부 최소 1.00 USD·센트 단위 '
            '소수점 매수 가능 재확인; 응답 반영시각 ' + CONFIRMED_AT + '; API 자동 검증 아님.')
CONFIG = Path('/etc/sessionquant/live/strategy.yaml')
MARKERS = (Path('/etc/sessionquant/live-recovery-required'), Path('/etc/sessionquant/storage-blocked'))
OWNER, GROUP = 0, 1000
DBS = {'sessionquant-db-1', 'sessionquant-live-live-db-1'}
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
LOCK_NAMES = ('live-cd', 'cd', 'lifecycle', 'update', 'stop', 'backup', 'live-manual')
FIELDS = {'base_config', 'db_path', 'allowed_symbols', 'minimum_amount',
          'eligibility_checked_at', 'eligibility_evidence', 'poll_seconds'}
PARSER = '''import json, pathlib, sys, yaml
raw = sys.stdin.read(65537)
assert len(raw.encode()) <= 65536
build = json.loads(pathlib.Path('/app/sessionquant/_build_info.json').read_text())
assert build['source'] == 'reviewed_archive' and build['revision'] == %r
node = yaml.compose(raw, Loader=yaml.SafeLoader)
assert isinstance(node, yaml.MappingNode)
keys = [key.value for key, value in node.value]
assert len(keys) == len(set(keys))
print(json.dumps({'build': build, 'config': yaml.safe_load(raw)}, allow_nan=False))
''' % REVISION


class UpdateError(ValueError):
    """Only fixed local guard codes may be printed to the operator."""


def require(condition, reason):
    if not condition:
        raise UpdateError(reason)


def command(args, *, input=None):
    result = subprocess.run(args, input=input, text=True, capture_output=True, timeout=60,
                            stdin=subprocess.DEVNULL if input is None else None)
    require(result.returncode == 0, 'COMMAND_FAILED')
    return result.stdout.strip()


def guard():
    require(os.geteuid() == OWNER and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER')
    for path in MARKERS:
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and not info.st_mode & 0o022,
                'RECOVERY_MARKER_REQUIRED')
    require(set(command(DOCKER + ['ps', '--format', '{{.Names}}']).splitlines()) == DBS, 'APPS_MUST_BE_ABSENT')
    for name in sorted(DBS):
        require(command(DOCKER + ['inspect', name, '--format',
            '{{.Config.Image}} {{.State.Running}} {{.State.Health.Status}}']) == 'mysql:8.4 true healthy', 'DATABASE_NOT_READY')


def read_config():
    require(CONFIG.resolve() == CONFIG, 'SYMLINK_CONFIGURATION')
    parent = CONFIG.parent.stat()
    require(parent.st_uid == OWNER and not parent.st_mode & 0o022, 'UNSAFE_CONFIGURATION_DIRECTORY')
    with os.fdopen(os.open(CONFIG, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and info.st_gid == GROUP
                and stat.S_IMODE(info.st_mode) == 0o640 and info.st_size <= 65536, 'UNSAFE_CONFIGURATION')
        return handle.read(65537)


def parse_config(image, raw):
    require(re.fullmatch(r'sha256:[0-9a-f]{64}', image), 'IMMUTABLE_IMAGE_ID_REQUIRED')
    value = json.loads(command(DOCKER + ['run', '--rm', '-i', '--pull', 'never', '--network', 'none',
        '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--user', '1000:1000',
        '--pids-limit', '64', '--memory', '128m', '--cpus', '1', '--log-driver', 'none',
        '--entrypoint', 'python', image, '-I', '-c', PARSER], input=raw.decode('utf-8')))
    require(value['build'].get('source') == 'reviewed_archive' and value['build'].get('revision') == REVISION,
            'UNREVIEWED_IMAGE')
    return value['config']


def updated_config(raw, parsed, now):
    confirmed = datetime.fromisoformat(CONFIRMED_AT)
    require(now.tzinfo is not None and 0 <= (now - confirmed).total_seconds() <= 86400
            and now.astimezone(ZoneInfo('America/New_York')).date()
            == confirmed.astimezone(ZoneInfo('America/New_York')).date(), 'CONFIRMATION_EXPIRED_OR_FUTURE')
    require(isinstance(parsed, dict) and set(parsed) == FIELDS, 'UNEXPECTED_CONFIGURATION_FIELDS')
    symbols = parsed['allowed_symbols']
    require(isinstance(symbols, list) and 1 <= len(symbols) <= 50
            and all(isinstance(item, str) and re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', item) for item in symbols)
            and len(set(symbols)) == len(symbols), 'CONFIRMED_SYMBOL_SCOPE_REQUIRED')
    try:
        require(type(parsed['minimum_amount']) is not bool and Decimal(str(parsed['minimum_amount'])) == Decimal('1.00'),
                'ACCOUNT_MINIMUM_MISMATCH')
    except InvalidOperation:
        raise UpdateError('ACCOUNT_MINIMUM_MISMATCH') from None
    previous = datetime.fromisoformat(parsed['eligibility_checked_at'])
    if parsed['eligibility_checked_at'] == CONFIRMED_AT and parsed['eligibility_evidence'] == EVIDENCE:
        return raw
    require(previous.tzinfo is not None and previous < confirmed, 'CONFIRMATION_ALREADY_CURRENT_OR_INVALID')
    lines = raw.decode('utf-8').splitlines(keepends=True)
    updates = {'eligibility_checked_at': CONFIRMED_AT, 'eligibility_evidence': EVIDENCE}
    locations = {}
    for key in updates:
        indices = [i for i, line in enumerate(lines) if re.match(r'^' + key + r'\s*:', line)]
        require(len(indices) == 1, 'AMBIGUOUS_CONFIRMATION_FIELD')
        locations[key] = indices[0]
    for index in locations.values():
        following = next((line for line in lines[index + 1:] if line.strip() and not line.lstrip().startswith('#')), '')
        if re.match(r'^[^:]+:\s*[>|]', lines[index]) or (following and following[0].isspace()):
            # safe_dump가 줄바꿈한 기존 근거는 부분 줄 교체하지 않는다. JSON은
            # 유효한 YAML이며 원본에서 읽은 다른 모든 설정 값을 그대로 보존한다.
            return (json.dumps({**parsed, **updates}, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')
    for key, value in updates.items():
        index = locations[key]
        ending = '\r\n' if lines[index].endswith('\r\n') else '\n' if lines[index].endswith('\n') else ''
        lines[index] = key + ': ' + json.dumps(value, ensure_ascii=False) + ending
    return ''.join(lines).encode('utf-8')


def sync_directory():
    fd = os.open(CONFIG.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_update(raw, new):
    require(read_config() == raw, 'CONFIGURATION_CHANGED')
    before, after = hashlib.sha256(raw).hexdigest(), hashlib.sha256(new).hexdigest()
    backup = CONFIG.with_name(CONFIG.name + '.before-eligibility-20261207.' + uuid4().hex)
    for path, body in ((backup, raw), (Path(str(backup) + '.sha256'), (before + '\n').encode())):
        with path.open('xb') as handle:
            os.fchmod(handle.fileno(), 0o600)
            os.fchown(handle.fileno(), OWNER, -1)
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
    sync_directory()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=CONFIG.parent, delete=False) as handle:
            temporary = Path(handle.name)
            os.fchown(handle.fileno(), OWNER, GROUP)
            os.fchmod(handle.fileno(), 0o640)
            handle.write(new)
            handle.flush()
            os.fsync(handle.fileno())
        require(read_config() == raw, 'CONFIGURATION_CHANGED')
        temporary.replace(CONFIG)
        sync_directory()
        require(read_config() == new, 'POST_WRITE_VERIFICATION_FAILED')
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'backup': str(backup), 'before_sha256': before, 'after_sha256': after, 'confirmed_at': CONFIRMED_AT}


def apply(image, *, now=None):
    with ExitStack() as stack:
        for name in LOCK_NAMES:
            fd = os.open('/run/sessionquant-' + name + '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER and not info.st_mode & 0o022, 'UNSAFE_LOCK')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print('[호스트·설정확인]', flush=True)
        guard()
        raw = read_config()
        print('[기존이미지검증·확인근거갱신]', flush=True)
        parsed = parse_config(image, raw)
        new = updated_config(raw, parsed, now or datetime.now(timezone.utc))
        expected = {**parsed, 'eligibility_checked_at': CONFIRMED_AT, 'eligibility_evidence': EVIDENCE}
        require(parse_config(image, new) == expected, 'UNEXPECTED_CONFIGURATION_CHANGE')
        guard()
        if new == raw:
            return {'status': 'ALREADY_RECORDED', 'confirmed_at': CONFIRMED_AT,
                    'configuration_sha256': hashlib.sha256(raw).hexdigest()}
        print('[기존설정보관·적용]', flush=True)
        return write_update(raw, new)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--confirm-eligibility', action='store_true', required=True)
    parser.add_argument('--image', required=True, help='기존 검토한 5e974 이미지의 sha256 ID')
    args = parser.parse_args()
    try:
        os.umask(0o077)
        print(json.dumps(apply(args.image), ensure_ascii=False))
    except Exception as error:
        code = str(error) if isinstance(error, UpdateError) else type(error).__name__
        raise SystemExit('자격 기록 갱신 중단: ' + code + '; 기존 백업·복구 표시는 유지합니다.') from None
