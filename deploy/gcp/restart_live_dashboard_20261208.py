#!/usr/bin/env python3
"""2026-12-08 복구: 이전 9d38133 버전만 새 사전 검사 후 매매 대기로 재개합니다."""
import fcntl, gzip, hashlib, importlib.util, json, os, re, signal, stat, subprocess, sys, time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

REV = '9d38133cb2ba29786e47f9674ee2911ffa4b138a'
IMAGE = 'sha256:f3c1ebc3523669afb8263cd1a32d1039780fb6b9acf77e51c62564f13ed3b443'
ACCOUNT = 1
ROOT = Path('/var/lib/sessionquant/live-cd/releases') / REV
DATA = Path('/var/lib/sessionquant/live')
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
LIVE = 'sessionquant-live-live-db-1'
HASHES = {
    'live_strategy.py': '960717989ca6bf7769e8ca7d66c143760f8218a9d7cfbdc6fda95f35fc70dfbb',
    'compose.live.yaml': 'e2186f4aa92438378e2252dcbb5bb17e9042957662aa8626c156f93ec4574cf4',
    'compose.yaml': '2b713431b7e9060b22d08c9fcfda7d9d1364603a326c3f8d2abe8bad41dd1d28',
}
HANDOFF_SHA = 'bbea70613db3371cbe22e91a0952521b64304f39944cc7e2c312de8ce17c6ec8'
ETC = Path('/etc/sessionquant')
GATE = ETC/'live/cd-maintenance.json'
UNIT = 'sessionquant-live-controller.service'
NAME = 'sessionquant-live-manual'
NAMES = ('trade_control_state','live_portfolio_v1','fractional_strategy_v1','live_adapter_status')
EXPIRY = '계좌별 소수점 주문 자격은 같은 미국 날짜에 확인한 24시간 이내 근거가 필요함'

def need(condition, code):
    if not condition: raise ValueError(code)

def now(): return datetime.now(timezone.utc)

def run(args, **kwargs):
    result = subprocess.run(args, text=True, capture_output=True, stdin=subprocess.DEVNULL if 'input' not in kwargs else None,
                            timeout=kwargs.pop('timeout', 30), **kwargs)
    need(result.returncode == 0, 'COMMAND_FAILED')
    return result.stdout.strip()

def sql(query):
    return run(DOCKER + ['exec', '-i', LIVE, 'sh', '-c',
        'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -u root -N -B --database=sessionquant_live'], input=query+'\n')

def private(path):
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077, 'UNSAFE_PRIVATE_FILE')

def private_directory(path):
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISDIR(info.st_mode) and info.st_uid == 0
         and not info.st_mode & 0o077, 'UNSAFE_EVIDENCE_DIRECTORY')

def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(descriptor)
    finally: os.close(descriptor)

def save(path, value):
    with path.open('x') as handle:
        os.fchmod(handle.fileno(), 0o600); json.dump(value, handle); handle.flush(); os.fsync(handle.fileno())
    sync_directory(path.parent)

