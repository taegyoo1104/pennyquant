#!/usr/bin/env python3
"""거래일에 점검 화면을 운영 대기 상태로 전환한다. 매매 시작 요청은 만들지 않는다."""
import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import tempfile
from zoneinfo import ZoneInfo


ROOT = Path('/opt/sessionquant')
CONFIG = Path('/etc/sessionquant')
STATE = Path('/var/lib/sessionquant/auto-operating')
CD_STATE = Path('/var/lib/sessionquant/cd')
RUN = Path('/run')
COMPOSE = ['docker', 'compose', '-f', str(ROOT/'deploy/gcp/compose.yaml')]
INSPECTION = '["python","-m","sessionquant.inspection_dashboard"]'
NORMAL_COMMAND = ['sh', '-c', 'exec python -m sessionquant run --config '
                  '"${SQ_SESSION_CONFIG:-config/sessionquant.realtime-paper.example.yaml}" --no-desktop-notifications']
UNITS = ('sessionquant-market-close.service', 'sessionquant-run-limit.service',
         'sessionquant-cost-guard.service', 'sessionquant-maintenance-catchup.service')
NY = ZoneInfo('America/New_York')


def clock():
    return datetime.now(timezone.utc)


def run(args, *, timeout=60):
    return subprocess.run(args, cwd=ROOT, check=True, text=True, capture_output=True,
                          timeout=timeout, stdin=subprocess.DEVNULL).stdout.strip()


def write_state(name, value):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=STATE, prefix='.'+name+'-', delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(STATE/name)
        directory = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def record(status, **extra):
    value = dict(status=status, checked_at=clock().isoformat(), **extra)
    write_state('status.json', value)
    print(json.dumps(value), flush=True)


