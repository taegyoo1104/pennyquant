#!/usr/bin/env python3
"""검사된 main을 실계좌의 빈 장부·장외 대기 상태에서만 교체한다."""
from __future__ import annotations

import argparse
import ast
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
from urllib.request import urlopen
from uuid import uuid4

HERE = Path(__file__).resolve().parent
STATE = Path('/var/lib/sessionquant/live-cd')
ETC = Path('/etc/sessionquant')
ENABLED = ETC / 'live-cd-enabled'
GATE = ETC / 'live/cd-maintenance.json'
REVIEW = ETC / 'live-recovery-required'
NAME = 'sessionquant-live-manual'
UNIT = 'sessionquant-live-controller.service'
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
REPOSITORY = 'https://github.com/taegyoo1104/pennyquant.git'
BUILD_INFO = 'import json; from sessionquant.build_info import read_build_info; print(json.dumps(read_build_info()))'
CONFIG_FILES = ('live.env', 'live-db.env', 'live/strategy.yaml')
OWNER_UID = 0
MAX_SOURCE_ARCHIVE = 200 * 1024 ** 2
MAX_RELEASES = 8
KEEP_SUCCESSFUL_RELEASES = 3


def module(name):
    spec = importlib.util.spec_from_file_location('sq_live_cd_' + name, HERE / (name + '.py'))
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


paper = module('continuous_delivery')
live = module('live_strategy')