@contextmanager
def locks(names):
    with ExitStack() as stack:
        descriptors = []
        for name in names:
            fd = os.open('/run/sessionquant-'+name+'.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd); need(info.st_uid == 0 and stat.S_ISREG(info.st_mode), 'UNSAFE_LOCK')
            fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            descriptors.append(fd)
        yield tuple(descriptors)

def load_helper():
    need(ROOT.resolve() == ROOT, 'UNSAFE_RELEASE')
    for directory in (ROOT.parent, ROOT, ROOT/'deploy', ROOT/'deploy/gcp'):
        info = directory.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, 'UNSAFE_RELEASE')
    for name, digest in HASHES.items():
        path = ROOT/'deploy/gcp'/name; info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
             and path.resolve() == path and hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'RELEASE_HASH_MISMATCH')
    spec = importlib.util.spec_from_file_location('checked_live_strategy', ROOT/'deploy/gcp/live_strategy.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module

def configuration():
    result = {}
    for name in ('live.env','live-db.env','live/strategy.yaml'):
        path = ETC/name; info = path.lstat()
        need(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == 0
             and not info.st_mode & 0o022 and info.st_size <= 65536, 'UNSAFE_CONFIGURATION')
        result[name] = path.read_bytes()
    return result

def helper_arguments(action, descriptors=None):
    need(action in ('preflight', 'run'), 'INVALID_HELPER_ACTION')
    arguments = [action, '--deployment-root', str(ROOT), '--image', IMAGE]
    if action == 'preflight':
        need(descriptors, 'PREFLIGHT_LOCKS_REQUIRED')
        arguments += ['--lock-fds', ','.join(map(str, descriptors))]
    else:
        need(descriptors is None, 'UNEXPECTED_RUNTIME_LOCKS')
        arguments += ['--execute', '--acknowledge-live-orders', '--confirm-account-seq', str(ACCOUNT)]
    return arguments


class ExistingDatabaseProcess:
    """검증한 이전 도우미의 DB 준비 호출만 기존 DB 조회로 대체합니다."""
    def __init__(self, helper, expected):
        self.helper, self.expected = helper, expected

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, arguments, **kwargs):
        compose = self.helper.compose_command(ROOT)
        if arguments == compose + ['up', '-d', '--wait', '--wait-timeout', '240', 'live-db']:
            need((kwargs.get('env') or {}).get('SQ_LIVE_IMAGE') == IMAGE, 'DATABASE_ENVIRONMENT_CHANGED')
            need(databases(self.helper) == self.expected, 'DATABASE_CONTAINER_CHANGED')
            print('기존 DB 정상 상태 확인 완료. DB 생성·재시작·이미지 변경은 하지 않습니다.', flush=True)
            return subprocess.CompletedProcess(arguments, 0)
        need(not ('compose' in arguments and 'up' in arguments), 'UNEXPECTED_DATABASE_START')
        return subprocess.run(arguments, **kwargs)


def prepare_checked_runner(archive, db_ids):
    """실행 중인 서비스가 사용할 복구 도우미와 DB 식별 증거를 영구 보관합니다."""
    source = Path(__file__).resolve()
    private(source)
    content = source.read_bytes()
    runner = archive/'checked-runner.py'
    with runner.open('xb') as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(content); output.flush(); os.fsync(output.fileno())
    receipt = archive/'database.json'
    save(receipt, {'revision': REV, 'image': IMAGE, 'databases': db_ids,
                   'runner_sha256': hashlib.sha256(content).hexdigest()})
    return runner, receipt


def checked_helper(action, receipt_path, descriptors=None):
    receipt = Path(receipt_path)
    need(receipt.name == 'database.json' and receipt.parent.parent == DATA/'recovery'
         and re.fullmatch('restart-20261208-[0-9a-f]{32}', receipt.parent.name), 'INVALID_RUNNER_RECEIPT')
    private_directory(receipt.parent.parent); private_directory(receipt.parent); private(receipt)
    need(receipt.stat().st_size <= 65536, 'RUNNER_RECEIPT_TOO_LARGE')
    value = json.loads(receipt.read_text())
    runner = receipt.parent/'checked-runner.py'; private(runner)
    need(Path(__file__).resolve() == runner and value.get('revision') == REV and value.get('image') == IMAGE
         and hashlib.sha256(runner.read_bytes()).hexdigest() == value.get('runner_sha256'), 'RUNNER_RECEIPT_MISMATCH')
    helper = load_helper()
    need(databases(helper) == value.get('databases'), 'DATABASE_CONTAINER_CHANGED')
    helper.subprocess = ExistingDatabaseProcess(helper, value['databases'])
    # 기존 도우미의 잠금·복구 표시·컨테이너 감독·종료 처리는 그대로 실행합니다.
    helper.main(helper_arguments(action, descriptors))