def session_record():
    try:
        value = json.loads((STATE/'session.json').read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or value.get('status') not in {'STARTED', 'ATTEMPTING', 'FAILED'}:
        raise ValueError('운영 전환 기록을 확인하지 못했습니다.')
    date.fromisoformat(value['session_date'])
    return value


def mark():
    # 시작 스크립트가 수명주기 잠금을 보유하고 정상 실행을 확인한 뒤 호출한다.
    now = clock()
    write_state('session.json', {'session_date': now.astimezone(NY).date().isoformat(),
                                 'status': 'STARTED', 'started_at': now.isoformat()})


def attempt():
    # 수동 시작도 앱 중지나 자료 정리 전에 기록해 실패 후 자동 재실행을 막는다.
    now = clock()
    write_state('session.json', {'session_date': now.astimezone(NY).date().isoformat(),
                                 'status': 'ATTEMPTING', 'attempted_at': now.isoformat()})


class LockBusy(Exception):
    pass


@contextmanager
def locked(name):
    with (RUN/('sessionquant-'+name+'.lock')).open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusy(name) from exc
        yield


def blockers():
    if (Path('/var/lib/sessionquant/live-cd/attempt.json').exists()
            or (CONFIG/'live/cd-maintenance.json').exists()):
        return 'LIVE_DEPLOYMENT_PENDING'
    if any((CONFIG/name).exists() for name in (
            'maintenance', 'storage-blocked', 'projection-preparation-blocked', 'live-recovery-required')):
        return 'MAINTENANCE_BLOCKED'
    if (CD_STATE/'attempt.json').exists():
        return 'CD_REVIEW_REQUIRED'
    for unit in UNITS:
        result = subprocess.run(['systemctl', 'is-active', '--quiet', unit],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        if result.returncode == 0:
            return 'MAINTENANCE_RUNNING'
        if result.returncode not in (3, 4):
            raise RuntimeError('유지보수 서비스 상태를 확인하지 못했습니다.')
    return None


def schedule():
    value = json.loads(run(['docker', 'run', '--rm', '--network', 'none', 'sessionquant:local',
                            'python', '-m', 'sessionquant.market_startup']))
    if not isinstance(value, dict) or type(value.get('eligible')) is not bool:
        raise ValueError('거래일 일정을 확인하지 못했습니다.')
    if value['eligible']:
        session = date.fromisoformat(value['session_date'])
        opened = datetime.fromisoformat(value['opens_at'])
        closed = datetime.fromisoformat(value['closes_at'])
        now = clock()
        if (opened.tzinfo is None or closed.tzinfo is None or opened >= closed
                or opened.astimezone(NY).date() != session or now.astimezone(NY).date() != session
                or not opened-timedelta(hours=1) <= now < closed):
            raise ValueError('운영 전환 시간 범위를 확인하지 못했습니다.')
    return value


def start_action():
    active = run(COMPOSE+['ps', '--status', 'running', '--services', 'app'])
    if active:
        if active != 'app':
            return None, 'UNKNOWN_APP_STATE'
        command = run(['docker', 'inspect', 'sessionquant-app-1', '--format', '{{json .Config.Cmd}}'])
        if command != INSPECTION:
            try:
                if json.loads(command) == NORMAL_COMMAND:
                    return 'already-running', None
            except (ValueError, TypeError):
                pass
            return None, 'RUNTIME_ALREADY_ACTIVE'
    properties = run(['systemctl', 'show', 'sessionquant.service', '--property=ActiveState',
                      '--property=SubState', '--property=CanReload'])
    state = dict(line.split('=', 1) for line in properties.splitlines() if '=' in line)
    if state.get('ActiveState') == 'active' and state.get('SubState') == 'exited':
        if state.get('CanReload') != 'yes':
            return None, 'SERVICE_RELOAD_UNAVAILABLE'
        return 'reload', None
    if state.get('ActiveState') in {'inactive', 'failed'}:
        return 'start', None
    return None, 'SERVICE_BUSY_OR_UNKNOWN'


def tick():
    if not (CONFIG/'auto-operating-enabled').is_file():
        record('DISABLED')
        return
    try:
        # CD는 배포 후 점검 화면까지 검증한다. 업데이트 잠금은 마감 작업도 막는다.
        # systemd가 별도 프로세스를 만들므로 수명주기 잠금만 실행 직전에 해제한다.
        with locked('cd'), locked('update'):
            with locked('lifecycle'):
                reason = blockers()
                if reason:
                    record('DEFERRED', reason=reason)
                    return
                for name in ('backup', 'stop'):
                    with locked(name):
                        pass
                plan = schedule()
                if not plan['eligible']:
                    record('WAITING', reason=plan.get('reason', 'OUTSIDE_OPERATING_WINDOW'))
                    return
                session = plan['session_date']
                previous = session_record()
                if previous.get('session_date') == session:
                    if previous['status'] == 'STARTED':
                        record('COMPLETE', session_date=session, reason='ALREADY_STARTED')
                    else:
                        record('BLOCKED', session_date=session, reason='ATTEMPT_REQUIRES_REVIEW')
                    return
                action, reason = start_action()
                if reason:
                    record('DEFERRED', session_date=session, reason=reason)
                    return
                if action == 'already-running':
                    # 이전 버전이나 직접 실행한 운영 앱도 오늘의 실행으로 기록한다.
                    # 이후 운영자가 종료해도 같은 거래일에 자동으로 다시 켜지 않는다.
                    mark()
                    record('COMPLETE', session_date=session, reason='ALREADY_RUNNING')
                    return
                # 중단·재부팅 이후에도 같은 거래일에는 자동 실행을 반복하지 않는다.
                write_state('session.json', {'session_date': session, 'status': 'ATTEMPTING',
                                             'attempted_at': clock().isoformat()})
                record('STARTING', session_date=session, action=action)
            try:
                # reload는 활성 oneshot 서비스에서 ExecStop을 실행하지 않는다.
                # start 역시 이미 활성인 엔진을 중단하지 않으며 start.sh가 상태를 재검사한다.
                run(['systemctl', action, 'sessionquant.service'], timeout=7500)
                completed = session_record()
                if completed.get('session_date') != session or completed.get('status') != 'STARTED':
                    raise RuntimeError('정상 운영 시작 완료 기록이 없습니다.')
            except Exception as exc:
                write_state('session.json', {'session_date': session, 'status': 'FAILED',
                                             'failed_at': clock().isoformat(), 'error_type': type(exc).__name__})
                record('FAILED', session_date=session, reason='START_REQUIRES_REVIEW',
                       error_type=type(exc).__name__)
                return False
            record('COMPLETE', session_date=session)
    except LockBusy:
        record('DEFERRED', reason='LIFECYCLE_BUSY')


def main():
    parser = argparse.ArgumentParser(description='거래일 운영 대기 전환 및 시작 기록')
    parser.add_argument('command', choices=('tick', 'attempt', 'mark'), nargs='?', default='tick')
    args = parser.parse_args()
    if os.geteuid() != 0 or os.uname().nodename.split('.')[0] != 'sessionquant-paper':
        raise SystemExit('sessionquant-paper root only')
    os.umask(0o077)
    if args.command == 'mark':
        mark()
        return
    if args.command == 'attempt':
        attempt()
        return
    try:
        with locked('auto-operating'):
            if tick() is False:
                raise SystemExit(1)
    except LockBusy:
        return
    except Exception as exc:
        # 명령 오류에 환경 파일, 계정 정보, 제공자 응답을 포함하지 않는다.
        record('DEFERRED', reason='CHECK_FAILED', error_type=type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()
