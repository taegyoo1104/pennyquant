#!/usr/bin/env python3
"""실계좌 1의 정상 종료를 확인한 뒤 거래소 일정에 따라 모의 화면을 연다."""
import argparse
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
INSPECTION = ['python', '-m', 'sessionquant.inspection_dashboard']
AUTO_TIMER = 'sessionquant-auto-operating.timer'
INSPECTION_FILES = {
    'compose.yaml': '2b713431b7e9060b22d08c9fcfda7d9d1364603a326c3f8d2abe8bad41dd1d28',
    'compose.inspection.yaml': 'd10cf9ba493360f89e111ff2fda4501bd6809f3dbcbd40b9df9c977d4438ae37',
}
PHASE = 'ENTRY'
KNOWN_CODES = set('''ACCOUNT_MATCH ARGUMENT AUTO_CAPITAL_ACCOUNT AUTO_CAPITAL_READER_UNSUPPORTED
AUTO_CAPITAL_REVISION AUTO_CAPITAL_SCHEMA BASELINE_HOLDINGS CALENDAR_UNCONFIRMED CAPITAL_EQUITY
CAPITAL_READER_UNSUPPORTED CAPITAL_SCHEMA CHECK_ERROR EXIT_INTENTS FRESHNESS GATE_ARGUMENT
GATE_OWNER_MISMATCH GATE_TIME GUARD_HASH_MISMATCH LIVE_CD_RUNNING LIVE_REVISION_MISMATCH
LIVE_RUNTIME_CHANGED MAINTENANCE_PRESENT MARKET_OPEN_NEAR MARKET_WINDOW MISSING_STATE NEW_SESSION
NEW_SESSION_STATE ORDERS PAPER_AUTHENTICATION_UNCONFIRMED PAPER_CHANGED_DURING_STOP
PAPER_CONFIGURATION_CHANGED PAPER_CONFIGURATION_UNCONFIRMED PAPER_DATABASE_WOULD_CHANGE
PAPER_ENGINE_WAITING_UNCONFIRMED PAPER_IMAGE_REVISION_MISMATCH PAPER_MAINTENANCE_RUNNING
PAPER_OPERATING_NOT_CONFIRMED PAPER_OPERATING_WINDOW_CLOSED PAPER_READ_ONLY PAPER_RELOAD_UNAVAILABLE
PAPER_ROUTE_MISMATCH PAPER_SERVICE_BUSY PAPER_SERVICE_UNAVAILABLE PENDING_CANCELLATIONS
PENDING_CAPITAL_ADJUSTMENT PENDING_SELL POSITIONS POST_GATE_RECONCILIATION_TIMEOUT PREFLIGHT_BLOCKERS
RECONCILIATION RELEASE_HASH_MISMATCH RUN_ID_MISMATCH SHUTDOWN_CHECK_FAILED TRADE_STATE UNEXPECTED_ACCOUNT
UNEXPECTED_ARGUMENTS UNEXPECTED_GATE UNKNOWN_PAPER_START UNSAFE_GATE UNSAFE_LOCK UNSAFE_RELEASE
WAIT_POST_GATE_RECONCILIATION WRONG_HOST_OR_USER'''.split())
KNOWN_CODES.update('''PAPER_ACCESS_NOT_SHARED PAPER_ACCESS_UNPROTECTED PAPER_ADMIN_HASH_INVALID
PAPER_ENVIRONMENT_MISMATCH PAPER_BACKEND_MISMATCH PAPER_SOURCE_MISMATCH PAPER_DB_ENVIRONMENT_MISMATCH
PAPER_DB_HOST_MISMATCH PAPER_DB_PORT_MISMATCH PAPER_DB_NAME_MISMATCH PAPER_DB_LIVE_NAME
PAPER_NAMESPACE_MISMATCH PAPER_COMPOSE_ENVIRONMENT_ENCODING'''.split())
KNOWN_CODES.update('''RECONCILIATION_FORMAT RECONCILIATION_HALTED RECONCILIATION_TIMEOUT
CONDITIONAL_CHECK_FORMAT CONDITIONAL_CHECK_TIMEOUT EXTERNAL_CONDITIONAL_ORDER
HOLDINGS_MISMATCH EXTERNAL_OPEN_ORDER ENTRY_BLOCKED PAPER_INSPECTION_CONFIG PAPER_STORAGE
PAPER_INSPECTION_UNCONFIRMED PAPER_TIMER_NOT_CONFIGURED PAPER_TIMER_NOT_RUNNING
PAPER_DATABASE_CHANGED LIVE_STOP_UNCONFIRMED PAPER_HEALTH_UNCONFIRMED'''.split())
PAPER_CONFIG = '''
import json, os, re, sys
from sessionquant.session_config import load_session_config
from sessionquant.database.config import MySQLConfig, namespace_for
from sessionquant.dashboard import access
def check(value, code):
    if not value:
        print('SQ_CHECK_FAILED='+code,file=sys.stderr)
        raise SystemExit(1)
value=json.load(sys.stdin); os.environ.update(value['environment'])
check(access.shared_dashboard(),'PAPER_ACCESS_NOT_SHARED')
check(access.protected(),'PAPER_ACCESS_UNPROTECTED')
check(re.fullmatch(r'scrypt[$][0-9a-f]{32}[$][0-9a-f]{128}',access.credential()),'PAPER_ADMIN_HASH_INVALID')
check(os.environ.get('SQ_DASHBOARD_READ_ONLY','').lower() not in ('1','true','yes'),'PAPER_READ_ONLY')
config=load_session_config(os.environ.get('SQ_SESSION_CONFIG','config/sessionquant.realtime-paper.example.yaml'))
db=MySQLConfig.from_env()
check(config.environment=='PAPER_LOCAL','PAPER_ENVIRONMENT_MISMATCH')
check(config.database_backend=='mysql','PAPER_BACKEND_MISMATCH')
check(config.source=='toss','PAPER_SOURCE_MISMATCH')
check(db.environment in (None,'PAPER_LOCAL'),'PAPER_DB_ENVIRONMENT_MISMATCH')
check(db.host=='127.0.0.1','PAPER_DB_HOST_MISMATCH')
check(db.port==3306,'PAPER_DB_PORT_MISMATCH')
check(db.database==value['database'],'PAPER_DB_NAME_MISMATCH')
check(db.database!='sessionquant_live','PAPER_DB_LIVE_NAME')
check(namespace_for(config.db_path,db.namespace,'PAPER_LOCAL').startswith('paper_local_'),'PAPER_NAMESPACE_MISMATCH')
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


def stage(code, label):
    global PHASE
    PHASE = code
    print('확인 단계: ' + label, flush=True)


def describe_failure(error):
    code = 'CHECK_FAILED'
    if isinstance(error, TransitionError) and str(error) in KNOWN_CODES:
        code = str(error)
    elif isinstance(error, subprocess.CalledProcessError):
        code = 'COMMAND_FAILED'
        match = re.fullmatch(r'SQ_CHECK_FAILED=([A-Z_]{1,64})\s*', error.stderr or '')
        if match and match.group(1) in KNOWN_CODES:
            code = match.group(1)
    elif isinstance(error, subprocess.TimeoutExpired):
        code = 'COMMAND_TIMEOUT'
    elif isinstance(error, BlockingIOError):
        code = 'MANAGEMENT_LOCK_BUSY'
    elif isinstance(error, KeyboardInterrupt):
        code = 'INTERRUPTED'
    result = '전환 중단: 단계=' + PHASE + ' 검사=' + code
    if isinstance(error, subprocess.CalledProcessError) and type(error.returncode) is int:
        result += ' 종료코드=' + str(error.returncode)
    return result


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


def compose_environment(value):
    """기본 Compose config 출력만 한 번 역변환한다. 실제 환경 파일·컨테이너 값에는 적용하지 않는다."""
    need(isinstance(value, dict), 'PAPER_COMPOSE_ENVIRONMENT_ENCODING')
    result = {}
    for key, item in value.items():
        need(isinstance(key, str) and (item is None or isinstance(item, str)), 'PAPER_COMPOSE_ENVIRONMENT_ENCODING')
        if item is None:
            continue
        # Compose는 기본 JSON 출력에서도 모든 $를 $$로 표시한다. 원래 $$는 $$$$이므로 그대로 복원된다.
        need(re.fullmatch(r'(?:[^$]|\$\$)*', item) is not None, 'PAPER_COMPOSE_ENVIRONMENT_ENCODING')
        result[key] = item.replace('$$', '$')
    return result


def paper_database(cd, image):
    compose = cd.DOCKER + ['compose', '-f', str(PAPER_ROOT / 'deploy/gcp/compose.yaml')]
    stage('PAPER_COMPOSE_PLAN', '기존 모의 서비스 실행 설정')
    plan = json.loads(run(compose + ['config', '--format', 'json']))['services']
    env = compose_environment(plan['app'].get('environment') or {})
    db_env = compose_environment(plan['db'].get('environment') or {})
    stage('PAPER_DB_STATE', '기존 모의 DB 상태')
    db = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-db-1']))[0]
    labels = db['Config'].get('Labels') or {}
    stage('PAPER_DB_CONFIG_HASH', '모의 DB 설정 일치')
    expected = run(compose + ['config', '--hash', 'db']).split()
    stage('PAPER_DB_IMAGE', '모의 DB 이미지 일치')
    need(db['State']['Running'] is True and db['State'].get('Health', {}).get('Status') == 'healthy'
         and expected == ['db', labels.get('com.docker.compose.config-hash')]
         and db['Image'] == run(cd.DOCKER + ['image', 'inspect', plan['db']['image'], '--format', '{{.Id}}']),
         'PAPER_DATABASE_WOULD_CHANGE')
    stage('PAPER_PREVIOUS_APP', '이전 모의 앱과 장부 선택 일치')
    previous = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-app-1']))[0]
    old_env = dict(item.split('=', 1) for item in previous['Config'].get('Env', []) if '=' in item)
    keys = ('ENVIRONMENT', 'DB_BACKEND', 'MYSQL_HOST', 'MYSQL_PORT', 'MYSQL_DATABASE', 'DB_NAMESPACE', 'SESSION_CONFIG')
    need(previous['State']['Running'] is False and previous['Image'] == image
         and all(env.get(prefix + key) == old_env.get(prefix + key) for prefix in ('SQ_', 'PQ_') for key in keys),
         'PAPER_CONFIGURATION_CHANGED')
    stage('PAPER_OFFLINE_CONFIG', '모의 설정과 공개 화면 인증의 오프라인 검사')
    result = cd.run(cd.DOCKER + ['run', '--rm', '-i', '--network', 'none', '--read-only', '--entrypoint', 'python',
                                image, '-B', '-c', PAPER_CONFIG], timeout=60,
                    input=json.dumps({'environment': env, 'database': db_env['MYSQL_DATABASE']}))
    need(result == 'PAPER_CONFIG_OK', 'PAPER_CONFIGURATION_UNCONFIRMED')


def check_inspection_plan():
    # 대상 VM의 기존 모의 전용 Compose 정의를 확인한다. 로컬 수정본으로 바뀐 경우 실행하지 않는다.
    for name, digest in INSPECTION_FILES.items():
        path = PAPER_ROOT / 'deploy/gcp' / name
        secure(path)
        need(hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'PAPER_INSPECTION_CONFIG')
    for path in ('/var/lib/sessionquant/mysql', '/var/lib/sessionquant/backups'):
        info = os.statvfs(path)
        need(info.f_bavail * info.f_frsize >= 2048 * 1024 ** 2
             and (not info.f_files or info.f_favail / info.f_files >= 0.05), 'PAPER_STORAGE')
    enabled = ETC / 'auto-operating-enabled'
    need(enabled.is_file() and not enabled.is_symlink()
         and run(['systemctl', 'is-enabled', AUTO_TIMER]) == 'enabled', 'PAPER_TIMER_NOT_CONFIGURED')
    need(service('sessionquant-storage-guard.timer').get('LoadState') == 'loaded',
         'PAPER_TIMER_NOT_CONFIGURED')


def check_route():
    routes = json.loads(run(['tailscale', 'serve', 'status', '--json']))
    address = 'sessionquant-paper.tailf05449.ts.net:8443'
    handlers = (routes.get('Web', {}).get(address) or {}).get('Handlers')
    need(routes.get('AllowFunnel', {}).get(address) is True
         and handlers in ({'/': {'Proxy': 'http://127.0.0.1:8501'}},
                          {'/': {'Proxy': 'http://127.0.0.1:8501/'}}), 'PAPER_ROUTE_MISMATCH')


def prerequisites(cd):
    stage('MAINTENANCE_MARKERS', '기존 배포·점검 표시')
    for path in (STATE / 'attempt.json', Path('/var/lib/sessionquant/cd/attempt.json'), cd.GATE,
                 *(ETC / name for name in ('maintenance', 'storage-blocked', 'projection-preparation-blocked'))):
        need(not path.exists() and not path.is_symlink(), 'MAINTENANCE_PRESENT')
    for name in ('market-close', 'run-limit', 'cost-guard', 'maintenance-catchup'):
        labels = {'market-close': '장 마감', 'run-limit': '최대 실행 시간',
                  'cost-guard': '비용 보호', 'maintenance-catchup': '자료 정리'}
        stage('PAPER_SERVICE_' + name.replace('-', '_').upper(), labels[name] + ' 서비스 상태')
        need(service('sessionquant-' + name + '.service').get('ActiveState') in {'inactive', 'failed'},
             'PAPER_MAINTENANCE_RUNNING')
    stage('PAPER_ROUTE', '기존 공개 주소의 모의 화면 연결')
    check_route()
    stage('PAPER_SERVICE', '모의 운영 서비스 시작 경로')
    action = paper_action(service('sessionquant.service'))
    stage('PAPER_HEAD', '기존 모의 배포 커밋')
    head = run(['git', '-C', PAPER_ROOT, 'rev-parse', 'HEAD'])
    stage('PAPER_IMAGE_ID', '기존 모의 이미지 식별자')
    image = run(cd.DOCKER + ['image', 'inspect', 'sessionquant:local', '--format', '{{.Id}}'])
    stage('PAPER_IMAGE_SOURCE', '모의 이미지의 검토된 빌드 출처')
    info = cd.build_info(image=image)
    need(info.get('source') == 'reviewed_archive' and info.get('revision') == head
         and re.fullmatch('[0-9a-f]{40}', head), 'PAPER_IMAGE_REVISION_MISMATCH')
    paper_database(cd, image)
    stage('PAPER_CALENDAR', '모의 운영 시작 가능 시간')
    delay = run(cd.DOCKER + ['run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'python',
                            image, '-B', '-m', 'sessionquant.market_shutdown', '--startup'], timeout=60)
    if delay == '0':
        stage('PAPER_INSPECTION_PLAN', '휴장·폐장 모의 조회 화면과 다음 거래일 자동 운영 대기 설정')
        check_inspection_plan()
        action = 'inspect-' + action
    else:
        need(delay.isdigit() and int(delay) >= 900, 'PAPER_OPERATING_WINDOW_CLOSED')
    return action, image, head


def checked_runtime(cd):
    stage('LIVE_OWNERSHIP', '실계좌 컨테이너와 관리 서비스의 소유 관계')
    container, unit = cd.owned_runtime()
    need(cd.runtime_account(container) == 1, 'UNEXPECTED_ACCOUNT')
    stage('LIVE_IMAGE_SOURCE', '실계좌 이미지의 고정 버전')
    info = cd.build_info(container=container['Id'])
    need(info.get('revision') == REVISION and info.get('source') == 'reviewed_archive', 'LIVE_REVISION_MISMATCH')
    stage('LIVE_ENVIRONMENT', '실계좌 적용 설정 일치')
    cd.verify_applied_environment(container)
    return container, unit


def shutdown_probe(cd, container, *, run_id=None, gate_owner=None, gate_created_at=None, timeout=90):
    from shutdown_guard import probe_source
    source = (RELEASE / 'deploy/gcp/live_update_guard.py').read_text()
    probe = probe_source(source, account=1, run_id=run_id, gate_owner=gate_owner, gate_created_at=gate_created_at)
    value = json.loads(cd.run(cd.DOCKER + ['exec', '-i', container['Id'], 'python', '-'], input=probe, timeout=timeout))
    need(value.get('status') == 'READY' and isinstance(value.get('run_id'), str)
         and re.fullmatch('[0-9a-f]{32}', value['run_id']) and (run_id is None or value['run_id'] == run_id),
         'SHUTDOWN_CHECK_FAILED')
    if 'WAIT_RECONCILIATION' in value.get('waited', []):
        print('대사 미완료 상태를 감지한 뒤 더 최근의 일치 결과를 확인했습니다.', flush=True)
    if 'WAIT_CONDITIONAL_CHECK' in value.get('waited', []):
        print('조건주문 조회가 갱신되어 대기 주문이 없음을 확인했습니다.', flush=True)
    return value


def after_gate(cd, old, unit, run_id, owner, created):
    active, current = checked_runtime(cd)
    need(active['Id'] == old['Id'] and current.get('InvocationID') == unit.get('InvocationID'), 'LIVE_RUNTIME_CHANGED')
    stage('LIVE_POST_GATE_CHECK', '차단 이후 갱신된 계좌 대사·조건주문·매매 응답 확인 (최대 60초)')
    result = shutdown_probe(cd, old, run_id=run_id, gate_owner=owner, gate_created_at=created)
    stage('LIVE_RUNTIME_RECHECK', '종료 직전 동일한 실계좌 실행 확인')
    active, current = cd.owned_runtime()
    need(active['Id'] == old['Id'] and current.get('InvocationID') == unit.get('InvocationID'), 'LIVE_RUNTIME_CHANGED')
    return result


def paper_app(cd, image, *, inspection):
    paper = json.loads(run(cd.DOCKER + ['inspect', 'sessionquant-app-1']))[0]
    need(paper['State']['Running'] is True and paper['State'].get('Health', {}).get('Status') == 'healthy'
         and paper['Image'] == image and paper['Config']['Cmd'] == (INSPECTION if inspection else NORMAL),
         'PAPER_INSPECTION_UNCONFIRMED' if inspection else 'PAPER_OPERATING_NOT_CONFIRMED')
    applied = dict(item.split('=', 1) for item in paper['Config'].get('Env', []) if '=' in item)
    read_only = applied.get('SQ_DASHBOARD_READ_ONLY', '').lower() in {'1', 'true', 'yes'}
    need(read_only == inspection, 'PAPER_INSPECTION_UNCONFIRMED' if inspection else 'PAPER_READ_ONLY')
    need(applied.get('SQ_DASHBOARD_ACCESS') == 'shared'
         and re.fullmatch(r'scrypt[$][0-9a-f]{32}[$][0-9a-f]{128}', applied.get('SQ_DASHBOARD_ADMIN_HASH', '')),
         'PAPER_AUTHENTICATION_UNCONFIRMED')


def open_inspection(cd, image):
    stage('PAPER_INSPECTION_START', '휴장·폐장용 모의 조회 화면만 시작')
    # 기존 실계좌 제어기가 잠금을 모두 반납한 뒤 진입한다. DB는 교체하거나 시작하지 않는다.
    with cd.live.lifecycle_locks():
        cd.live.verify_idle(root=PAPER_ROOT)
        need(not cd.REVIEW.exists() and not cd.REVIEW.is_symlink()
             and not cd.GATE.exists() and not cd.GATE.is_symlink(), 'LIVE_STOP_UNCONFIRMED')
        check_inspection_plan()
        check_route()
        paper_database(cd, image)
        compose = cd.DOCKER + ['compose']
        for name in INSPECTION_FILES:
            compose.extend(['-f', str(PAPER_ROOT / 'deploy/gcp' / name)])
        db_id = cd.DOCKER + ['inspect', 'sessionquant-db-1', '--format', '{{.Id}}']
        before = run(db_id)
        need(bool(before), 'PAPER_DATABASE_CHANGED')
        run(['systemctl', 'start', 'sessionquant-storage-guard.timer'])
        run(compose + ['up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                       '--wait', '--wait-timeout', '480', 'app'], timeout=510)
        stage('PAPER_INSPECTION_VERIFY', '모의 DB 유지·조회 전용 실행·관리자 로그인·화면 응답')
        need(run(db_id) == before, 'PAPER_DATABASE_CHANGED')
        paper_app(cd, image, inspection=True)
        check_route()
        need(run(['curl', '--noproxy', '*', '-fsS', '--max-time', '8',
                  'http://127.0.0.1:8501/_stcore/health']) == 'ok', 'PAPER_HEALTH_UNCONFIRMED')
    print('모의 조회 화면 정상 응답 https://sessionquant-paper.tailf05449.ts.net:8443/', flush=True)
    stage('PAPER_AUTO_OPERATING', '기존 개장일 운영 대기 타이머 가동')
    run(['systemctl', 'start', AUTO_TIMER])
    need(service(AUTO_TIMER).get('ActiveState') == 'active', 'PAPER_TIMER_NOT_RUNNING')
    print('전환 완료. 실계좌 종료·모의 조회 화면·개장일 자동 전환 타이머를 확인했습니다. 매매 시작은 수동입니다.', flush=True)


def transition(cd, *, check_only=False):
    stage('MANAGEMENT_LOCK', '배포·자동 기동 공통 잠금')
    with locked():
        action, image, head = prerequisites(cd)
        old, unit = checked_runtime(cd)
        stage('LIVE_SHUTDOWN_CHECK', '실계좌의 빈 보유·주문·대사 상태')
        before = shutdown_probe(cd, old)
        if check_only:
            print('읽기 전용 사전 검사를 통과했습니다. 타이머·매매·서비스·접속 경로는 변경하지 않았습니다.', flush=True)
            return
        stage('LIVE_CD_TIMER_DISABLE', '다음 실계좌 자동 배포 해제')
        run(['systemctl', 'disable', '--now', 'sessionquant-live-cd.timer'])
        stage('LIVE_CD_STATE', '실계좌 자동 배포 작업 종료 여부')
        need(service('sessionquant-live-cd.service').get('ActiveState') in {'inactive', 'failed'}, 'LIVE_CD_RUNNING')
        owner = uuid4().hex
        created = stopping = False
        try:
            stage('LIVE_GATE_CREATE', '이 전환 작업의 신규 매수 차단 표시 생성')
            cd.create_gate(owner, REVISION)
            created = True
            gate = json.loads(cd.GATE.read_text())
            print('신규 매수를 차단했습니다. 같은 계좌의 새 대사 결과를 확인한 뒤 정상 종료합니다.', flush=True)
            after_gate(cd, old, unit, before['run_id'], owner, gate['created_at'])
            stopping = True
            stage('LIVE_NORMAL_STOP', '고정한 실계좌 컨테이너의 정상 종료')
            cd.wait_normal_stop(old)
        except BaseException:
            if created and not stopping:
                cd.clear_gate(owner)
            raise
        # 검증된 도우미가 컨테이너·자신의 복구 표시·임시 서비스의 정상 종료를 모두 확인합니다.
        stage('PAPER_HANDOFF_RECHECK', '실계좌 종료 후 모의 서비스·이미지 재확인')
        need(paper_action(service('sessionquant.service')) == action.removeprefix('inspect-')
             and run(cd.DOCKER + ['image', 'inspect', 'sessionquant:local', '--format', '{{.Id}}']) == image
             and run(['git', '-C', PAPER_ROOT, 'rev-parse', 'HEAD']) == head, 'PAPER_CHANGED_DURING_STOP')
        stage('LIVE_GATE_CLEAR', '이 전환 작업의 신규 매수 차단 표시 해제')
        cd.clear_gate(owner)
        if action.startswith('inspect-'):
            print('실계좌가 정상 종료됐습니다. 실계좌 자동 배포는 해제 상태입니다.', flush=True)
            open_inspection(cd, image)
            return
        print('실계좌가 정상 종료됐습니다. 기존 모의 운영 서비스를 시작합니다. 준비는 최대 두 시간 걸릴 수 있습니다.', flush=True)
        started = datetime.now(timezone.utc).isoformat()
        stage('PAPER_START', '기존 모의 운영 서비스 시작')
        run(['systemctl', action, 'sessionquant.service'], timeout=7500)
        stage('PAPER_RUNTIME_VERIFY', '모의 운영 앱·화면·인증 확인')
        paper_app(cd, image, inspection=False)
        stage('PAPER_HEARTBEAT_VERIFY', '모의 엔진의 최신 응답과 매매 시작 대기')
        result = cd.run(cd.DOCKER + ['exec', 'sessionquant-app-1', 'python', '-B', '-c', PAPER_STATE, started], timeout=45)
        need(result == 'PAPER_WAITING_FRESH', 'PAPER_ENGINE_WAITING_UNCONFIRMED')
        print('모의 운영 엔진·최신 응답·매매 시작 대기를 확인했습니다: https://sessionquant-paper.tailf05449.ts.net:8443/', flush=True)
        print('실계좌 CD 타이머는 해제 상태입니다. 매매 시작 요청과 접속 경로 변경은 하지 않았습니다.', flush=True)


def main():
    stage('HOST_VALIDATION', '실행 호스트와 관리자 권한')
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-only', action='store_true', help='변경 없이 사전 검사만 실행합니다.')
    args = parser.parse_args()
    os.umask(0o077)
    sys.dont_write_bytecode = True
    stage('SOURCE_VERIFICATION', '고정된 운영 도우미의 파일과 해시')
    transition(load_cd(), check_only=args.check_only)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        print(describe_failure(error), file=sys.stderr)
        print('복구·점검 표시를 임의로 지우지 마세요. 실계좌가 실행 중일 수 있으며 모의 운영 시작은 확인되지 않았습니다.', file=sys.stderr)
        raise SystemExit(1) from None
