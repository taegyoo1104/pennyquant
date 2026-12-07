#!/usr/bin/env python3
"""검증한 백업·기존 DB를 유지하며 로그 정책 적용과 주문 없는 사전 검사만 수행합니다."""
import fcntl, gzip, hashlib, json, os, re, shutil, signal, stat, subprocess, sys, tempfile
from contextlib import ExitStack
from pathlib import Path

REV = '5e974a793e31f24ac5f78f42c178b99038579abc'
ROOT = Path('/var/lib/sessionquant/live-cd/releases') / REV
ETC = Path('/etc/sessionquant')
BACKUP = Path('/var/lib/sessionquant/live/backups/live-20261207T131152Z-recovery-a1e9f8ce361c41b1bc8e74e4af8ce91a.sql.gz')
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
LIVE = 'sessionquant-live-live-db-1'
LOCKS = ('live-cd', 'cd', 'lifecycle', 'update', 'stop', 'backup', 'live-manual')
HASHES = {'live_strategy.py': '960717989ca6bf7769e8ca7d66c143760f8218a9d7cfbdc6fda95f35fc70dfbb',
          'compose.live.yaml': '091ee0445f7e52d8e4e99eea3e9e1a845d5a086e00b1886b27e7d0e2c11b2a07',
          'compose.yaml': '2b713431b7e9060b22d08c9fcfda7d9d1364603a326c3f8d2abe8bad41dd1d28'}

def need(condition, code):
    if not condition: raise ValueError(code)

def run(args, **kw):
    result = subprocess.run(args, text=True, capture_output=True, timeout=kw.pop('timeout', 30), **kw)
    need(result.returncode == 0, 'COMMAND_FAILED')
    return result.stdout.strip()

def owned(path, private=False):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & (0o077 if private else 0o022), 'UNSAFE_FILE')
    return info

def sql(query):
    return run(DOCKER + ['exec', '-i', LIVE, 'sh', '-c',
        'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -u root -N -B --database=sessionquant_live'], input=query+'\n')

def check_backup():
    owned(BACKUP, True); owned(Path(str(BACKUP)+'.json'), True)
    manifest = json.loads(Path(str(BACKUP)+'.json').read_text())
    digest = hashlib.sha256()
    with BACKUP.open('rb') as source:
        for chunk in iter(lambda: source.read(1048576), b''): digest.update(chunk)
    need(manifest.get('status') == 'REMOTE_VERIFIED' and manifest.get('database') == 'sessionquant_live'
         and manifest.get('archive') == BACKUP.name and manifest.get('bytes') == BACKUP.stat().st_size
         and manifest.get('sha256') == digest.hexdigest()
         and manifest.get('gcs', {}).get('bytes') == manifest['bytes']
         and bool(manifest.get('gcs', {}).get('generation')) and bool(manifest.get('remote_manifest')), 'BACKUP_NOT_VERIFIED')
    with gzip.open(BACKUP, 'rb') as source:
        total = 0
        while chunk := source.read(1048576):
            total += len(chunk); need(total <= 16*1024**3, 'BACKUP_UNCOMPRESSED_SIZE_LIMIT')

def apply_policy():
    expected = 'sessionquant_live\t/var/lib/mysql/\t1\tOFF\tROW\t1\t1\t1\t1'
    need(sql('SELECT DATABASE(),@@datadir,@@log_bin,@@gtid_mode,@@binlog_format,'
             '@@binlog_expire_logs_auto_purge,@@persisted_globals_load,@@sync_binlog,@@innodb_flush_log_at_trx_commit') == expected,
         'DATABASE_POLICY_PRECONDITION_FAILED')
    need(sql('SHOW REPLICA STATUS') == '' and sql('SHOW REPLICAS') == ''
         and sql('SELECT COUNT(*) FROM mysql.slave_master_info') == '0'
         and sql("SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE COMMAND LIKE 'Binlog Dump%'") == '0', 'REPLICATION_PRESENT')
    sql('SET PERSIST binlog_transaction_compression=ON; SET PERSIST binlog_expire_logs_seconds=86400;')
    need(sql('SELECT @@SESSION.binlog_transaction_compression,@@GLOBAL.binlog_transaction_compression,'
             '@@GLOBAL.binlog_expire_logs_seconds,@@GLOBAL.sync_binlog,@@GLOBAL.innodb_flush_log_at_trx_commit') == '1\t1\t86400\t1\t1',
         'DATABASE_POLICY_VERIFICATION_FAILED')

