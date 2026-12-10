#!/usr/bin/env python3
"""2026-12-10: 빈 실계좌 1의 정상 종료 후 기존 모의 운영 서비스로 전환합니다."""
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

REVISION = '0b9a1499edc16d91f63630d5e678ef83f9c7fcf9'
RELEASE = Path('/var/lib/sessionquant/live-cd/releases') / REVISION
ETC = Path('/etc/sessionquant')
STATE = Path('/var/lib/sessionquant/live-cd')
PAPER_ROOT = Path('/opt/sessionquant')
HASHES = {
    'live_continuous_delivery.py': 'f0390c8834f8cce797cd655a8b5d03cd4e5b0d093a94d25c71bdf74c8530db32',
    'continuous_delivery.py': '09ef9742cc7fd34849cba23bd57f97a33efab7581c19f572575d513d9088483f',
    'live_strategy.py': '960717989ca6bf7769e8ca7d66c143760f8218a9d7cfbdc6fda95f35fc70dfbb',
    'live_update_guard.py': '3bc2fb14b5057fd1d4e2d20c11656eb15f9a1fbf76bc28354ea04c678d4d6753',
}
NORMAL = ['sh', '-c', 'exec python -m sessionquant run --config '
          '"${SQ_SESSION_CONFIG:-config/sessionquant.realtime-paper.example.yaml}" --no-desktop-notifications']
PAPER_CONFIG = '''
import json, os, re, sys
from sessionquant.session_config import load_session_config
from sessionquant.database.config import MySQLConfig, namespace_for
from sessionquant.dashboard import access
def check(value):
    if not value: raise SystemExit('PAPER_CONFIG_INVALID')
value=json.load(sys.stdin); os.environ.update(value['environment'])
check(access.shared_dashboard() and access.protected())
check(re.fullmatch(r'scrypt[$][0-9a-f]{32}[$][0-9a-f]{128}',access.credential()))
check(os.environ.get('SQ_DASHBOARD_READ_ONLY','').lower() not in ('1','true','yes'))
config=load_session_config(os.environ.get('SQ_SESSION_CONFIG','config/sessionquant.realtime-paper.example.yaml'))
db=MySQLConfig.from_env()
check(config.environment=='PAPER_LOCAL' and config.database_backend=='mysql' and config.source=='toss')
check(db.environment in (None,'PAPER_LOCAL') and db.host=='127.0.0.1' and db.port==3306)
check(db.database==value['database'] and db.database!='sessionquant_live')
check(namespace_for(config.db_path,db.namespace,'PAPER_LOCAL').startswith('paper_local_'))
print('PAPER_CONFIG_OK')
'''
PAPER_STATE = '''
import json, os, sys
from datetime import datetime,timezone
from sessionquant.session_config import load_session_config
from sessionquant.database.repository import Repository
def check(value):
    if not value: raise SystemExit('PAPER_STATE_INVALID')
config=load_session_config(os.environ.get('SQ_SESSION_CONFIG','config/sessionquant.realtime-paper.example.yaml'))
check(config.environment=='PAPER_LOCAL' and config.database_backend=='mysql')
os.environ['SQ_ENVIRONMENT']='PAPER_LOCAL'
repo=Repository(config.db_path,backend='mysql',initialize=False,dashboard=True)
try:
    control=repo.get_control('trade_control_state',{}); runtime=repo.get_control('sq_runtime',{})
finally: repo.close()
check(runtime.get('environment')=='PAPER_LOCAL' and runtime.get('live_orders_enabled') is False)
check(control.get('mode')=='paper' and control.get('running') is False)
check(control.get('status') in ('WAITING','WARMING'))
stamp=datetime.fromisoformat(control['heartbeat']); now=datetime.now(timezone.utc)
check(0 <= (now-stamp).total_seconds() <= 60 and stamp >= datetime.fromisoformat(sys.argv[1]))
print('PAPER_WAITING_FRESH')
'''


class TransitionError(ValueError):
    pass


def need(condition, code):
    if not condition:
        raise TransitionError(code)