def run(args, *, timeout=30, input=None, env=None, pass_fds=(), cwd=None):
    return subprocess.run([str(x) for x in args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL if input is None else None,
                          input=input, timeout=timeout, env=env, pass_fds=pass_fds,
                          cwd=cwd).stdout.strip()


class CheckFailure(ValueError):
    """운영 상태에 기록할 수 있는 고정된 검사 실패 코드다."""


def require(condition, reason):
    if not condition:
        raise CheckFailure(reason)


def atomic_json(path, value, *, exclusive=False, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if exclusive:
        with path.open('x') as handle:
            os.fchmod(handle.fileno(), mode)
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
    else:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                os.fchmod(handle.fileno(), mode)
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    live.sync_directory(path.parent)


def record(status, **extra):
    result = {'status': status, 'checked_at': datetime.now(timezone.utc).isoformat(), **extra}
    atomic_json(STATE / 'status.json', result)
    print(json.dumps(result), flush=True)


def progress(phase, revision):
    record('DEPLOYING', revision=revision, phase=phase)
    return phase


def safe_error(error):
    result = {'error_type': type(error).__name__}
    if isinstance(error, CheckFailure):
        result['check'] = str(error)
    elif isinstance(error, subprocess.CalledProcessError):
        result['exit_code'] = error.returncode
        known = {'ACCOUNT_MATCH', 'ARGUMENT', 'AUTO_CAPITAL_ACCOUNT', 'AUTO_CAPITAL_REVISION',
                 'AUTO_CAPITAL_SCHEMA', 'AUTO_CAPITAL_READER_UNSUPPORTED',
                 'CALENDAR_UNCONFIRMED', 'CHECK_ERROR', 'EXIT_INTENTS',
                 'FRESHNESS', 'MARKET_OPEN_NEAR', 'MARKET_WINDOW', 'MISSING_STATE', 'NEW_SESSION',
                 'NEW_SESSION_STATE', 'ORDERS', 'PENDING_SELL', 'POSITIONS', 'PREFLIGHT_BLOCKERS',
                 'RECONCILIATION', 'TRADE_STATE'}
        raw = error.stderr or ''
        if isinstance(raw, bytes):
            raw = raw.decode('utf-8', errors='replace')
        matches = re.findall(r'^SQ_CHECK_FAILED=([A-Z_]+)$', raw, re.M)
        if matches and matches[-1] in known:
            result['check'] = matches[-1]
    return result


def service():
    value = run(['systemctl', 'show', UNIT,
                 '--property=LoadState,ActiveState,MainPID,ExecMainStatus,InvocationID,Transient,Restart,RemainAfterExit'])
    return dict(line.split('=', 1) for line in value.splitlines() if '=' in line)


def inspect():
    return json.loads(run(DOCKER + ['inspect', NAME]))[0]


def runtime_account(container):
    command = container['Config']['Cmd']
    require(isinstance(command, list) and len(command) == 12
            and command[:9] == ['python', '-m', 'sessionquant', 'live-strategy', '--config',
                               '/app/live-config/strategy.yaml', '--execute',
                               '--acknowledge-live-orders', '--confirm-account-seq']
            and command[10:] == ['--port', '8503'], 'UNKNOWN_RUNTIME_COMMAND')
    require(isinstance(command[9], str) and re.fullmatch(r'[1-9][0-9]{0,9}', command[9]),
            'UNKNOWN_ACCOUNT_CONFIRMATION')
    return int(command[9])


def owned_runtime():
    container, unit = inspect(), service()
    require(container['State']['Running'] is True and unit.get('ActiveState') == 'active'
            and int(unit.get('MainPID', '0')) > 0 and bool(unit.get('InvocationID'))
            and unit.get('Transient') == 'yes' and unit.get('Restart') == 'no'
            and unit.get('RemainAfterExit') == 'no',
            'MANAGED_RUNTIME_REQUIRED')
    marker = json.loads(REVIEW.read_text())
    owner = (container['Config'].get('Labels') or {}).get('sessionquant.manual_run')
    require(isinstance(owner, str) and re.fullmatch(r'[0-9a-f]{32}', owner)
            and marker.get('run_id') == owner and marker.get('image_id') == container['Image'],
            'RECOVERY_OWNER_MISMATCH')
    runtime_account(container)
    return container, unit


def build_info(image=None, container=None):
    command = (DOCKER + ['exec', container] if container else
               DOCKER + ['run', '--rm', '--network', 'none', '--entrypoint', 'python', image])
    command += (['python', '-c', BUILD_INFO] if container else ['-c', BUILD_INFO])
    value = json.loads(run(command, timeout=60))
    require(isinstance(value.get('revision'), str)
            and re.fullmatch(r'[0-9a-f]{40}', value['revision'])
            and value.get('source') == 'reviewed_archive', 'UNREVIEWED_RUNTIME_BUILD')
    return value


def snapshot_configuration():
    live.validate_environment()
    result = {}
    for relative in CONFIG_FILES:
        path = ETC / relative
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER_UID and not info.st_mode & 0o022
                and info.st_size <= 65536, 'UNSAFE_CONFIGURATION')
        result[relative] = path.read_bytes()
    return result


def configuration_unchanged(snapshot):
    current = snapshot_configuration()
    require(current.keys() == snapshot.keys() and all(
        hmac.compare_digest(current[key], value) for key, value in snapshot.items()), 'CONFIGURATION_CHANGED')


def verify_applied_environment(container):
    saved = live.environment_file(ETC / 'live.env')
    applied = dict(item.split('=', 1) for item in container['Config']['Env'] if '=' in item)
    require(all(hmac.compare_digest(value.encode(), applied.get(key, '').encode())
                for key, value in saved.items()), 'ENVIRONMENT_NOT_APPLIED')


def guard(container, account, mode='running', value=None, *, compose=None, env=None):
    arguments = ['python', '-', mode, str(account)] + ([] if value is None else [value])
    command = (DOCKER + ['exec', '-i', container] if container else
               compose + ['run', '--rm', '--no-deps', '-T', 'live-app'])
    result = run(command + arguments, input=(HERE / 'live_update_guard.py').read_text(),
                 env=env, timeout=45)
    result = json.loads(result)
    require(result.get('account_seq') == account, 'GUARD_ACCOUNT_MISMATCH')
    return result


def create_gate(owner, revision):
    atomic_json(GATE, {'version': 1, 'owner': owner, 'revision': revision,
                       'created_at': datetime.now(timezone.utc).isoformat()}, exclusive=True, mode=0o640)
    os.chown(GATE, 0, 1000)


def clear_gate(owner):
    require(json.loads(GATE.read_text()).get('owner') == owner, 'MAINTENANCE_OWNER_MISMATCH')
    GATE.unlink()
    live.sync_directory(GATE.parent)


def protocol_compatible(release):
    helper = release / 'deploy/gcp/live_strategy.py'
    tree = ast.parse(helper.read_text())
    compatible = any(isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                     and node.value.value == 1 and any(isinstance(t, ast.Name) and t.id == 'LIVE_CD_PROTOCOL'
                                                     for t in node.targets) for node in tree.body)
    require(compatible and (release / 'deploy/gcp/live_update_guard.py').is_file(), 'TARGET_CD_PROTOCOL_MISSING')


def safe_archive_members(archive):
    members = archive.getmembers()
    require(len(members) <= 20000 and sum(item.size for item in members) <= MAX_SOURCE_ARCHIVE,
            'SOURCE_ARCHIVE_TOO_LARGE')
    for item in members:
        path = Path(item.name)
        require(not path.is_absolute() and '..' not in path.parts and (item.isdir() or item.isfile()),
                'UNSAFE_SOURCE_ARCHIVE')
    return members


@contextmanager
def source_archive(mirror, revision):
    """Git 출력을 파일로 제한 수집한다. 큰 원본을 전부 메모리에 올리지 않는다."""
    with tempfile.TemporaryFile(dir=STATE) as output:
        command = ['timeout', '--kill-after=10', '120', 'git', '--git-dir', str(mirror), 'archive', revision]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            total = 0
            while chunk := process.stdout.read(1024 * 1024):
                total += len(chunk)
                require(total <= MAX_SOURCE_ARCHIVE, 'SOURCE_ARCHIVE_TOO_LARGE')
                output.write(chunk)
            require(process.wait(timeout=15) == 0, 'SOURCE_ARCHIVE_FAILED')
            output.seek(0)
            yield output
        finally:
            process.stdout.close()
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)


