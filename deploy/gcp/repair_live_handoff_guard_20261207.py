#!/usr/bin/env python3
"""기존 Paper 호스트의 실계좌 인계 차단만 검증된 파일과 정확히 맞춥니다."""
import fcntl, hashlib, json, os, stat, subprocess, sys, tempfile
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

TARGET = Path('/opt/sessionquant/deploy/gcp/lifecycle_lock.sh')
SOURCE = Path('/var/lib/sessionquant/live-cd/releases/5e974a793e31f24ac5f78f42c178b99038579abc/deploy/gcp/lifecycle_lock.sh')
BACKUPS = Path('/var/lib/sessionquant/update-backups')
ETC = Path('/etc/sessionquant')
OLD = '32d69cfdf19ddbde1abfb1c8dad37738adc5ee0cf146cb731dd1fe59e945b704'
NEW = 'bbea70613db3371cbe22e91a0952521b64304f39944cc7e2c312de8ce17c6ec8'
LOCKS = ('live-cd','cd','lifecycle','update','stop','backup','live-manual')
DOCKER = ['docker','--host','unix:///var/run/docker.sock']

def need(condition, code):
    if not condition: raise ValueError(code)

def digest(data): return hashlib.sha256(data).hexdigest()

def sync(path):
    fd = os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)

def run(args):
    result = subprocess.run(args,capture_output=True,text=True,timeout=30)
    need(result.returncode == 0,'COMMAND_FAILED'); return result.stdout.strip()

def checked(path, exact_mode=None):
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_gid == 0
         and not info.st_mode & 0o022 and (exact_mode is None or stat.S_IMODE(info.st_mode) == exact_mode),'UNSAFE_FILE')
    return path.read_bytes()

def save(path, data):
    with path.open('xb') as handle:
        os.fchown(handle.fileno(),0,0); os.fchmod(handle.fileno(),0o600)
        handle.write(data); handle.flush(); os.fsync(handle.fileno())
    sync(path.parent)

def repair():
    original, replacement = checked(TARGET,0o600), checked(SOURCE)
    current = digest(original); print('현재 파일 SHA256:',current,flush=True); print('검증할 원본 SHA256:',digest(replacement),flush=True)
    need(current in (OLD,NEW) and digest(replacement) == NEW,'UNRECOGNIZED_GUARD_CONTENT')
    names = {'sessionquant-db-1','sessionquant-live-live-db-1'}
    need(set(run(DOCKER+['ps','--format','{{.Names}}']).splitlines()) == names,'UNEXPECTED_RUNNING_CONTAINER')
    for value in json.loads(run(DOCKER+['inspect',*sorted(names)])):
        need(value['State']['Running'] is True and value['State'].get('Health',{}).get('Status') == 'healthy','DATABASE_NOT_HEALTHY')
    checked(ETC/'storage-blocked',0o600); checked(ETC/'live-recovery-required',0o600)
    need(not (ETC/'live/cd-maintenance.json').exists(),'PREVIOUS_HANDOFF_GATE_EXISTS')
    if current == NEW:
        print('이미 검증된 인계 차단 파일입니다. 변경하지 않았습니다.',flush=True); return
    run(['bash','-n',str(SOURCE)])
    BACKUPS.mkdir(mode=0o700,exist_ok=True)
    info = BACKUPS.lstat(); need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,'UNSAFE_BACKUP_DIRECTORY')
    archive = BACKUPS/('live-handoff-20261207-'+uuid4().hex); archive.mkdir(mode=0o700); sync(BACKUPS); sync(BACKUPS.parent)
    save(archive/'lifecycle_lock.sh',original)
    need(digest(checked(archive/'lifecycle_lock.sh',0o600)) == OLD,'BACKUP_VERIFICATION_FAILED')
    save(archive/'manifest.json',json.dumps({'target':str(TARGET),'source':str(SOURCE),'before_sha256':OLD,'after_sha256':NEW,
        'uid':0,'gid':0,'mode':'0600','git_head_changed':False,'git_index_changed':False}).encode()+b'\n')
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=TARGET.parent,delete=False) as handle:
            temporary = Path(handle.name); os.fchown(handle.fileno(),0,0); os.fchmod(handle.fileno(),0o600)
            handle.write(replacement); handle.flush(); os.fsync(handle.fileno())
        need(checked(TARGET,0o600) == original and digest(checked(temporary,0o600)) == NEW,'FILE_CHANGED_BEFORE_INSTALL')
        temporary.replace(TARGET); sync(TARGET.parent)
        need(digest(checked(TARGET,0o600)) == NEW,'INSTALLED_GUARD_VERIFICATION_FAILED')
    finally:
        if temporary is not None: temporary.unlink(missing_ok=True)
    print('인계 차단 파일만 적용했습니다. Git HEAD·인덱스·DB·이미지·복구 표시는 유지합니다. 원본 백업:',archive,flush=True)

def main():
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper','WRONG_HOST_OR_USER'); os.umask(0o077)
    with ExitStack() as stack:
        for name in LOCKS:
            fd = os.open('/run/sessionquant-'+name+'.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600); stack.callback(os.close,fd)
            info = os.fstat(fd); need(stat.S_ISREG(info.st_mode) and info.st_uid == 0,'UNSAFE_LOCK'); fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        repair()

if __name__ == '__main__':
    try: main()
    except (Exception,KeyboardInterrupt) as error:
        print('인계 차단 보완 중단:',str(error) if type(error) is ValueError else type(error).__name__,file=sys.stderr); raise SystemExit(1) from None