def fresh_preflight(descriptors, runner, receipt):
    started = now()
    process = subprocess.Popen(['/usr/bin/python3','-B',str(runner), '--checked-helper', 'preflight',
        str(receipt), ','.join(map(str, descriptors))],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, pass_fds=descriptors)
    try:
        output, _ = process.communicate(timeout=600)
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.communicate(timeout=300)
            except subprocess.TimeoutExpired: process.kill(); process.communicate()
    paths = re.findall(r'^실행 기록: (/var/lib/sessionquant/live/reports/preflight-[^/\s]+\.log)$', output, re.M)
    need(process.returncode == 0 and len(paths) == 1, 'FRESH_PREFLIGHT_FAILED')
    report_path = Path(paths[0]); private(report_path)
    need(report_path.stat().st_size <= 1048576 and report_path.stat().st_mtime >= started.timestamp(), 'REPORT_NOT_FRESH_OR_TOO_LARGE')
    text = report_path.read_text(); found = re.search(r'\{\s*"mode"\s*:\s*"live_strategy_preflight"', text)
    need(found is not None, 'PREFLIGHT_JSON_MISSING')
    report, _ = json.JSONDecoder().raw_decode(text[found.start():])
    validate_report(report)
    print('새 사전 검사 통과. 자격 확인 시각과 설정은 그대로 유지합니다.', flush=True)
    return report, str(report_path)

def validate_report(report):
    need(type(report.get('account_seq')) is int and report['account_seq'] == ACCOUNT
         and all(report.get(key) is True for key in ('account_verified','reconciled','commission_verified','storage_ready'))
         and report.get('live_orders_enabled') is False and report.get('managed_positions') == {}
         and report.get('buy_blockers') in ([], [EXPIRY]), 'PREFLIGHT_REQUIRES_REVIEW')
    need(0 <= (now()-datetime.fromisoformat(report['checked_at'])).total_seconds() <= 90, 'STALE_PREFLIGHT')

def read_ledger(account):
    namespace = sql("SELECT /*+ MAX_EXECUTION_TIME(5000) */ namespace FROM pq_controls WHERE name='live_strategy_identity_v1' "
        "AND JSON_EXTRACT(payload,'$.account_seq')="+str(account)+' LIMIT 2')
    need(namespace and '\n' not in namespace and len(namespace) <= 512, 'ACCOUNT_NAMESPACE_AMBIGUOUS')
    fields = ('mode','account_seq','version','capital_revision','run_id','running','draining','armed','status','started_at','heartbeat','observed_at','reconciled')
    projection = ["'%s',JSON_EXTRACT(payload,'$.%s')" % (name,name) for name in fields]
    projection += ["'capital_type',JSON_TYPE(JSON_EXTRACT(payload,'$.capital'))"]
    for name in ('positions','orders','exit_intents','cancel_requests','baseline','pending_manual_sells','halt_reasons','entry_blockers'):
        projection += ["'%s_type',JSON_TYPE(JSON_EXTRACT(payload,'$.%s'))" % (name,name),
                       "'%s_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.%s'))" % (name,name)]
    projection += ["'statuses',IF(JSON_LENGTH(JSON_EXTRACT(payload,'$.orders'))<=5000,JSON_EXTRACT(payload,'$.orders.*.status'),NULL)"]
    query = "SELECT /*+ MAX_EXECUTION_TIME(5000) */ name,JSON_OBJECT("+','.join(projection)+") FROM pq_controls WHERE namespace=0x"+namespace.encode().hex()+" AND name IN ('"+"','".join(NAMES)+"') LIMIT 5"
    rows = [row.split('\t',1) for row in sql(query).splitlines()]
    need(len(rows) == 4 and {row[0] for row in rows} == set(NAMES), 'MISSING_LEDGER_ROWS')
    need(sql("SELECT /*+ MAX_EXECUTION_TIME(5000) */ COUNT(*) FROM pq_controls WHERE namespace=0x"+namespace.encode().hex()+
             " AND name IN ('live_capital_sync_v1','live_capital_sync_cash_v1','live_capital_sync_status')") == '0',
         'NEWER_CAPITAL_STATE_PRESENT')
    return {name:json.loads(value) for name,value in rows}

def validate_state_schema(state):
    portfolio = state[NAMES[1]]
    need(type(portfolio.get('version')) is int and portfolio['version'] in (1, 2)
         and portfolio.get('capital_revision') is None and portfolio.get('capital_type') is None,
         'NEWER_PORTFOLIO_STATE_PRESENT')

