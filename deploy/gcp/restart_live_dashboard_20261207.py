#!/usr/bin/env python3
"""2026-12-07 복구: 검증한 기존 버전의 관리 화면을 매매 시작 대기 상태로 재개합니다."""
import argparse, fcntl, hashlib, importlib.util, json, os, re, signal, stat, subprocess, sys, time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen
from uuid import uuid4

HELPER_SHA = 'e8e85b7ce976e2b7d34903daec1e687c7d232f8f1ea0b0560fb41f8c1f76f763'
ETC = Path('/etc/sessionquant')
GATE = ETC/'live/cd-maintenance.json'
UNIT = 'sessionquant-live-controller.service'
NAME = 'sessionquant-live-manual'
NAMES = ('trade_control_state','live_portfolio_v1','fractional_strategy_v1','live_adapter_status')
EXPIRY = '계좌별 소수점 주문 자격은 같은 미국 날짜에 확인한 24시간 이내 근거가 필요함'

def need(condition, code):
    if not condition: raise ValueError(code)

def now(): return datetime.now(timezone.utc)

def private(path):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077, 'UNSAFE_PRIVATE_FILE')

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
        for name in names:
            fd = os.open('/run/sessionquant-'+name+'.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            info = os.fstat(fd); need(info.st_uid == 0 and stat.S_ISREG(info.st_mode), 'UNSAFE_LOCK')
            fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield

def load_helper(path):
    private(path)
    need(hashlib.sha256(path.read_bytes()).hexdigest() == HELPER_SHA, 'PREFLIGHT_HELPER_CHANGED')
    spec = importlib.util.spec_from_file_location('checked_preflight', path)
    if spec is None:
        from importlib.machinery import SourceFileLoader
        spec = importlib.util.spec_from_loader('checked_preflight', SourceFileLoader('checked_preflight', str(path)))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module

def configuration():
    result = {}
    for name in ('live.env','live-db.env','live/strategy.yaml'):
        path = ETC/name; info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022 and info.st_size <= 65536, 'UNSAFE_CONFIGURATION')
        result[name] = path.read_bytes()
    return result

