#!/usr/bin/env python3
"""실계좌 MySQL 바이너리 로그를 한 번 정리하는 복구 도구입니다.

tmpfs에 새 논리 백업을 만들고 검증한 뒤, 기존 비공개 GCS 백업 버킷의
업로드 결과까지 확인해야 현재 로그보다 오래된 로그만 정리합니다.
새 백업 이전의 과거 시점 복구 이력은 보존하지 않습니다.
sessionquant-paper에서 root로 실행합니다. 앱 시작·주문 요청은 하지 않습니다.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

MIB = 1024 ** 2
MAX_COMPRESSED = 256 * MIB
MEMORY_RESERVE = 256 * MIB
TMPFS_RESERVE = 64 * MIB
DUMP_TIMEOUT = 600
RAM_ROOT = Path('/dev/shm/sessionquant-binlog-recovery-20261207')
BUCKET_FILE = Path('/etc/sessionquant/backup-bucket')
BACKUPS = Path('/var/lib/sessionquant/live/backups')
LIVE_CONTAINER = 'sessionquant-live-live-db-1'
PAPER_CONTAINER = 'sessionquant-db-1'
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
LOCK_NAMES = ('live-cd', 'cd', 'lifecycle', 'update', 'stop', 'backup', 'live-manual')
MYSQL = 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -u root --batch --raw --skip-column-names --database=sessionquant_live'
BINLOG = re.compile(r'binlog\.[0-9]{6}')
ACTIVE_STAGE = '시작 전'
PURGE_ATTEMPTED = False
PURGE_COMPLETED = False


class RecoveryError(RuntimeError):
    pass


def require(condition, code):
    if not condition:
        raise RecoveryError(code)


def now():
    return datetime.now(timezone.utc).isoformat()


def stage(value):
    global ACTIVE_STAGE
    ACTIVE_STAGE = value
    print('[' + value + ']', flush=True)


def command(args, *, input=None, timeout=30):
    result = subprocess.run(args, input=input, text=True, capture_output=True,
                            timeout=timeout, stdin=subprocess.DEVNULL if input is None else None)
    require(result.returncode == 0, 'COMMAND_FAILED')
    return result.stdout.rstrip('\n')


def private_regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
            'UNSAFE_PRIVATE_FILE')
    return info


def safe_directory(path):
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,
            'UNSAFE_PRIVATE_DIRECTORY')


def atomic_json(path, value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), 0o600)
            json.dump(value, handle, sort_keys=True)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def host_check():
    require(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper',
            'WRONG_HOST_OR_USER')
    os.umask(0o077)


def acquire_locks(stack):
    for name in LOCK_NAMES:
        fd = os.open('/run/sessionquant-' + name + '.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0, 'UNSAFE_LOCK')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RecoveryError('LIFECYCLE_BUSY') from None


def configured_bucket():
    info = BUCKET_FILE.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
            and info.st_size <= 256, 'UNSAFE_BUCKET_CONFIGURATION')
    bucket = BUCKET_FILE.read_text().strip()
    require(re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', bucket), 'INVALID_BUCKET')
    return bucket


def memory_available():
    for line in Path('/proc/meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            return int(line.split()[1]) * 1024
    raise RecoveryError('MEMORY_AVAILABILITY_UNKNOWN')


def check_tmpfs(path):
    # 예상하지 못한 하위 마운트까지 포함해 실제 저장 장치가 tmpfs인지 확인한다.
    candidates = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        left, right = line.split(' - ', 1)
        mount = left.split()[4].replace('\\040', ' ')
        if str(path) == mount or str(path).startswith(mount.rstrip('/') + '/'):
            candidates.append((len(mount), right.split()[0]))
    require(candidates and max(candidates)[1] == 'tmpfs', 'BACKUP_IS_NOT_ON_TMPFS')


def check_resources(path, *, initial=False, pending=0):
    check_tmpfs(path)
    needed = MAX_COMPRESSED if initial else pending
    require(shutil.disk_usage(path).free >= needed + TMPFS_RESERVE, 'TMPFS_RESERVE_TOO_LOW')
    require(memory_available() >= MEMORY_RESERVE + needed, 'MEMORY_RESERVE_TOO_LOW')
    info = os.statvfs(path)
    require(not info.f_files or info.f_favail >= 32, 'TMPFS_INODES_TOO_LOW')


def container_snapshot():
    running = command(DOCKER + ['ps', '--format', '{{.Names}}']).splitlines()
    require(LIVE_CONTAINER in running and set(running) <= {LIVE_CONTAINER, PAPER_CONTAINER},
            'UNEXPECTED_RUNNING_CONTAINER')
    result = {}
    for name in sorted(running):
        value = json.loads(command(DOCKER + ['inspect', name]))[0]
        live = name == LIVE_CONTAINER
        project, service = ('sessionquant-live', 'live-db') if live else ('sessionquant', 'db')
        source = '/var/lib/sessionquant/live/mysql' if live else '/var/lib/sessionquant/mysql'
        labels = value['Config'].get('Labels') or {}
        mounts = [m for m in value['Mounts'] if m.get('Destination') == '/var/lib/mysql']
        require(value['State']['Running'] is True and value['Name'] == '/' + name
                and labels.get('com.docker.compose.project') == project
                and labels.get('com.docker.compose.service') == service
                and value['Config']['Image'] == 'mysql:8.4'
                and len(mounts) == 1 and mounts[0].get('Type') == 'bind'
                and mounts[0].get('Source') == source and mounts[0].get('RW') is True,
                'DATABASE_CONTAINER_IDENTITY_MISMATCH')
        require(Path(source).resolve() == Path(source), 'UNEXPECTED_DATABASE_PATH')
        if live:
            environment = dict(item.split('=', 1) for item in value['Config']['Env'] if '=' in item)
            require(environment.get('MYSQL_DATABASE') == 'sessionquant_live'
                    and bool(environment.get('MYSQL_ROOT_PASSWORD')), 'DATABASE_ENVIRONMENT_MISMATCH')
        result[name] = {'id': value['Id'], 'image_id': value['Image'],
                        'hostname': value['Config']['Hostname'], 'datadir': source}
    return result


def sql(query):
    return command(DOCKER + ['exec', '-i', LIVE_CONTAINER, 'sh', '-c', MYSQL],
                   input=query + '\n', timeout=30)


def parse_boundary(raw):
    rows = raw.splitlines()
    require(len(rows) == 1, 'INVALID_BINLOG_STATUS')
    fields = rows[0].split('\t')
    require(len(fields) >= 2 and BINLOG.fullmatch(fields[0])
            and fields[1].isdigit() and int(fields[1]) >= 4, 'INVALID_BINLOG_BOUNDARY')
    return {'file': fields[0], 'position': int(fields[1])}


def database_snapshot(containers):
    identity = sql('SELECT DATABASE(), @@GLOBAL.datadir, @@GLOBAL.hostname, '
                   '@@GLOBAL.log_bin, @@GLOBAL.gtid_mode, @@GLOBAL.binlog_expire_logs_seconds')
    fields = identity.split('\t')
    require(len(fields) == 6 and fields[:2] == ['sessionquant_live', '/var/lib/mysql/']
            and fields[2] == containers[LIVE_CONTAINER]['hostname']
            and fields[3] == '1' and fields[4] == 'OFF' and fields[5] == '604800',
            'DATABASE_SETTINGS_CHANGED')
    require(sql('SHOW REPLICA STATUS') == '', 'UPSTREAM_REPLICATION_CONFIGURED')
    require(sql('SHOW REPLICAS') == '', 'DOWNSTREAM_REPLICATION_REGISTERED')
    require(sql('SELECT COUNT(*) FROM mysql.slave_master_info') == '0',
            'UPSTREAM_REPLICATION_CONFIGURED')
    require(sql("SELECT COUNT(*) FROM information_schema.PROCESSLIST "
                "WHERE COMMAND LIKE 'Binlog Dump%'") == '0', 'ACTIVE_BINLOG_CONSUMER')
    boundary = parse_boundary(sql('SHOW BINARY LOG STATUS'))
    rows = sql('SHOW BINARY LOGS').splitlines()
    logs = []
    for row in rows:
        parts = row.split('\t')
        require(len(parts) >= 2 and BINLOG.fullmatch(parts[0]) and parts[1].isdigit(),
                'INVALID_BINLOG_LIST')
        logs.append((parts[0], int(parts[1])))
    require(logs and logs[-1][0] == boundary['file']
            and len({name for name, _ in logs}) == len(logs)
            and [name for name, _ in logs] == sorted(name for name, _ in logs),
            'BINLOG_LIST_CHANGED')
    return {'containers': containers, 'identity': fields, 'boundary': boundary}


def snapshot():
    return database_snapshot(container_snapshot())


def assert_unchanged(expected):
    require(snapshot() == expected, 'DATABASE_OR_CONTAINER_STATE_CHANGED')


class CappedWriter:
    def __init__(self, handle, cap=MAX_COMPRESSED):
        self.handle, self.cap, self.count = handle, cap, 0

    def write(self, data):
        require(self.count + len(data) <= self.cap, 'COMPRESSED_BACKUP_LIMIT_EXCEEDED')
        written = self.handle.write(data)
        require(written == len(data), 'SHORT_BACKUP_WRITE')
        self.count += written
        return written

    def flush(self):
        self.handle.flush()


def terminate_dump(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=10)


def dump_database(destination):
    check_resources(destination.parent, initial=True)
    script = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec timeout --kill-after=10 600 '
              'mysqldump -u root --single-transaction --quick --skip-lock-tables '
              '--no-tablespaces --set-gtid-purged=OFF --hex-blob --comments --dump-date '
              '--routines --events --triggers '
              '--databases sessionquant_live')
    process = subprocess.Popen(DOCKER + ['exec', LIVE_CONTAINER, 'sh', '-c', script],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, start_new_session=True)
    started = time.monotonic()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    try:
        with destination.open('xb') as handle:
            os.fchmod(handle.fileno(), 0o600)
            writer = CappedWriter(handle)
            packed = gzip.GzipFile(filename='', mode='wb', fileobj=writer, compresslevel=1, mtime=0)
            try:
                while True:
                    require(time.monotonic() - started < DUMP_TIMEOUT, 'DUMP_TIMEOUT')
                    check_resources(destination.parent, pending=2 * MIB)
                    if not selector.select(timeout=0.5):
                        continue
                    chunk = os.read(process.stdout.fileno(), MIB)
                    if not chunk:
                        break
                    packed.write(chunk)
            except BaseException:
                # 압축기 종료도 용량 제한에 걸려도 최초 실패 원인은 유지합니다.
                try:
                    packed.close()
                except Exception:
                    pass
                raise
            else:
                packed.close()
            require(process.wait(timeout=10) == 0, 'MYSQLDUMP_FAILED')
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        selector.close()
        process.stdout.close()
        terminate_dump(process)


def verify_dump(path):
    info = private_regular(path)
    require(0 < info.st_size <= MAX_COMPRESSED, 'INVALID_BACKUP_SIZE')
    tail, raw_size = b'', 0
    with gzip.open(path, 'rb') as handle:
        while chunk := handle.read(MIB):
            raw_size += len(chunk)
            require(raw_size <= 16 * 1024 ** 3, 'UNEXPECTED_UNCOMPRESSED_BACKUP_SIZE')
            tail = (tail + chunk)[-65536:]
    require(raw_size > 1024 and re.search(rb'(?m)^-- Dump completed on [^\r\n]+\r?\n?\Z', tail),
            'DUMP_COMPLETION_MARKER_MISSING')
    return file_hashes(path) | {'uncompressed_bytes': raw_size}


def file_hashes(path):
    md5, sha = hashlib.md5(), hashlib.sha256()
    size = 0
    with path.open('rb') as source:
        while chunk := source.read(MIB):
            size += len(chunk)
            md5.update(chunk)
            sha.update(chunk)
    return {'bytes': size, 'md5_base64': base64.b64encode(md5.digest()).decode(), 'sha256': sha.hexdigest()}


def metadata_token():
    request = Request('http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token',
                      headers={'Metadata-Flavor': 'Google'})
    with urlopen(request, timeout=10) as response:
        require(response.headers.get('Metadata-Flavor') == 'Google', 'INVALID_GCE_METADATA_RESPONSE')
        value = json.load(response)
    require(isinstance(value.get('access_token'), str) and value['access_token'], 'MISSING_GCE_TOKEN')
    return value['access_token']


def verify_remote_metadata(value, bucket, name, hashes):
    require(value.get('bucket') == bucket and value.get('name') == name
            and str(value.get('size')) == str(hashes['bytes'])
            and value.get('md5Hash') == hashes['md5_base64']
            and isinstance(value.get('generation'), str)
            and value['generation'].isdigit() and int(value['generation']) > 0,
            'GCS_OBJECT_VERIFICATION_FAILED')
    return {'bucket': bucket, 'name': name, 'generation': value['generation'],
            'bytes': hashes['bytes'], 'md5_base64': hashes['md5_base64']}


def upload(path, bucket, name, *, content_type='application/gzip'):
    private_regular(path)
    hashes = file_hashes(path)
    token = metadata_token()
    query = urlencode({'uploadType': 'media', 'name': name, 'ifGenerationMatch': '0'})
    connection = http.client.HTTPSConnection('storage.googleapis.com', timeout=120)
    try:
        connection.putrequest('POST', '/upload/storage/v1/b/' + quote(bucket, safe='') + '/o?' + query)
        connection.putheader('Authorization', 'Bearer ' + token)
        connection.putheader('Content-Type', content_type)
        connection.putheader('Content-Length', str(hashes['bytes']))
        connection.putheader('Content-MD5', hashes['md5_base64'])
        connection.endheaders()
        with path.open('rb') as source:
            while chunk := source.read(MIB):
                check_resources(path.parent)
                connection.send(chunk)
        response = connection.getresponse()
        body = response.read(65537)
        require(response.status in (200, 201) and len(body) <= 65536, 'GCS_UPLOAD_FAILED')
        return verify_remote_metadata(json.loads(body), bucket, name, hashes)
    finally:
        connection.close()


def purge(boundary):
    filename = boundary['file']
    require(BINLOG.fullmatch(filename), 'INVALID_PURGE_BOUNDARY')
    sql("PURGE BINARY LOGS TO '" + filename + "'")


def archive_locally(backup, manifest):
    require(shutil.disk_usage(BACKUPS.parent).free >= MAX_COMPRESSED + 2 * 1024 ** 3,
            'POST_PURGE_DISK_RESERVE_TOO_LOW')
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    safe_directory(BACKUPS)
    target = BACKUPS / backup.name
    if target.exists():
        private_regular(target)
        require(file_hashes(target) == file_hashes(backup), 'LOCAL_BACKUP_ALREADY_EXISTS_DIFFERENTLY')
    else:
        temporary = BACKUPS / ('.' + backup.name + '.part')
        try:
            with backup.open('rb') as source, temporary.open('xb') as output:
                os.fchmod(output.fileno(), 0o600)
                shutil.copyfileobj(source, output, MIB)
                output.flush()
                os.fsync(output.fileno())
            require(file_hashes(temporary) == file_hashes(backup), 'LOCAL_BACKUP_COPY_MISMATCH')
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
    atomic_json(target.with_suffix(target.suffix + '.json'), manifest)
    descriptor = os.open(BACKUPS, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return target


def recovery(*, resume=None):
    global PURGE_ATTEMPTED, PURGE_COMPLETED
    stage('호스트·설정·실행 중인 DB 확인')
    bucket = configured_bucket()
    RAM_ROOT.mkdir(mode=0o700, exist_ok=True)
    safe_directory(RAM_ROOT)
    check_tmpfs(RAM_ROOT)
    if resume:
        stage('보존한 RAM 백업과 DB 상태 재확인')
        state_path = Path(resume)
        require(state_path.name == 'state.json' and state_path.parent.parent == RAM_ROOT
                and state_path.resolve() == state_path, 'INVALID_RESUME_PATH')
        safe_directory(state_path.parent)
        require(private_regular(state_path).st_size < MIB, 'INVALID_RESUME_STATE')
        state = json.loads(state_path.read_text())
        require(state.get('version') == 1 and state.get('dump_verified') is True
                and state.get('bucket') == bucket, 'RESUME_BACKUP_NOT_VERIFIED')
        backup = state_path.parent / state['archive']
        require(backup.parent == state_path.parent and backup.name == state['archive'], 'INVALID_ARCHIVE_PATH')
        require(verify_dump(backup) == state['hashes'], 'RESUME_BACKUP_CHANGED')
        assert_unchanged(state['snapshot'])
    else:
        expected = snapshot()
        check_resources(RAM_ROOT, initial=True)
        directory = RAM_ROOT / uuid4().hex
        directory.mkdir(mode=0o700)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        backup = directory / ('live-' + stamp + '-recovery-' + uuid4().hex + '.sql.gz')
        state_path = directory / 'state.json'
        state = {'version': 1, 'created_at': now(), 'bucket': bucket, 'archive': backup.name,
                 'snapshot': expected, 'dump_verified': False}
        atomic_json(state_path, state)
        print('복구 상태 파일:', state_path, flush=True)
        try:
            stage('RAM에 논리 백업 생성 및 무결성 검사')
            dump_database(backup)
            state['hashes'] = verify_dump(backup)
            state['dump_verified'] = True
            atomic_json(state_path, state)
        except BaseException:
            # 이번 실행에서 끝내지 못한 RAM 덤프만 지우고 완료한 백업은 보존한다.
            if not state['dump_verified']:
                backup.unlink(missing_ok=True)
            raise
        assert_unchanged(expected)
    print('검증한 RAM 백업:', backup, flush=True)
    print('실패 후 재시도 명령: sudo python3 ' + str(Path(__file__).resolve())
          + ' --resume ' + str(state_path), flush=True)
    manifest = {'version': 1, 'status': 'REMOTE_VERIFIED', 'database': 'sessionquant_live',
                'created_at': state['created_at'], 'archive': backup.name,
                **state['hashes'], 'binlog_boundary': state['snapshot']['boundary'],
                'snapshot': state['snapshot'],
                'recovery_note': '새 논리 백업을 복구 기준으로 삼습니다. 이전 로컬 바이너리 로그를 '
                                 '정리하며 이 백업 이전의 과거 시점 복구 이력은 보존하지 않습니다.'}
    # 이전 업로드의 응답을 잃었더라도 기존 객체를 덮어쓰지 않도록 새 이름을 사용한다.
    object_name = 'daily/' + uuid4().hex + '-' + backup.name
    stage('기존 비공개 GCS 버킷에 백업 업로드 및 크기·MD5 확인')
    manifest['gcs'] = upload(backup, bucket, object_name)
    manifest_path = state_path.parent / 'backup-manifest.json'
    atomic_json(manifest_path, manifest)
    stage('GCS에 백업 매니페스트 업로드 및 검증')
    remote_manifest = upload(manifest_path, bucket, object_name + '.json', content_type='application/json')
    state['remote_backup'] = manifest['gcs']
    state['remote_manifest'] = remote_manifest
    atomic_json(state_path, state)
    print('비공개 GCS 백업·매니페스트 확인 완료:', object_name, flush=True)
    stage('정리 직전 백업·DB·복제 연결 상태 재확인')
    require(configured_bucket() == bucket, 'BUCKET_CONFIGURATION_CHANGED')
    require(verify_dump(backup) == state['hashes'], 'BACKUP_CHANGED_BEFORE_PURGE')
    assert_unchanged(state['snapshot'])
    # 유일한 DB 변경 작업이다. 백업 시점의 현재 로그와 그보다 새로운 로그는 남긴다.
    stage('현재 바이너리 로그를 남기고 이전 로그 정리')
    PURGE_ATTEMPTED = True
    purge(state['snapshot']['boundary'])
    PURGE_COMPLETED = True
    state['purged_at'] = now()
    atomic_json(state_path, state)
    stage('확보한 디스크에 검증한 백업과 매니페스트 보관')
    target = archive_locally(backup, manifest | {'purged_at': state['purged_at'],
                                               'remote_manifest': remote_manifest})
    print('완료: 이전 로그를 정리하고 현재 로그를 보존했습니다. 로컬 백업:', target, flush=True)
    print('앱은 중지 상태로 유지합니다. 주문·재시작·복구 표시 삭제는 수행하지 않았습니다.', flush=True)
    print('확인 전까지 RAM 백업도 보존합니다:', backup, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--resume', help='이전 시도에서 완료한 root 소유 RAM 백업의 state.json 경로')
    args = parser.parse_args(argv)
    host_check()
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, interrupted)
    with ExitStack() as stack:
        acquire_locks(stack)
        recovery(resume=args.resume)


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        # 하위 명령 원문·환경 값·HTTP 본문·토큰은 출력하지 않는다.
        code = str(error) if isinstance(error, RecoveryError) else type(error).__name__
        print('복구 중단 — 단계:', ACTIVE_STAGE, '검사 코드:', code, file=sys.stderr)
        if PURGE_COMPLETED:
            print('바이너리 로그 정리는 이미 완료했습니다. 후속 보관 상태를 확인하세요.', file=sys.stderr)
        elif PURGE_ATTEMPTED:
            print('로그 정리 요청 이후 중단됐습니다. 실제 정리 결과를 확인하세요.', file=sys.stderr)
        print('앱을 시작하지 않았습니다. 완료한 RAM 백업은 보존합니다.', file=sys.stderr)
        raise SystemExit(1) from None