def validate_ledger(state, account):
    validate_state_schema(state)
    trade, portfolio, broker, adapter = (state[name] for name in NAMES)
    need(all(type(row.get('account_seq')) is int and row['account_seq'] == account for row in (trade,portfolio,broker)), 'LEDGER_ACCOUNT_MISMATCH')
    need(all(row.get('mode') == 'live' for row in (trade,portfolio,adapter)) and trade.get('running') is False, 'TRADE_STATE_NOT_STOPPED')
    # 이 고정 버전은 수동 매도 요청이 없으면 필드 자체를 저장하지 않습니다.
    need((trade.get('pending_manual_sells_type') in (None,'NULL') and trade.get('pending_manual_sells_count') is None) or
         (trade.get('pending_manual_sells_type') == 'ARRAY' and trade.get('pending_manual_sells_count') == 0), 'PENDING_MANUAL_SELLS')
    need(portfolio.get('cancel_requests_type') == 'ARRAY' and portfolio.get('cancel_requests_count') == 0, 'PENDING_CANCELLATIONS')
    for row,key in ((portfolio,'positions'),(portfolio,'exit_intents'),(broker,'baseline'),(adapter,'positions')):
        need(row.get(key+'_type') == 'OBJECT' and row.get(key+'_count') == 0, 'POSITIONS_OR_EXIT_INTENTS')
    for row in (broker,adapter):
        need(row.get('halt_reasons_type') == 'ARRAY' and row.get('halt_reasons_count') == 0, 'RECONCILIATION_BLOCKED')
    need(broker.get('entry_blockers_type') in (None,'NULL') or
         (broker.get('entry_blockers_type') == 'ARRAY' and broker.get('entry_blockers_count') == 0), 'BROKER_ENTRY_BLOCKED')
    # 사전 검사는 조건부 주문 조회 전에 adapter를 저장할 수 있으므로 최종 buy_blockers는 보고서로 검증합니다.
    need(adapter.get('reconciled') is True, 'ADAPTER_NOT_READY')
    for row,terminal in ((portfolio,{'filled','cancelled','rejected'}),(broker,{'FILLED','CANCELED','REJECTED'})):
        count, statuses = row.get('orders_count'), row.get('statuses')
        statuses = [] if count == 0 and statuses is None else statuses
        need(row.get('orders_type') == 'OBJECT' and type(count) is int and 0 <= count <= 5000
             and isinstance(statuses,list) and len(statuses) == count
             and all(type(value) is str and value in terminal for value in statuses), 'NONTERMINAL_OR_INVALID_ORDERS')
    need(0 <= (now()-datetime.fromisoformat(adapter['observed_at'])).total_seconds() <= 90, 'STALE_RECONCILIATION')

def service(unit=UNIT):
    value = run(['systemctl','show',unit,'--property=LoadState,ActiveState,SubState,MainPID,InvocationID,Transient,Restart,RemainAfterExit'])
    return dict(line.split('=',1) for line in value.splitlines() if '=' in line)

def create_gate(owner, revision):
    save(GATE, {'version':1,'owner':owner,'revision':revision,'created_at':now().isoformat()})
    os.chown(GATE,0,1000); os.chmod(GATE,0o640)
    sync_directory(GATE.parent)

def clear_gate(owner):
    need(json.loads(GATE.read_text()).get('owner') == owner, 'GATE_OWNER_CHANGED')
    GATE.unlink()
    sync_directory(GATE.parent)

def start(image, account, runner, receipt):
    need(image == IMAGE and account == ACCOUNT, 'RUNTIME_ARGUMENT_MISMATCH')
    run(['systemd-run','--quiet','--collect','--unit='+UNIT,'--property=Type=exec','--property=Restart=no',
        '--property=KillMode=mixed','--property=TimeoutStopSec=240','/usr/bin/python3','-B',str(runner),
        '--checked-helper', 'run', str(receipt)])