def source_release(revision):
    """기존 운영 checkout과 분리된 원격 저장소에서 정확한 커밋만 꺼낸다."""
    require(shutil.disk_usage(STATE).free >= 4 * 1024 ** 3, 'BUILD_STORAGE_RESERVE')
    mirror = STATE / 'source.git'
    if not mirror.exists():
        run(['git', 'init', '--bare', mirror])
    run(['git', '--git-dir', mirror, 'fetch', '--depth=1', REPOSITORY, revision], timeout=180)
    require(run(['git', '--git-dir', mirror, 'rev-parse', 'FETCH_HEAD']) == revision, 'FETCH_REVISION_MISMATCH')
    releases = STATE / 'releases'
    releases.mkdir(mode=0o700, exist_ok=True)
    release = releases / revision
    require(shutil.disk_usage(STATE).free >= 4 * 1024 ** 3, 'BUILD_STORAGE_RESERVE')
    require(release.exists() or sum(1 for p in releases.iterdir() if re.fullmatch(r'[0-9a-f]{40}', p.name)) < MAX_RELEASES,
            'RELEASE_REVIEW_REQUIRED')
    with source_archive(mirror, revision) as archive, tarfile.open(fileobj=archive, mode='r:') as packed:
        members = safe_archive_members(packed)
        if release.exists():
            for path in (release, *release.rglob('*')):
                info = path.lstat()
                require(not stat.S_ISLNK(info.st_mode) and info.st_uid == OWNER_UID
                        and not info.st_mode & 0o022, 'RELEASE_CHANGED')
            expected = {item.name: item for item in members if item.isfile()}
            existing = {str(path.relative_to(release)): path for path in release.rglob('*') if not path.is_dir()}
            require(existing.keys() == expected.keys(), 'RELEASE_CHANGED')
            for name, item in expected.items():
                path = existing[name]
                require(not path.is_symlink() and path.is_file() and path.stat().st_uid == OWNER_UID
                        and not path.stat().st_mode & 0o022 and path.read_bytes() == packed.extractfile(item).read(),
                        'RELEASE_CHANGED')
        else:
            with tempfile.TemporaryDirectory(dir=releases, prefix='.prepare-') as temporary:
                packed.extractall(temporary, members=members, filter='data')
                for path in Path(temporary).rglob('*'):
                    os.chmod(path, 0o700 if path.is_dir() else 0o600)
                Path(temporary).rename(release)
    protocol_compatible(release)
    return release


