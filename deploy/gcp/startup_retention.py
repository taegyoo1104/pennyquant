"""이전 보고서에 의존하지 않고 중지된 모의거래 배포의 시작을 준비한다.

호출자는 수명주기 잠금을 보유하며 MySQL을 사용 가능한 상태로 준비해 두어야 한다.
실시간 검사 결과가 CLEAR/DISABLED인 경우에만 유지보수를 생략한다. 다른 모든 결과에서는
시작을 진행하기 전에 검증된 백업과 기존의 보호된 삭제 절차가 필요하다.
이 호스트 측 보조 프로그램은 의도적으로 Python 표준 라이브러리만 사용한다.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import tempfile
import time
from typing import NamedTuple
import uuid


ROOT = Path('/opt/sessionquant')
BACKUP_STATUS = Path('/etc/sessionquant/backup-status')
SUMMARY = Path('/var/lib/sessionquant/health/startup-retention-last.json')
STATUS = Path('/etc/sessionquant/startup-retention-status')
SEAL = Path('/etc/sessionquant/nightly-seal.json')
COMPOSE = ['docker', 'compose', '-f', 'deploy/gcp/compose.yaml']
PROBE_STATES = {'CLEAR', 'NEEDS_CLEANUP', 'UNKNOWN', 'DISABLED'}
PROBE_REASONS = {
    'POLICY_DISABLED', 'NO_ELIGIBLE_ROWS', 'ELIGIBLE_ROWS', 'TIME_LIMIT',
    'PROTECTION_ROW_LIMIT', 'ROW_LIMIT', 'ROWS_CHANGED', 'READ_ERROR', 'ENGINE_LEASE_UNAVAILABLE',
}


class CommandResult(NamedTuple):
    returncode: int
    stdout: str = ''
    truncated: bool = False
    timed_out: bool = False


class PreparationError(Exception):
    """시작을 반드시 차단해야 하는 사유를 원문 없이 고정된 형식으로 나타낸다."""


def utcnow():
    return datetime.now(timezone.utc)


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _interrupt_group(process):
    # 운영자가 중단해도 백업 및 보존 정책 셸 트랩이 임시 아카이브와 일회성 컨테이너를
    # 제거하고 실패를 기록할 시간을 주어야 한다.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        process.wait(timeout=5)


def run_command(command, *, timeout, output_limit=65536, live=False):
    """고정된 메모리 한도 안에서 출력을 읽고 시간 초과 시 하위 프로세스를 강제 종료한다.

    백업 및 보존 정책 작업도 GNU timeout을 사용해 셸 트랩에 유예 시간을 준다.
    해당 래퍼나 Docker가 응답하지 않으면 호스트 시한이 최종 제한으로 작동한다.
    검사 출력은 범위를 제한하며 공개 요약에는 넣지 않는다. 기존
    백업 및 정리 명령은 단계별 진행 상황을 호출자에게 실시간으로 전달할 수 있다.
    """
    process = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL,
                               stdout=None if live else subprocess.PIPE,
                               stderr=None if live else subprocess.DEVNULL,
                               start_new_session=True)
    selector = selectors.DefaultSelector()
    output = bytearray()
    truncated = timed_out = False
    deadline = time.monotonic() + timeout
    try:
        if process.stdout is not None:
            selector.register(process.stdout, selectors.EVENT_READ)
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_group(process)
                break
            for key, _ in selector.select(min(remaining, 0.2)):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                room = output_limit - len(output)
                output.extend(chunk[:room])
                truncated = truncated or len(chunk) > room
        process.wait(timeout=5)
        return CommandResult(process.returncode, output.decode('utf-8', errors='replace'),
                             truncated, timed_out)
    finally:
        selector.close()
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            _interrupt_group(process)


def probe():
    """실시간 읽기가 실패하거나 불완전하면 UNKNOWN이며, 대기 작업이 없다고 추정하지 않는다."""
    container = 'sessionquant-startup-retention-' + str(uuid.uuid4())
    try:
        result = run_command(COMPOSE + [
            'run', '--rm', '--no-deps', '-T', '--name', container, 'app',
            'sh', '-c', 'exec python -m sessionquant.database.retention_probe '
            '--config "${SQ_SESSION_CONFIG:-config/sessionquant.realtime-paper.example.yaml}"',
        ], timeout=45)
        if result.timed_out:
            return 'UNKNOWN', 'PROBE_TIMEOUT'
        if result.returncode:
            return 'UNKNOWN', 'PROBE_ERROR'
        if result.truncated:
            return 'UNKNOWN', 'PROBE_OUTPUT_LIMIT'
        try:
            payload = json.loads(result.stdout)
            if (not isinstance(payload, dict) or payload.get('read_only') is not True
                    or payload.get('status') not in PROBE_STATES):
                return 'UNKNOWN', 'PROBE_INVALID'
            reason = payload.get('reason')
            return payload['status'], reason if reason in PROBE_REASONS else 'LIVE_PROBE'
        except (ValueError, TypeError):
            return 'UNKNOWN', 'PROBE_INVALID'
    except InterruptedError:
        raise
    except (OSError, subprocess.SubprocessError):
        return 'UNKNOWN', 'PROBE_ERROR'
    finally:
        # Docker 클라이언트만 강제 종료하면 compose의 일회성 컨테이너는 계속 실행된다.
        # --rm은 정상 완료도 처리하며, 이 정확한 이름으로 시간 초과나 종료 시에도 정리한다.
        try:
            run_command(['docker', 'rm', '-f', container], timeout=10, output_limit=1024)
        except InterruptedError:
            raise
        except (OSError, subprocess.SubprocessError):
            pass


def read_receipt():
    try:
        with BACKUP_STATUS.open('rb') as stream:
            value = stream.read(4097)
    except FileNotFoundError:
        return 'MISSING'
    if len(value) > 4096:
        raise PreparationError('BACKUP_STATUS_TOO_LARGE')
    # 이전 확인 기록의 잘못된 공백까지 포함해 셸의 $(cat ...)과 정확히 일치시킨다.
    # 새로 업로드한 확인 기록만 삭제를 허가할 수 있다.
    return value.decode('utf-8', errors='replace').rstrip('\n')


def receipt_time(receipt, now):
    match = re.fullmatch(
        r'UPLOADED (\S+) (sessionquant-[0-9]{8}T[0-9]{6}Z-[a-zA-Z0-9-]+\.tar\.gz)', receipt)
    if match is None:
        return None
    try:
        stamp = datetime.fromisoformat(match[1].replace('Z', '+00:00'))
        if stamp.tzinfo is not None and timedelta(0) <= now - stamp <= timedelta(hours=1):
            return stamp
    except (ValueError, OverflowError):
        pass
    return None


def _atomic_write(path, content, *, owner, mode):
    # 상위 디렉터리는 배포 과정에서 준비한다. 상태 정보는 봉인된 앱 스냅샷 밖에 두므로
    # 읽기 전용 CLEAR 결과는 해당 증빙을 유지한다.
    descriptor, temporary = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(content)
            stream.flush()
            os.fchown(stream.fileno(), owner, owner)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def persist(summary):
    try:
        SUMMARY.parent.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        # 수명주기 스크립트는 의도적으로 umask 077을 사용한다. 앱의 읽기 전용
        # 상태 정보 마운트는 최초 준비 이후에도 디렉터리 탐색 권한이 필요하다.
        SUMMARY.parent.chmod(0o755)
    _atomic_write(SUMMARY, json.dumps(summary, sort_keys=True) + '\n', owner=1000, mode=0o644)
    fields = ' '.join(f'{key}={str(summary[key]).lower() if isinstance(summary[key], bool) else summary[key]}'
                      for key in ('checked_at', 'before', 'after', 'cleanup_attempted', 'backup_reused', 'reason'))
    _atomic_write(STATUS, summary['status'] + ' ' + fields + '\n', owner=0, mode=0o600)


def prepare(backup_before=None):
    """(종료 코드, 요약)을 반환하며 앱 자체를 시작하지 않는다."""
    summary = {'version': 1, 'checked_at': '', 'before': 'UNKNOWN', 'after': 'UNKNOWN',
               'cleanup_attempted': False, 'backup_reused': False,
               'status': 'FAILED', 'reason': 'NOT_FINISHED'}
    exit_code = 1
    try:
        state = run_command(COMPOSE + ['ps', '--status', 'running', '--services', 'app'], timeout=15)
        if state.returncode or state.timed_out or state.truncated:
            raise PreparationError('APP_STATUS_ERROR')
        if state.stdout.strip():
            raise PreparationError('APP_RUNNING')

        print('시작 전 오래된 자료 정리 대상을 확인합니다 (읽기 전용).', flush=True)
        before, reason = probe()
        summary.update(before=before, after=before, reason=reason)
        if before in {'CLEAR', 'DISABLED'}:
            summary['status'] = before
            exit_code = 0
        else:
            previous = read_receipt()
            if (backup_before is not None and previous != backup_before
                    and receipt_time(previous, utcnow()) is not None):
                summary['backup_reused'] = True
                previous = backup_before
                print('이번 업데이트의 새 백업 업로드를 확인했습니다.', flush=True)
            else:
                print(f'자료 정리 확인: {before}. 정리 전 새 백업을 시작합니다 (최대 90분).', flush=True)
                backup_started = utcnow().replace(microsecond=0)
                backup = run_command(['timeout', '--kill-after=30', '5400', 'bash',
                                      'deploy/gcp/backup.sh'], timeout=5440, live=True)
                if backup.returncode or backup.timed_out:
                    raise PreparationError('BACKUP_FAILED')
                current = read_receipt()
                uploaded = receipt_time(current, utcnow())
                if current == previous or uploaded is None or uploaded < backup_started:
                    raise PreparationError('BACKUP_NOT_VERIFIED')

            if SEAL.exists():
                writable = run_command(['python3', 'deploy/gcp/nightly_checkpoint.py', 'writable'], timeout=45)
                if writable.returncode or writable.timed_out:
                    raise PreparationError('UNSEAL_FAILED')

            # 실제 백업 전 확인 기록을 유지한다. retention.sh는 삭제 전에 오늘의 UPLOADED
            # 확인 기록이 변경되었는지 독립적으로 검증한다.
            summary['cleanup_attempted'] = True
            summary['after'] = 'UNKNOWN'
            print('백업 확인 완료. 같은 DB 연결·잠금을 유지하며 보호된 자료를 최대 10분 정리합니다.', flush=True)
            cleanup = run_command(['timeout', '--kill-after=15', '690', 'bash',
                                   'deploy/gcp/retention_after_update.sh', previous], timeout=710, live=True)
            if cleanup.returncode or cleanup.timed_out:
                raise PreparationError('CLEANUP_FAILED')

            print('자료 정리 후 남은 대상을 다시 확인합니다 (읽기 전용).', flush=True)
            after, reason = probe()
            summary.update(after=after, reason=reason,
                           status='PENDING' if after == 'NEEDS_CLEANUP' else after)
            exit_code = 0
    except PreparationError as exc:
        summary.update(status='FAILED', reason=str(exc))
    except (InterruptedError, KeyboardInterrupt):
        summary.update(status='FAILED', reason='INTERRUPTED')
    except (OSError, subprocess.SubprocessError):
        summary.update(status='FAILED', reason='COMMAND_ERROR')
    finally:
        summary['checked_at'] = utcnow().isoformat()
        persist(summary)
    return exit_code, summary


def main(argv=None):
    parser = argparse.ArgumentParser(description='시작 전 자료 정리 확인·백업·보호된 정리')
    parser.add_argument('--backup-before', help='업데이트 백업 직전에 실제로 읽은 백업 상태')
    args = parser.parse_args(argv)

    def interrupted(_signum, _frame):
        # selectors는 InterruptedError를 잡아 중단된 시스템 호출을 재시도한다.
        # 운영자의 중단 요청이 무시되지 않도록 제어 흐름용 예외를 사용한다.
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        result, summary = prepare(args.backup_before)
    except OSError:
        print('시작 전 자료 정리 상태를 저장하지 못했습니다. 프로그램 시작을 중단합니다.')
        return 1
    print(f"시작 전 자료 정리: {summary['status']} ({summary['reason']})")
    return result


if __name__ == '__main__':
    raise SystemExit(main())