def preflight(image, descriptors):
    process = subprocess.Popen(['/usr/bin/python3', '-B', str(ROOT/'deploy/gcp/live_strategy.py'), 'preflight',
        '--deployment-root', str(ROOT), '--image', image, '--lock-fds', ','.join(map(str, descriptors))],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, pass_fds=tuple(descriptors))
    try:
        stdout, _ = process.communicate(timeout=240)
        for path in re.findall(r'^실행 기록: (/var/lib/sessionquant/live/reports/preflight-[^/\s]+\.log)$', stdout, re.M):
            print('실행 기록:', path, flush=True)
        need(process.returncode == 0, 'PREFLIGHT_FAILED')
        return stdout
    finally:
        if process.poll() is None:
            process.terminate()
            try: process.communicate(timeout=270)
            except subprocess.TimeoutExpired: process.kill(); process.communicate()

def summarize(output, account):
    paths = re.findall(r'^실행 기록: (/var/lib/sessionquant/live/reports/preflight-[^/\s]+\.log)$', output, re.M)
    need(len(paths) == 1, 'PREFLIGHT_REPORT_MISSING')
    report_path = Path(paths[0]); need(owned(report_path, True).st_size <= 1048576, 'REPORT_TOO_LARGE')
    raw = report_path.read_text(); match = re.search(r'\{\s*"mode"\s*:\s*"live_strategy_preflight"', raw)
    need(match is not None, 'PREFLIGHT_JSON_MISSING')
    report, _ = json.JSONDecoder().raw_decode(raw[match.start():])
    need(isinstance(report.get('managed_positions'), dict) and isinstance(report.get('buy_blockers'), list)
         and type(report.get('live_orders_enabled')) is bool, 'INVALID_PREFLIGHT_REPORT')
    labels = set()
    for value in report['buy_blockers']:
        need(isinstance(value, str), 'INVALID_BLOCKER')
        labels.add('수수료' if '수수료' in value else '저장 공간' if '저장' in value else
                   '계좌·대사' if any(word in value for word in ('잔고','대사','보유','자금')) else '주문 자격·설정 또는 기타')
    result = {key: report.get(key) is True for key in ('account_verified','reconciled','commission_verified','storage_ready')}
    result.update(account_match=type(report.get('account_seq')) is int and report['account_seq'] == account, live_orders_enabled=report.get('live_orders_enabled'),
                  managed_positions_count=len(report['managed_positions']), buy_blocker_labels=sorted(labels))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    need(all(result[key] for key in ('account_verified','reconciled','commission_verified','storage_ready','account_match'))
         and result['live_orders_enabled'] is False and result['managed_positions_count'] == 0, 'PREFLIGHT_REQUIRES_REVIEW')