def build_image(release, revision, output):
    tag = 'sessionquant:live-' + revision
    subprocess.run(DOCKER + ['build', '--build-arg', 'SQ_BUILD_SOURCE=reviewed_archive',
                            '--build-arg', 'SQ_BUILD_REVISION=' + revision, '-t', tag, str(release)],
                   check=True, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                   timeout=1800)
    image = run(DOCKER + ['image', 'inspect', tag, '--format', '{{.Id}}'])
    require(re.fullmatch(r'sha256:[0-9a-f]{64}', image), 'INVALID_IMAGE_ID')
    require(build_info(image=image)['revision'] == revision, 'BUILD_REVISION_MISMATCH')
    return image


def wait_normal_stop(old):
    run(DOCKER + ['stop', '-t', '180', old['Id']], timeout=210)
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        unit = service()
        remaining = run(DOCKER + ['ps', '-a', '--filter', 'name=^/' + NAME + '$', '--format', '{{.ID}}'])
        require(unit.get('ActiveState') != 'failed', 'RUNTIME_ABNORMAL_STOP')
        completed = unit.get('LoadState') == 'not-found'
        if not remaining and not REVIEW.exists() and completed:
            return
        time.sleep(1)
    raise ValueError('RUNTIME_STOP_NOT_CONFIRMED')


def read_preflight(output, account):
    prefix = re.escape(str(live.DATA / 'reports'))
    matches = re.findall(r'^실행 기록: (' + prefix + r'/preflight-[^/\s]+\.log)$', output, re.M)
    require(len(matches) == 1, 'PREFLIGHT_REPORT_MISSING')
    path = Path(matches[0])
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER_UID and info.st_size <= 1024 ** 2,
            'UNSAFE_PREFLIGHT_REPORT')
    text = path.read_text()
    match = re.search(r'\{\s*"mode"\s*:\s*"live_strategy_preflight"', text)
    require(match is not None, 'PREFLIGHT_RESULT_MISSING')
    report, _ = json.JSONDecoder().raw_decode(text[match.start():])
    require(report.get('account_seq') == account and all(report.get(k) is True for k in
            ('account_verified', 'reconciled', 'commission_verified', 'storage_ready'))
            and report.get('managed_positions') == {} and report.get('live_orders_enabled') is False
            and isinstance(report.get('buy_blockers'), list), 'PREFLIGHT_NOT_READY')
    return report


def start_runtime(release, image, account):
    started = datetime.now(timezone.utc).isoformat()
    run(['systemd-run', '--quiet', '--collect', '--unit=' + UNIT, '--property=Type=exec',
         '--property=Restart=no', '--property=KillMode=mixed', '--property=TimeoutStopSec=240',
         '/usr/bin/python3', '-B', release / 'deploy/gcp/live_strategy.py', 'run',
         '--deployment-root', release, '--image', image, '--execute', '--acknowledge-live-orders',
         '--confirm-account-seq', str(account)])
    return started


def verify_started(old, image, revision, account, started, snapshot):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        try:
            container, _ = owned_runtime()
            require(container['Id'] != old['Id'] and container['Image'] == image
                    and runtime_account(container) == account, 'NEW_RUNTIME_MISMATCH')
            configuration_unchanged(snapshot)
            verify_applied_environment(container)
            require(build_info(container=container['Id'])['revision'] == revision, 'RUNTIME_REVISION_MISMATCH')
            with urlopen('http://127.0.0.1:8503/_stcore/health', timeout=3) as response:
                require(response.status == 200 and response.read(16).strip() == b'ok', 'DASHBOARD_NOT_READY')
            guard(container['Id'], account, 'started', started)
            return
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            time.sleep(3)
    raise ValueError('NEW_RUNTIME_VERIFICATION_FAILED')