def run(arguments, *, timeout=30):
    return subprocess.run([str(x) for x in arguments], check=True, text=True,
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout).stdout.strip()


@contextmanager
def locked():
    fd = os.open('/run/sessionquant-cd.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, 'UNSAFE_LOCK')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def secure(path, directory=False):
    info = path.lstat()
    need(path.resolve() == path and info.st_uid == 0 and not info.st_mode & 0o022
         and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)), 'UNSAFE_RELEASE')


def load_cd():
    directory = RELEASE / 'deploy/gcp'
    for path in (RELEASE.parent, RELEASE, RELEASE / 'deploy', directory):
        secure(path, directory=True)
    for name, digest in HASHES.items():
        path = directory / name
        secure(path)
        need(hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'RELEASE_HASH_MISMATCH')
    spec = importlib.util.spec_from_file_location('checked_live_cd', directory / 'live_continuous_delivery.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def service(name):
    output = run(['systemctl', 'show', name, '--property=LoadState,ActiveState,SubState,CanReload,ExecStart,ExecReload'])
    return dict(line.split('=', 1) for line in output.splitlines() if '=' in line)


def paper_action(value):
    need(value.get('LoadState') == 'loaded', 'PAPER_SERVICE_UNAVAILABLE')
    start = value.get('ExecStart', '')
    need('path=/opt/sessionquant/deploy/gcp/start.sh ;' in start
         and 'argv[]=/opt/sessionquant/deploy/gcp/start.sh ;' in start and start.count('{') == 1,
         'UNKNOWN_PAPER_START')
    if (value.get('ActiveState'), value.get('SubState')) == ('active', 'exited'):
        reload = value.get('ExecReload', '')
        need(value.get('CanReload') == 'yes' and 'path=/opt/sessionquant/deploy/gcp/start.sh ;' in reload
             and 'argv[]=/opt/sessionquant/deploy/gcp/start.sh ;' in reload and reload.count('{') == 1,
             'PAPER_RELOAD_UNAVAILABLE')
        return 'reload'
    need(value.get('ActiveState') in {'inactive', 'failed'}, 'PAPER_SERVICE_BUSY')
    return 'start'


def paper_database(cd, image):
    compose = cd.DOCKER + ['compose', '-f', str(PAPER_ROOT / 'deploy/gcp/compose.yaml')]
    plan = json.loads(run(compose + ['config', '--format', 'json']))['services']
    db = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-db-1']))[0]
    labels = db['Config'].get('Labels') or {}
    expected = run(compose + ['config', '--hash', 'db']).split()
    need(db['State']['Running'] is True and db['State'].get('Health', {}).get('Status') == 'healthy'
         and expected == ['db', labels.get('com.docker.compose.config-hash')]
         and db['Image'] == run(cd.DOCKER + ['image', 'inspect', plan['db']['image'], '--format', '{{.Id}}']),
         'PAPER_DATABASE_WOULD_CHANGE')
    previous = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-app-1']))[0]
    old_env = dict(item.split('=', 1) for item in previous['Config'].get('Env', []) if '=' in item)
    env = plan['app'].get('environment') or {}
    keys = ('ENVIRONMENT', 'DB_BACKEND', 'MYSQL_HOST', 'MYSQL_PORT', 'MYSQL_DATABASE', 'DB_NAMESPACE', 'SESSION_CONFIG')
    need(previous['State']['Running'] is False and previous['Image'] == image
         and all(env.get(prefix + key) == old_env.get(prefix + key) for prefix in ('SQ_', 'PQ_') for key in keys),
         'PAPER_CONFIGURATION_CHANGED')
    result = cd.run(cd.DOCKER + ['run', '--rm', '-i', '--network', 'none', '--read-only', '--entrypoint', 'python',
                                image, '-B', '-c', PAPER_CONFIG], timeout=60,
                    input=json.dumps({'environment': env, 'database': plan['db']['environment']['MYSQL_DATABASE']}))
    need(result == 'PAPER_CONFIG_OK', 'PAPER_CONFIGURATION_UNCONFIRMED')


def prerequisites(cd):
    for path in (STATE / 'attempt.json', Path('/var/lib/sessionquant/cd/attempt.json'), cd.GATE,
                 *(ETC / name for name in ('maintenance', 'storage-blocked', 'projection-preparation-blocked'))):
        need(not path.exists() and not path.is_symlink(), 'MAINTENANCE_PRESENT')
    for name in ('market-close', 'run-limit', 'cost-guard', 'maintenance-catchup'):
        need(service('sessionquant-' + name + '.service').get('ActiveState') in {'inactive', 'failed'},
             'PAPER_MAINTENANCE_RUNNING')
    routes = json.loads(run(['tailscale', 'serve', 'status', '--json']))
    address = 'sessionquant-paper.tailf05449.ts.net:8443'
    handlers = (routes.get('Web', {}).get(address) or {}).get('Handlers')
    need(routes.get('AllowFunnel', {}).get(address) is True
         and handlers in ({'/': {'Proxy': 'http://127.0.0.1:8501'}},
                          {'/': {'Proxy': 'http://127.0.0.1:8501/'}}), 'PAPER_ROUTE_MISMATCH')
    action = paper_action(service('sessionquant.service'))
    head = run(['git', '-C', PAPER_ROOT, 'rev-parse', 'HEAD'])
    image = run(cd.DOCKER + ['image', 'inspect', 'sessionquant:local', '--format', '{{.Id}}'])
    info = cd.build_info(image=image)
    need(info.get('source') == 'reviewed_archive' and info.get('revision') == head
         and re.fullmatch('[0-9a-f]{40}', head), 'PAPER_IMAGE_REVISION_MISMATCH')
    paper_database(cd, image)
    delay = run(cd.DOCKER + ['run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'python',
                            image, '-B', '-m', 'sessionquant.market_shutdown', '--startup'], timeout=60)
    need(delay.isdigit() and int(delay) >= 900, 'PAPER_OPERATING_WINDOW_CLOSED')
    return action, image, head


def checked_runtime(cd):
    container, unit = cd.owned_runtime()
    need(cd.runtime_account(container) == 1, 'UNEXPECTED_ACCOUNT')
    info = cd.build_info(container=container['Id'])
    need(info.get('revision') == REVISION and info.get('source') == 'reviewed_archive', 'LIVE_REVISION_MISMATCH')
    cd.verify_applied_environment(container)
    return container, unit


def shutdown_probe(cd, container, *, run_id=None, gate_owner=None, gate_created_at=None, timeout=45):
    from shutdown_guard import probe_source
    source = (RELEASE / 'deploy/gcp/live_update_guard.py').read_text()
    probe = probe_source(source, account=1, run_id=run_id, gate_owner=gate_owner, gate_created_at=gate_created_at)
    value = json.loads(cd.run(cd.DOCKER + ['exec', '-i', container['Id'], 'python', '-'], input=probe, timeout=timeout))
    need(value.get('status') == 'READY', 'SHUTDOWN_CHECK_FAILED')
    return value


def after_gate(cd, old, unit, run_id, owner, created):
    active, current = checked_runtime(cd)
    need(active['Id'] == old['Id'] and current.get('InvocationID') == unit.get('InvocationID'), 'LIVE_RUNTIME_CHANGED')
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            result = shutdown_probe(cd, old, run_id=run_id, gate_owner=owner, gate_created_at=created,
                                    timeout=max(1, min(30, int(deadline - time.monotonic()))))
            active, current = cd.owned_runtime()
            need(active['Id'] == old['Id'] and current.get('InvocationID') == unit.get('InvocationID'), 'LIVE_RUNTIME_CHANGED')
            return result
        except subprocess.CalledProcessError as error:
            if (error.stderr or '').strip() != 'SQ_CHECK_FAILED=WAIT_POST_GATE_RECONCILIATION':
                raise
            time.sleep(min(2, max(0, deadline - time.monotonic())))
    raise TransitionError('POST_GATE_RECONCILIATION_TIMEOUT')


def transition(cd):
    with locked():
        action, image, head = prerequisites(cd)
        old, unit = checked_runtime(cd)
        before = shutdown_probe(cd, old)
        run(['systemctl', 'disable', '--now', 'sessionquant-live-cd.timer'])
        need(service('sessionquant-live-cd.service').get('ActiveState') in {'inactive', 'failed'}, 'LIVE_CD_RUNNING')
        owner = uuid4().hex
        created = stopping = False
        try:
            cd.create_gate(owner, REVISION)
            created = True
            gate = json.loads(cd.GATE.read_text())
            print('신규 매수를 차단했습니다. 같은 계좌의 새 대사 결과를 확인한 뒤 정상 종료합니다.', flush=True)
            after_gate(cd, old, unit, before['run_id'], owner, gate['created_at'])
            stopping = True
            cd.wait_normal_stop(old)
        except BaseException:
            if created and not stopping:
                cd.clear_gate(owner)
            raise
        # 검증된 도우미가 컨테이너·자신의 복구 표시·임시 서비스의 정상 종료를 모두 확인합니다.
        need(paper_action(service('sessionquant.service')) == action
             and run(cd.DOCKER + ['image', 'inspect', 'sessionquant:local', '--format', '{{.Id}}']) == image
             and run(['git', '-C', PAPER_ROOT, 'rev-parse', 'HEAD']) == head, 'PAPER_CHANGED_DURING_STOP')
        cd.clear_gate(owner)
        print('실계좌가 정상 종료됐습니다. 기존 모의 운영 서비스를 시작합니다. 준비는 최대 두 시간 걸릴 수 있습니다.', flush=True)
        started = datetime.now(timezone.utc).isoformat()
        run(['systemctl', action, 'sessionquant.service'], timeout=7500)
        paper = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-app-1']))[0]
        need(paper['State']['Running'] is True and paper['State'].get('Health', {}).get('Status') == 'healthy'
             and paper['Image'] == image and paper['Config']['Cmd'] == NORMAL, 'PAPER_OPERATING_NOT_CONFIRMED')
        applied = dict(item.split('=', 1) for item in paper['Config'].get('Env', []) if '=' in item)
        need(applied.get('SQ_DASHBOARD_READ_ONLY', '').lower() not in {'1', 'true', 'yes'}, 'PAPER_READ_ONLY')
        need(applied.get('SQ_DASHBOARD_ACCESS') == 'shared'
             and re.fullmatch(r'scrypt[$][0-9a-f]{32}[$][0-9a-f]{128}', applied.get('SQ_DASHBOARD_ADMIN_HASH', '')),
             'PAPER_AUTHENTICATION_UNCONFIRMED')
        result = cd.run(cd.DOCKER + ['exec', 'sessionquant-app-1', 'python', '-B', '-c', PAPER_STATE, started], timeout=45)
        need(result == 'PAPER_WAITING_FRESH', 'PAPER_ENGINE_WAITING_UNCONFIRMED')
        print('모의 운영 엔진·최신 응답·매매 시작 대기를 확인했습니다: https://sessionquant-paper.tailf05449.ts.net:8443/', flush=True)
        print('실계좌 CD 타이머는 해제 상태입니다. 매매 시작 요청과 접속 경로 변경은 하지 않았습니다.', flush=True)


def main():
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER')
    need(len(sys.argv) == 1, 'UNEXPECTED_ARGUMENTS')
    os.umask(0o077)
    sys.dont_write_bytecode = True
    transition(load_cd())


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        code = str(error) if isinstance(error, TransitionError) else type(error).__name__
        if isinstance(error, subprocess.CalledProcessError):
            match = re.fullmatch(r'SQ_CHECK_FAILED=([A-Z_]{1,64})\s*', error.stderr or '')
            if match:
                code = match.group(1)
        print('전환 중단: ' + code, file=sys.stderr)
        print('복구·점검 표시를 임의로 지우지 마세요. 실계좌가 실행 중일 수 있으며 모의 운영 시작은 확인되지 않았습니다.', file=sys.stderr)
        raise SystemExit(1) from None