def main():
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper', 'WRONG_HOST_OR_USER')
    os.umask(0o077)
    def interrupted(signum, frame): raise KeyboardInterrupt
    for signum in (signal.SIGTERM, signal.SIGHUP): signal.signal(signum, interrupted)
    with ExitStack() as stack:
        descriptors = []
        for name in LOCKS:
            fd = os.open('/run/sessionquant-'+name+'.lock', os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd); need(os.fstat(fd).st_uid == 0, 'UNSAFE_LOCK'); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
            if name not in ('live-cd','cd'): descriptors.append(fd)
        print('[고정 소스·DB·이미지 검사]', flush=True)
        need(ROOT.resolve() == ROOT, 'UNSAFE_RELEASE')
        for filename, digest in HASHES.items():
            path = ROOT/'deploy/gcp'/filename; owned(path)
            need(hashlib.sha256(path.read_bytes()).hexdigest() == digest, 'RELEASE_HASH_MISMATCH')
        running = set(run(DOCKER+['ps','--format','{{.Names}}']).splitlines())
        need(LIVE in running and running <= {LIVE,'sessionquant-db-1'}, 'UNEXPECTED_RUNNING_CONTAINER')
        need(not run(DOCKER+['ps','-a','--filter','name=^/sessionquant-live-manual$','--format','{{.ID}}']), 'PREVIOUS_LIVE_CONTAINER_EXISTS')
        db = json.loads(run(DOCKER+['inspect',LIVE]))[0]; labels = db['Config'].get('Labels', {})
        need(db['Config']['Image'] == 'mysql:8.4' and labels.get('com.docker.compose.project') == 'sessionquant-live'
             and labels.get('com.docker.compose.service') == 'live-db'
             and any(m.get('Type') == 'bind' and m.get('Source') == '/var/lib/sessionquant/live/mysql'
                     and m.get('Destination') == '/var/lib/mysql' and m.get('RW') is True for m in db['Mounts']), 'LIVE_DATABASE_IDENTITY_MISMATCH')
        image = run(DOCKER+['image','inspect','sessionquant:live-'+REV,'--format','{{.Id}}'])
        info = json.loads(run(DOCKER+['run','--rm','--network','none','--read-only','--entrypoint','python',image,'-B','-c',
            'import json; from sessionquant.build_info import read_build_info; print(json.dumps(read_build_info()))']))
        need(info.get('revision') == REV and info.get('source') == 'reviewed_archive', 'IMAGE_REVISION_MISMATCH')
        config_hash = run(DOCKER+['compose','--project-name','sessionquant-live','-f',str(ROOT/'deploy/gcp/compose.live.yaml'),
                                 'config','--hash','live-db'], env={**os.environ,'SQ_LIVE_IMAGE': image}).split()
        need(config_hash == ['live-db',labels.get('com.docker.compose.config-hash')], 'DATABASE_WOULD_BE_RECREATED')
        blocked, review = ETC/'storage-blocked', ETC/'live-recovery-required'
        owned(blocked, True); owned(review, True); original_review = review.read_bytes()
        need(not any((ETC/name).exists() for name in ('maintenance','projection-preparation-blocked')), 'OTHER_MAINTENANCE_PRESENT')
        account = sql("SELECT /*+ MAX_EXECUTION_TIME(5000) */ DISTINCT JSON_UNQUOTE(JSON_EXTRACT(payload,'$.account_seq')) FROM pq_controls WHERE name='live_strategy_identity_v1' LIMIT 2")
        need(re.fullmatch('[1-9][0-9]*', account), 'ACCOUNT_IDENTITY_AMBIGUOUS')
        print('[기존 외부·로컬 백업 무결성 검사]', flush=True); check_backup()
        for path in (ROOT, BACKUP.parent, Path('/var/lib/sessionquant/live/mysql')):
            info = os.statvfs(path)
            need(shutil.disk_usage(path).free >= 4*1024**3 and (not info.f_files or info.f_favail/info.f_files >= .05), 'STORAGE_RESERVE_TOO_LOW')
        print('[DB 재시작 없이 로그 압축·24시간 정책 적용 및 확인]', flush=True); apply_policy()
        archive = Path(tempfile.mkdtemp(prefix='.live-preflight-20261207-', dir=ETC)); saved = archive/'storage-blocked'
        blocked.replace(saved)
        try:
            print('[주문 없는 사전 검사]', flush=True)
            summarize(preflight(image, descriptors), int(account))
        finally:
            if blocked.exists(): blocked.replace(archive/'storage-blocked.concurrent')
            saved.replace(blocked)
            need(review.read_bytes() == original_review, 'LIVE_RECOVERY_MARKER_CHANGED')
            need(json.loads(run(DOCKER+['inspect',LIVE]))[0]['Id'] == db['Id'], 'DATABASE_CONTAINER_CHANGED')
            print('storage-blocked를 복원했습니다. 실계좌 복구 표시는 유지하며 매매 런타임은 시작하지 않았습니다.', flush=True)

if __name__ == '__main__':
    try: main()
    except (Exception, KeyboardInterrupt) as error:
        code = str(error) if type(error) is ValueError else type(error).__name__
        print('사전 검사 중단:', code, file=sys.stderr); raise SystemExit(1) from None