def verified_backup(path):
    """CD가 만든 특정 백업의 압축 파일과 매니페스트를 함께 확인한다."""
    require(path.parent == live.DATA / 'backups'
            and re.fullmatch(r'live-[0-9]{8}T[0-9]{6}Z-[A-Za-z0-9_-]+\.sql\.gz', path.name),
            'INVALID_BACKUP_PATH')
    manifest_path = path.with_suffix(path.suffix + '.json')
    for candidate in (path, manifest_path):
        info = candidate.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid == OWNER_UID and not info.st_mode & 0o077,
                'UNSAFE_BACKUP_FILE')
    manifest = json.loads(manifest_path.read_text())
    require(manifest.get('status') == 'LOCAL_ONLY' and manifest.get('database') == 'sessionquant_live'
            and manifest.get('archive') == path.name and manifest.get('bytes') == path.stat().st_size,
            'BACKUP_MANIFEST_MISMATCH')
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    require(hmac.compare_digest(digest.hexdigest(), manifest.get('sha256', '')), 'BACKUP_DIGEST_MISMATCH')
    return manifest


def retain_success(revision, image, backup_path, previous_revision, previous_image):
    """성공 영수증에 기록한 CD 자료만 제한한다. 수동 백업과 실패 증거는 보존한다."""
    receipt_path = STATE / 'successful.json'
    history = json.loads(receipt_path.read_text()) if receipt_path.exists() else []
    require(isinstance(history, list) and len(history) <= MAX_RELEASES * 4, 'INVALID_SUCCESS_HISTORY')
    current = {'revision': revision, 'image': image, 'backup': backup_path.name,
               'previous_revision': previous_revision, 'previous_image': previous_image}
    history = [current] + [item for item in history if item != current]
    # 먼저 현재의 복구 자료를 검증하고 영수증을 남긴다. 임의의 오래된 백업은 탐색하지 않는다.
    require(verified_backup(backup_path).get('image_id') == previous_image, 'BACKUP_IMAGE_MISMATCH')
    atomic_json(receipt_path, history)
    keep, older = history[:KEEP_SUCCESSFUL_RELEASES], history[KEEP_SUCCESSFUL_RELEASES:]
    protected_images = {row[key] for row in keep for key in ('image', 'previous_image')}
    protected_revisions = {row[key] for row in keep for key in ('revision', 'previous_revision')}
    preserved = []
    for item in older:
        try:
            old_revision, old_image, archive = item['revision'], item['image'], item['backup']
            require(re.fullmatch(r'[0-9a-f]{40}', old_revision)
                    and re.fullmatch(r'sha256:[0-9a-f]{64}', old_image), 'INVALID_SUCCESS_RECEIPT')
            path = live.DATA / 'backups' / archive
            require(path.name == archive and not any(row['backup'] == archive for row in keep),
                    'SHARED_BACKUP_RECEIPT')
            # 진행 중인 컨테이너뿐 아니라 종료된 컨테이너가 참조하는 이미지도 보존한다.
            if run(DOCKER + ['ps', '-a', '--filter', 'ancestor=' + old_image, '--format', '{{.ID}}']):
                preserved.append(item)
                continue
            if path.exists():
                verified_backup(path)
                path.unlink()
                path.with_suffix(path.suffix + '.json').unlink()
            if old_image in protected_images or old_revision in protected_revisions:
                # 남긴 백업을 복원할 때 필요한 이전 이미지·코드는 다음 성공까지 보존한다.
                preserved.append(item)
                continue
            if old_image not in protected_images:
                # force를 쓰지 않는다. 다른 태그나 컨테이너가 참조하면 Docker가 삭제를 거부한다.
                result = subprocess.run(DOCKER + ['image', 'rm', old_image], capture_output=True, timeout=30)
                if result.returncode:
                    preserved.append(item)
                    continue
            directory = STATE / 'releases' / old_revision
            if directory.exists() and old_revision not in protected_revisions:
                require(not directory.is_symlink() and directory.stat().st_uid == OWNER_UID, 'UNSAFE_OLD_RELEASE')
                shutil.rmtree(directory)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            preserved.append(item)
    atomic_json(receipt_path, keep + preserved)