def verify_started(image, account, prior_trade, prior_marker, config, started):
    unit = service()
    need(unit.get('ActiveState') == 'active' and int(unit.get('MainPID','0')) > 0
         and unit.get('InvocationID') and unit.get('Transient') == 'yes' and unit.get('Restart') == 'no'
         and unit.get('RemainAfterExit') == 'no', 'MANAGED_SERVICE_NOT_READY')
    container = json.loads(run(DOCKER+['inspect',NAME]))[0]
    command = container['Config']['Cmd']; owner = (container['Config'].get('Labels') or {}).get('sessionquant.manual_run')
    need(container['State']['Running'] is True and container['Image'] == image
         and command == ['python','-m','sessionquant','live-strategy','--config','/app/live-config/strategy.yaml',
                         '--execute','--acknowledge-live-orders','--confirm-account-seq',str(account),'--port','8503']
         and isinstance(owner,str) and re.fullmatch('[0-9a-f]{32}',owner) and owner != prior_marker['run_id'], 'RUNTIME_IDENTITY_MISMATCH')
    marker = json.loads((ETC/'live-recovery-required').read_text())
    need(marker.get('run_id') == owner and marker.get('image_id') == image, 'NEW_RECOVERY_MARKER_MISMATCH')
    info = json.loads(run(DOCKER+['exec',NAME,'python','-B','-c',
        'import json; from sessionquant.build_info import read_build_info; print(json.dumps(read_build_info()))']))
    need(info.get('revision') == REV and info.get('source') == 'reviewed_archive' and configuration() == config, 'VERSION_OR_CONFIGURATION_CHANGED')
    applied = dict(item.split('=',1) for item in container['Config']['Env'] if '=' in item)
    saved = dict(line.split('=',1) for line in config['live.env'].decode().splitlines() if line.strip() and not line.lstrip().startswith('#'))
    need(all(applied.get(key) == value for key,value in saved.items()), 'APPLIED_ENVIRONMENT_MISMATCH')
    with urlopen('http://127.0.0.1:8503/_stcore/health',timeout=3) as response:
        need(response.status == 200 and response.read(16).strip() == b'ok', 'DASHBOARD_NOT_READY')
    state = read_ledger(account); validate_ledger(state,account); trade = state[NAMES[0]]
    need(state[NAMES[3]].get('entry_blockers_type') == 'ARRAY'
         and state[NAMES[3]].get('entry_blockers_count') == 0, 'NEW_ADAPTER_BLOCKED')
    need(isinstance(trade.get('run_id'),str) and trade['run_id'] != prior_trade.get('run_id')
         and trade.get('status') in ('WAITING','WARMING') and trade.get('draining') is False
         and trade.get('armed') is True and datetime.fromisoformat(trade['started_at']) >= started
         and 0 <= (now()-datetime.fromisoformat(trade['heartbeat'])).total_seconds() <= 90, 'NEW_SESSION_NOT_WAITING')

def stopped_runtime():
    need(service().get('LoadState') == 'not-found', 'PREVIOUS_SERVICE_EXISTS')
    for unit in ('sessionquant-live-cd.timer', 'sessionquant-live-cd.service'):
        value = service(unit)
        need(value.get('ActiveState') == 'inactive' and value.get('SubState') == 'dead', 'CD_MUST_BE_STOPPED')
    need(not any((ETC/name).exists() or (ETC/name).is_symlink() for name in
        ('maintenance', 'storage-blocked', 'projection-preparation-blocked', 'live/cd-maintenance.json')), 'MAINTENANCE_PRESENT')
    attempt = Path('/var/lib/sessionquant/live-cd/attempt.json')
    need(not attempt.exists() and not attempt.is_symlink(), 'DEPLOY_ATTEMPT_PRESENT')
    need(not run(DOCKER+['ps','-a','--filter','name=^/sessionquant-live-manual$','--format','{{.ID}}']), 'PREVIOUS_LIVE_CONTAINER_EXISTS')
    need(set(run(DOCKER+['ps','--format','{{.Names}}']).splitlines()) == {LIVE,'sessionquant-db-1'}, 'UNEXPECTED_RUNNING_CONTAINER')