def fresh_preflight(helper, path):
    # 별도 검사 도우미가 잠금을 획득하므로 부모의 잠금 전에 실행합니다.
    process = subprocess.Popen(['/usr/bin/python3','-B',str(path)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        output, _ = process.communicate(timeout=600)
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.communicate(timeout=300)
            except subprocess.TimeoutExpired: process.kill(); process.communicate()
    paths = re.findall(r'^실행 기록: (/var/lib/sessionquant/live/reports/preflight-[^/\s]+\.log)$', output, re.M)
    need(process.returncode == 0 and len(paths) == 1, 'FRESH_PREFLIGHT_FAILED')
    report_path = Path(paths[0]); private(report_path); need(report_path.stat().st_size <= 1048576, 'REPORT_TOO_LARGE')
    text = report_path.read_text(); found = re.search(r'\{\s*"mode"\s*:\s*"live_strategy_preflight"', text)
    need(found is not None, 'PREFLIGHT_JSON_MISSING')
    report, _ = json.JSONDecoder().raw_decode(text[found.start():])
    validate_report(report)
    print('새 사전 검사 통과. 자격 확인 시각과 설정은 그대로 유지합니다.', flush=True)
    return report, str(report_path)

def validate_report(report):
    need(type(report.get('account_seq')) is int and report['account_seq'] > 0
         and all(report.get(key) is True for key in ('account_verified','reconciled','commission_verified','storage_ready'))
         and report.get('live_orders_enabled') is False and report.get('managed_positions') == {}
         and report.get('buy_blockers') in ([], [EXPIRY]), 'PREFLIGHT_REQUIRES_REVIEW')
    need(0 <= (now()-datetime.fromisoformat(report['checked_at'])).total_seconds() <= 90, 'STALE_PREFLIGHT')

def read_ledger(p, account):
    namespace = p.sql("SELECT /*+ MAX_EXECUTION_TIME(5000) */ namespace FROM pq_controls WHERE name='live_strategy_identity_v1' "
        "AND JSON_EXTRACT(payload,'$.account_seq')="+str(account)+' LIMIT 2')
    need(namespace and '\n' not in namespace and len(namespace) <= 512, 'ACCOUNT_NAMESPACE_AMBIGUOUS')
    fields = ('mode','account_seq','run_id','running','draining','armed','status','started_at','heartbeat','observed_at','reconciled')
    projection = ["'%s',JSON_EXTRACT(payload,'$.%s')" % (name,name) for name in fields]
    for name in ('positions','orders','exit_intents','cancel_requests','baseline','pending_manual_sells','halt_reasons','entry_blockers'):
        projection += ["'%s_type',JSON_TYPE(JSON_EXTRACT(payload,'$.%s'))" % (name,name),
                       "'%s_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.%s'))" % (name,name)]
    projection += ["'statuses',IF(JSON_LENGTH(JSON_EXTRACT(payload,'$.orders'))<=5000,JSON_EXTRACT(payload,'$.orders.*.status'),NULL)"]
    query = "SELECT /*+ MAX_EXECUTION_TIME(5000) */ name,JSON_OBJECT("+','.join(projection)+") FROM pq_controls WHERE namespace=0x"+namespace.encode().hex()+" AND name IN ('"+"','".join(NAMES)+"') LIMIT 5"
    rows = [row.split('\t',1) for row in p.sql(query).splitlines()]
    need(len(rows) == 4 and {row[0] for row in rows} == set(NAMES), 'MISSING_LEDGER_ROWS')
    return {name:json.loads(value) for name,value in rows}

def validate_ledger(state, account):
    trade, portfolio, broker, adapter = (state[name] for name in NAMES)
    need(all(type(row.get('account_seq')) is int and row['account_seq'] == account for row in (trade,portfolio,broker)), 'LEDGER_ACCOUNT_MISMATCH')
    need(all(row.get('mode') == 'live' for row in (trade,portfolio,adapter)) and trade.get('running') is False, 'TRADE_STATE_NOT_STOPPED')
    need(trade.get('pending_manual_sells_type') in (None,'NULL') or
         (trade.get('pending_manual_sells_type') in ('ARRAY','OBJECT') and trade.get('pending_manual_sells_count') == 0), 'PENDING_MANUAL_SELLS')
    need(portfolio.get('cancel_requests_type') == 'ARRAY' and portfolio.get('cancel_requests_count') == 0, 'PENDING_CANCELLATIONS')
    for row,key in ((portfolio,'positions'),(portfolio,'exit_intents'),(broker,'baseline'),(adapter,'positions')):
        need(row.get(key+'_type') == 'OBJECT' and row.get(key+'_count') == 0, 'POSITIONS_OR_EXIT_INTENTS')
    for row in (broker,adapter):
        need(row.get('halt_reasons_type') == 'ARRAY' and row.get('halt_reasons_count') == 0, 'RECONCILIATION_BLOCKED')
    need(broker.get('entry_blockers_type') in (None,'NULL') or
         (broker.get('entry_blockers_type') == 'ARRAY' and broker.get('entry_blockers_count') == 0), 'BROKER_ENTRY_BLOCKED')
    need(adapter.get('reconciled') is True and adapter.get('entry_blockers_type') == 'ARRAY'
         and adapter.get('entry_blockers_count') == 0, 'ADAPTER_NOT_READY')
    for row,terminal in ((portfolio,{'filled','cancelled','rejected'}),(broker,{'FILLED','CANCELED','REJECTED'})):
        count, statuses = row.get('orders_count'), row.get('statuses')
        statuses = [] if count == 0 and statuses is None else statuses
        need(row.get('orders_type') == 'OBJECT' and type(count) is int and 0 <= count <= 5000
             and isinstance(statuses,list) and len(statuses) == count
             and all(type(value) is str and value in terminal for value in statuses), 'NONTERMINAL_OR_INVALID_ORDERS')
    need(0 <= (now()-datetime.fromisoformat(adapter['observed_at'])).total_seconds() <= 90, 'STALE_RECONCILIATION')

def service(p):
    value = p.run(['systemctl','show',UNIT,'--property=LoadState,ActiveState,MainPID,InvocationID,Transient,Restart,RemainAfterExit'])
    return dict(line.split('=',1) for line in value.splitlines() if '=' in line)

def create_gate(owner, revision):
    save(GATE, {'version':1,'owner':owner,'revision':revision,'created_at':now().isoformat()})
    os.chown(GATE,0,1000); os.chmod(GATE,0o640)
    sync_directory(GATE.parent)

def clear_gate(owner):
    need(json.loads(GATE.read_text()).get('owner') == owner, 'GATE_OWNER_CHANGED')
    GATE.unlink()
    sync_directory(GATE.parent)

def start(p, image, account):
    p.run(['systemd-run','--quiet','--collect','--unit='+UNIT,'--property=Type=exec','--property=Restart=no',
        '--property=KillMode=mixed','--property=TimeoutStopSec=240','/usr/bin/python3','-B',str(p.ROOT/'deploy/gcp/live_strategy.py'),
        'run','--deployment-root',str(p.ROOT),'--image',image,'--execute','--acknowledge-live-orders','--confirm-account-seq',str(account)])

def verify_started(p, image, account, prior_trade, prior_marker, config, started):
    unit = service(p)
    need(unit.get('ActiveState') == 'active' and int(unit.get('MainPID','0')) > 0
         and unit.get('InvocationID') and unit.get('Transient') == 'yes' and unit.get('Restart') == 'no'
         and unit.get('RemainAfterExit') == 'no', 'MANAGED_SERVICE_NOT_READY')
    container = json.loads(p.run(p.DOCKER+['inspect',NAME]))[0]
    command = container['Config']['Cmd']; owner = (container['Config'].get('Labels') or {}).get('sessionquant.manual_run')
    need(container['State']['Running'] is True and container['Image'] == image
         and command == ['python','-m','sessionquant','live-strategy','--config','/app/live-config/strategy.yaml',
                         '--execute','--acknowledge-live-orders','--confirm-account-seq',str(account),'--port','8503']
         and isinstance(owner,str) and re.fullmatch('[0-9a-f]{32}',owner) and owner != prior_marker['run_id'], 'RUNTIME_IDENTITY_MISMATCH')
    marker = json.loads((ETC/'live-recovery-required').read_text())
    need(marker.get('run_id') == owner and marker.get('image_id') == image, 'NEW_RECOVERY_MARKER_MISMATCH')
    info = json.loads(p.run(p.DOCKER+['exec',NAME,'python','-B','-c',
        'import json; from sessionquant.build_info import read_build_info; print(json.dumps(read_build_info()))']))
    need(info.get('revision') == p.REV and info.get('source') == 'reviewed_archive' and configuration() == config, 'VERSION_OR_CONFIGURATION_CHANGED')
    applied = dict(item.split('=',1) for item in container['Config']['Env'] if '=' in item)
    saved = dict(line.split('=',1) for line in config['live.env'].decode().splitlines() if line.strip() and not line.lstrip().startswith('#'))
    need(all(applied.get(key) == value for key,value in saved.items()), 'APPLIED_ENVIRONMENT_MISMATCH')
    with urlopen('http://127.0.0.1:8503/_stcore/health',timeout=3) as response:
        need(response.status == 200 and response.read(16).strip() == b'ok', 'DASHBOARD_NOT_READY')
    state = read_ledger(p,account); validate_ledger(state,account); trade = state[NAMES[0]]
    need(isinstance(trade.get('run_id'),str) and trade['run_id'] != prior_trade.get('run_id')
         and trade.get('status') in ('WAITING','WARMING') and trade.get('draining') is False
         and trade.get('armed') is True and datetime.fromisoformat(trade['started_at']) >= started
         and 0 <= (now()-datetime.fromisoformat(trade['heartbeat'])).total_seconds() <= 90, 'NEW_SESSION_NOT_WAITING')

def launch(p, helper_path):
    config = configuration()
    print('[새 주문 없는 사전 검사]',flush=True); report, report_path = fresh_preflight(p,helper_path)
    owner = uuid4().hex; archive = None
    with locks(('live-cd','cd')):
        with locks(('lifecycle','update','stop','backup','live-manual')):
            validate_report(report); need(configuration() == config, 'CONFIGURATION_CHANGED')
            need(service(p).get('LoadState') == 'not-found' and not GATE.exists(), 'PREVIOUS_SERVICE_OR_GATE_EXISTS')
            need(set(p.run(p.DOCKER+['ps','--format','{{.Names}}']).splitlines()) == {p.LIVE,'sessionquant-db-1'}, 'UNEXPECTED_RUNNING_CONTAINER')
            legacy = Path('/opt/sessionquant/deploy/gcp/lifecycle_lock.sh'); info = legacy.lstat()
            need(info.st_uid == 0 and not info.st_mode & 0o022 and '/etc/sessionquant/live/cd-maintenance.json' in legacy.read_text(), 'PAPER_HANDOFF_GUARD_MISSING')
            state = read_ledger(p,report['account_seq']); validate_ledger(state,report['account_seq'])
            image = p.run(p.DOCKER+['image','inspect','sessionquant:live-'+p.REV,'--format','{{.Id}}'])
            old_marker = ETC/'live-recovery-required'; private(old_marker); private(ETC/'storage-blocked')
            marker = json.loads(old_marker.read_text()); need(marker.get('image_id') == image and re.fullmatch('[0-9a-f]{32}',marker.get('run_id','')), 'OLD_MARKER_IDENTITY_MISMATCH')
            archive = Path('/var/lib/sessionquant/live/recovery')/('restart-20261207-'+owner)
            archive.mkdir(parents=True,mode=0o700); os.chmod(archive.parent,0o700)
            save(archive/'review.json',{'revision':p.REV,'image':image,'preflight_report':report_path,'owner':owner,'checked_at':now().isoformat()})
            create_gate(owner,p.REV)
            (ETC/'storage-blocked').replace(archive/'storage-blocked')
            old_marker.replace(archive/'live-recovery-required')
            sync_directory(archive); sync_directory(ETC)
        # 기존 CD와 같은 인계: 게이트가 다른 기동·신규 매수를 막은 상태에서 자식이 잠금을 얻습니다.
        print('[기존 검증 버전의 관리 서비스를 매매 대기로 시작]',flush=True); started = now()
        start(p,image,report['account_seq'])
        deadline = time.monotonic()+180
        while True:
            try:
                verify_started(p,image,report['account_seq'],state[NAMES[0]],marker,config,started)
                break
            except (ValueError,TypeError,OSError,KeyError,subprocess.SubprocessError):
                if time.monotonic() >= deadline: raise ValueError('START_VERIFICATION_FAILED') from None
                time.sleep(3)
        save(archive/'verified.json',{'verified_at':now().isoformat(),'revision':p.REV,'trading_running':False})
        clear_gate(owner)
        print('관리 화면 복구 완료: 같은 계좌·기존 버전·새 실행·매매 시작 대기를 확인했습니다.',flush=True)
        print('주문 자격 설정은 그대로이며 매매 시작은 요청하지 않았습니다. 이전 복구 증거:',archive,flush=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__); parser.add_argument('--preflight-helper',type=Path,required=True); args = parser.parse_args()
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER'); os.umask(0o077)
    def interrupted(signum, frame): raise KeyboardInterrupt
    for signum in (signal.SIGTERM,signal.SIGHUP): signal.signal(signum,interrupted)
    launch(load_helper(args.preflight_helper),args.preflight_helper)

if __name__ == '__main__':
    try: main()
    except (Exception,KeyboardInterrupt) as error:
        print('관리 화면 복구 중단:',str(error) if type(error) is ValueError else type(error).__name__,file=sys.stderr)
        print('생성한 인계 게이트와 보존한 증거를 임의로 지우지 마세요. 매매 시작은 요청하지 않았습니다.',file=sys.stderr)
        raise SystemExit(1) from None