def deliver():
    if not ENABLED.is_file():
        record('DISABLED')
        return
    if (STATE / 'attempt.json').exists() or GATE.exists():
        record('BLOCKED', reason='PREVIOUS_ATTEMPT_REQUIRES_REVIEW')
        return
    revision = paper.api('commits/main')['sha']
    require(isinstance(revision, str) and re.fullmatch(r'[0-9a-f]{40}', revision), 'INVALID_MAIN_REVISION')
    try:
        old, old_unit = owned_runtime()
        account = runtime_account(old)
        current = build_info(container=old['Id'])['revision']
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        record('DEFERRED', revision=revision, reason='MANAGED_RUNTIME_REVIEW_REQUIRED', **safe_error(error))
        return
    if current == revision:
        record('CURRENT', revision=revision)
        return
    runs = paper.api('actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=' + revision
                     + '&per_page=20')['workflow_runs']
    if not paper.ci_passed(runs, revision):
        record('DEFERRED', revision=revision, reason='WAITING_FOR_MAIN_CI')
        return
    try:
        snapshot = snapshot_configuration()
        verify_applied_environment(old)
        guard(old['Id'], account)
        require(not any((ETC / name).exists() for name in
                        ('maintenance', 'storage-blocked', 'projection-preparation-blocked')), 'HOST_MAINTENANCE')
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        record('DEFERRED', revision=revision, reason='WINDOW_OR_LEDGER_NOT_READY', **safe_error(error))
        return
    owner = uuid4().hex
    atomic_json(STATE / 'attempt.json', {'revision': revision, 'owner': owner,
                'previous_revision': current, 'previous_image': old['Image'], 'started_at': datetime.now(timezone.utc).isoformat()}, exclusive=True)
    phase = 'SOURCE'
    stopped = False
    gate_created = False
    backup_path = None
    try:
        record('DEPLOYING', revision=revision, phase=phase)
        release = source_release(revision)
        phase = progress('BUILD', revision)
        with (STATE / 'deploy.log').open('w') as output:
            image = build_image(release, revision, output)
            # 빌드가 끝난 후 다시 읽는다. 빌드 중 main·운영자 설정·실행 세션이 바뀌면 중지하지 않는다.
            phase = progress('PRESTOP', revision)
            require(paper.api('commits/main')['sha'] == revision, 'MAIN_MOVED')
            latest_runs = paper.api('actions/workflows/ci.yml/runs?branch=main&event=push&head_sha=' + revision
                                   + '&per_page=20')['workflow_runs']
            require(paper.ci_passed(latest_runs, revision), 'MAIN_CI_CHANGED')
            configuration_unchanged(snapshot)
            active, active_unit = owned_runtime()
            require(active['Id'] == old['Id'] and active_unit['InvocationID'] == old_unit['InvocationID'],
                    'RUNTIME_CHANGED')
            create_gate(owner, revision)
            gate_created = True
            phase = progress('PRESTOP', revision)
            # 후보 이미지의 판독기로 같은 장부를 조회한다. 형식이 호환되지 않으면
            # 기존 앱을 끄기 전에 보류하며 DB 초기화·사전 검사·주문은 실행하지 않는다.
            candidate_compose = live.compose_command(root=release)
            candidate_env, candidate_image = live.image_environment(image)
            require(candidate_image == image, 'IMAGE_CHANGED')
            guard(None, account, 'running', compose=candidate_compose, env=candidate_env)
            guard(old['Id'], account)
            configuration_unchanged(snapshot)
            phase = progress('STOP', revision)
            stopped = True  # 중지 호출의 결과가 불명확하면 자동 재시도하지 않는다.
            wait_normal_stop(old)
            with live.lifecycle_locks() as descriptors:
                configuration_unchanged(snapshot)
                live.verify_idle(root=release)
                compose = live.compose_command(root=release)
                env, pinned_image = live.image_environment(image)
                require(pinned_image == image, 'IMAGE_CHANGED')
                phase = progress('BACKUP', revision)
                existing_backups = set((live.DATA / 'backups').glob('live-*.sql.gz'))
                with redirect_stdout(output):
                    live.backup(compose, env, old['Image'])
                created_backups = set((live.DATA / 'backups').glob('live-*.sql.gz')) - existing_backups
                require(len(created_backups) == 1, 'BACKUP_RECEIPT_MISSING')
                backup_path = created_backups.pop()
                verified_backup(backup_path)
                phase = progress('PREFLIGHT', revision)
                preflight = run(['/usr/bin/python3', '-B', release / 'deploy/gcp/live_strategy.py', 'preflight',
                                 '--deployment-root', release, '--image', image, '--lock-fds',
                                 ','.join(map(str, descriptors))], timeout=600, pass_fds=tuple(descriptors))
                report = read_preflight(preflight, account)
                guard(None, account, 'preflight', json.dumps(report['buy_blockers']), compose=compose, env=env)
                configuration_unchanged(snapshot)
                require(not REVIEW.exists(), 'RECOVERY_REVIEW_REQUIRED')
            # 새 프로세스가 자체 잠금을 얻는다. 다른 작업이 먼저 얻으면 시작에 실패하며 재시도하지 않는다.
            phase = progress('START', revision)
            started = start_runtime(release, image, account)
            phase = progress('VERIFY', revision)
            verify_started(old, image, revision, account, started, snapshot)
            phase = progress('RETAIN', revision)
            retain_success(revision, image, backup_path, current, old['Image'])
            clear_gate(owner)
            gate_created = False
            record('COMPLETE', revision=revision, trading='MANUAL_START_REQUIRED')
            (STATE / 'attempt.json').unlink()
            live.sync_directory(STATE)
    except BaseException as error:
        if not stopped and gate_created:
            clear_gate(owner)
        if not stopped and phase == 'PRESTOP' and isinstance(error, (OSError, ValueError, KeyError, subprocess.SubprocessError)):
            (STATE / 'attempt.json').unlink()
            live.sync_directory(STATE)
            record('DEFERRED', revision=revision, reason='PRESTOP_CONDITIONS_CHANGED', **safe_error(error))
            return
        record('FAILED', revision=revision, phase=phase, reason='REVIEW_REQUIRED', **safe_error(error))
        raise