def databases(helper):
    inspected = json.loads(run(DOCKER+['inspect',LIVE,'sessionquant-db-1']))
    need(len(inspected) == 2, 'DATABASE_IDENTITY_MISMATCH')
    for db in inspected:
        need(db['State']['Running'] is True and db['State'].get('Health',{}).get('Status') == 'healthy', 'DATABASE_NOT_HEALTHY')
    db = inspected[0]; labels = db['Config'].get('Labels') or {}
    mysql_image = run(DOCKER+['image','inspect','mysql:8.4','--format','{{.Id}}'])
    # Compose의 과거 이미지 표시는 현재 실행 이미지와 다를 수 있습니다.
    # 복구에서는 compose up을 실행하지 않으며 실제 이미지와 컨테이너를 검사합니다.
    need(re.fullmatch(r'sha256:[0-9a-f]{64}', mysql_image) and db.get('Image') == mysql_image,
         'DATABASE_IMAGE_WOULD_CHANGE')
    need(db.get('Name') == '/'+LIVE and db['Config']['Image'] == 'mysql:8.4'
         and labels.get('com.docker.compose.project') == 'sessionquant-live'
         and labels.get('com.docker.compose.service') == 'live-db'
         and any(m.get('Type') == 'bind' and m.get('Source') == '/var/lib/sessionquant/live/mysql'
                 and m.get('Destination') == '/var/lib/mysql' and m.get('RW') is True for m in db['Mounts']), 'DATABASE_IDENTITY_MISMATCH')
    compose = helper.compose_command(ROOT)
    env, image = helper.image_environment(IMAGE)
    need(image == IMAGE, 'IMAGE_ID_MISMATCH')
    expected = run(compose+['config','--hash','live-db'], env=env).split()
    need(expected == ['live-db', labels.get('com.docker.compose.config-hash')], 'DATABASE_WOULD_BE_RECREATED')
    return {row['Name']: {'id': row['Id'], 'image': row['Image'], 'started_at': row['State']['StartedAt']}
            for row in inspected}

def image_and_handoff():
    need(run(DOCKER+['image','inspect',IMAGE,'--format','{{.Id}}']) == IMAGE, 'IMAGE_ID_MISMATCH')
    info = json.loads(run(DOCKER+['run','--rm','--network','none','--read-only','--entrypoint','python',IMAGE,'-B','-c',
        'import json; from sessionquant.build_info import read_build_info; print(json.dumps(read_build_info()))']))
    need(info.get('revision') == REV and info.get('source') == 'reviewed_archive', 'IMAGE_REVISION_MISMATCH')
    legacy = Path('/opt/sessionquant/deploy/gcp/lifecycle_lock.sh'); metadata = legacy.lstat()
    need(legacy.resolve() == legacy and stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0
         and not metadata.st_mode & 0o022 and hashlib.sha256(legacy.read_bytes()).hexdigest() == HANDOFF_SHA,
         'PAPER_HANDOFF_GUARD_MISSING')

def fresh_backup(helper):
    destination = DATA/'backups'
    before = set(destination.glob('*.sql.gz'))
    helper.backup(helper.compose_command(ROOT), {**os.environ, 'SQ_LIVE_IMAGE':IMAGE}, IMAGE, data=DATA)
    created = set(destination.glob('*.sql.gz')) - before
    need(len(created) == 1, 'BACKUP_RECEIPT_MISSING')
    path = created.pop(); manifest_path = Path(str(path)+'.json')
    private(path); private(manifest_path)
    manifest = json.loads(manifest_path.read_text())
    need(manifest.get('status') == 'LOCAL_ONLY' and manifest.get('image_id') == IMAGE
         and manifest.get('database') == 'sessionquant_live' and manifest.get('archive') == path.name
         and 0 < manifest.get('bytes',0) == path.stat().st_size <= 4*1024**3, 'BACKUP_MANIFEST_MISMATCH')
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1048576), b''): digest.update(chunk)
    need(digest.hexdigest() == manifest.get('sha256'), 'BACKUP_DIGEST_MISMATCH')
    total = 0
    with gzip.open(path, 'rb') as source:
        for chunk in iter(lambda: source.read(1048576), b''):
            total += len(chunk); need(total <= 16*1024**3, 'BACKUP_EXPANDED_LIMIT')
    need(total > 0, 'EMPTY_BACKUP')
    return str(path)