def retry(revision):
    """실행 중인 기존 프로그램이 안전한 경우에만 빌드 전 실패 재시도를 허용한다."""
    require(re.fullmatch(r'[0-9a-f]{40}', revision or ''), 'INVALID_RETRY_REVISION')
    attempt = json.loads((STATE / 'attempt.json').read_text())
    require(attempt.get('revision') == revision and not GATE.exists(), 'ATTEMPT_REVIEW_MISMATCH')
    container, _ = owned_runtime()
    require(build_info(container=container['Id'])['revision'] == attempt.get('previous_revision'),
            'PREVIOUS_RUNTIME_REQUIRED')
    guard(container['Id'], runtime_account(container))
    archive = STATE / ('reviewed-' + str(attempt['owner']) + '.json')
    require(not archive.exists(), 'ATTEMPT_ALREADY_REVIEWED')
    (STATE / 'attempt.json').replace(archive)
    live.sync_directory(STATE)
    record('RETRY_READY', revision=revision)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('tick', 'status', 'retry'), nargs='?', default='tick')
    parser.add_argument('--revision')
    args = parser.parse_args(argv)
    require(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER')
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.action == 'status':
        print((STATE / 'status.json').read_text() if (STATE / 'status.json').is_file() else '{"status":"NOT_CHECKED"}')
        return
    with ExitStack() as stack:
        for name in ('live-cd', 'cd'):
            handle = stack.enter_context(open('/run/sessionquant-' + name + '.lock', 'a'))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        try:
            if args.action == 'retry':
                retry(args.revision)
            else:
                deliver()
        except Exception as error:
            if not (STATE / 'attempt.json').exists():
                record('DEFERRED', reason='CHECK_FAILED', error_type=type(error).__name__)
            raise SystemExit(1) from None


if __name__ == '__main__':
    main()