def launch(helper):
    owner = uuid4().hex
    with locks(('live-cd','cd')):
        with locks(('lifecycle','update','stop','backup','live-manual')) as descriptors:
            print('[기존 버전·설정·중지 상태·DB 확인]',flush=True)
            stopped_runtime(); config = configuration(); helper.validate_environment(ETC)
            image_and_handoff(); db_ids = databases(helper)
            old_marker = ETC/'live-recovery-required'; private(old_marker)
            need(old_marker.stat().st_size <= 65536, 'INVALID_RECOVERY_MARKER')
            original_marker = old_marker.read_bytes(); marker = json.loads(original_marker)
            need(marker.get('status') == 'REVIEW_REQUIRED' and marker.get('image_id') == IMAGE
                 and re.fullmatch('[0-9a-f]{32}',marker.get('run_id','')), 'OLD_MARKER_IDENTITY_MISMATCH')
            validate_state_schema(read_ledger(ACCOUNT))
            archive = DATA/'recovery'/('restart-20261208-'+owner)
            archive.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
            private_directory(archive.parent)
            archive.mkdir(mode=0o700)
            runner, receipt = prepare_checked_runner(archive, db_ids)
            print('[중지 상태의 DB 새 로컬 백업·무결성 확인]',flush=True)
            backup_path = fresh_backup(helper)
            print('[새 주문 없는 사전 검사]',flush=True)
            report, report_path = fresh_preflight(descriptors, runner, receipt)
            stopped_runtime(); validate_report(report)
            need(configuration() == config and old_marker.read_bytes() == original_marker, 'CONFIGURATION_OR_MARKER_CHANGED')
            need(databases(helper) == db_ids, 'DATABASE_CONTAINER_CHANGED')
            state = read_ledger(ACCOUNT); validate_ledger(state,ACCOUNT)
            save(archive/'review.json',{'revision':REV,'image':IMAGE,'preflight_report':report_path,'backup':backup_path,
                                     'owner':owner,'checked_at':now().isoformat()})
            create_gate(owner,REV)
            old_marker.replace(archive/'live-recovery-required')
            sync_directory(archive); sync_directory(ETC)
        # 기존 CD와 같은 인계: 게이트가 다른 기동·신규 매수를 막은 상태에서 자식이 잠금을 얻습니다.
        print('[기존 검증 버전의 관리 서비스를 매매 대기로 시작]',flush=True); started = now()
        start(IMAGE,ACCOUNT,runner,receipt)
        deadline = time.monotonic()+180
        while True:
            try:
                verify_started(IMAGE,ACCOUNT,state[NAMES[0]],marker,config,started)
                need(databases(helper) == db_ids, 'DATABASE_CONTAINER_CHANGED')
                break
            except (ValueError,TypeError,OSError,KeyError,subprocess.SubprocessError):
                if time.monotonic() >= deadline: raise ValueError('START_VERIFICATION_FAILED') from None
                time.sleep(3)
        save(archive/'verified.json',{'verified_at':now().isoformat(),'revision':REV,'trading_running':False})
        clear_gate(owner)
        print('관리 화면 복구 완료: 같은 계좌·기존 버전·새 실행·매매 시작 대기를 확인했습니다.',flush=True)
        if report['buy_blockers'] == [EXPIRY]:
            print('신규 매수 차단 유지: '+EXPIRY,flush=True)
        print('주문 자격 설정은 그대로이며 매매 시작은 요청하지 않았습니다. 이전 복구 증거:',archive,flush=True)

def main():
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER'); os.umask(0o077)
    def interrupted(signum, frame): raise KeyboardInterrupt
    for signum in (signal.SIGTERM,signal.SIGHUP): signal.signal(signum,interrupted)
    if len(sys.argv) in (4, 5) and sys.argv[1] == '--checked-helper':
        action = sys.argv[2]
        need((action == 'preflight' and len(sys.argv) == 5) or (action == 'run' and len(sys.argv) == 4),
             'INVALID_HELPER_ARGUMENTS')
        descriptors = tuple(map(int, sys.argv[4].split(','))) if action == 'preflight' else None
        checked_helper(action, sys.argv[3], descriptors)
        return
    need(len(sys.argv) == 1, 'UNEXPECTED_ARGUMENTS')
    launch(load_helper())

if __name__ == '__main__':
    try: main()
    except (Exception,KeyboardInterrupt) as error:
        print('관리 화면 복구 중단:',str(error) if type(error) is ValueError else type(error).__name__,file=sys.stderr)
        print('생성한 인계 게이트와 보존한 증거를 임의로 지우지 마세요. 매매 시작은 요청하지 않았습니다.',file=sys.stderr)
        raise SystemExit(1) from None
