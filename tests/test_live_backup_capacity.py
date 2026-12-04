"""실계좌 백업이 저장 공간을 보전하고 중단된 자식 작업을 정리하는지 확인한다."""
from contextlib import contextmanager
import gzip
import importlib.util
import io
import json
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


DEPLOY = Path(__file__).parents[1] / 'deploy/gcp'
IMAGE = 'sha256:' + 'a' * 64


class DumpProcess:
    def __init__(self, payload=b'CREATE TABLE sample(id INT);\n'):
        self.stdout = io.BytesIO(payload)
        self.pid = 123456
        self.returncode = None
        self.waits = []

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        self.waits.append(timeout)
        self.returncode = 0
        return self.returncode


@pytest.fixture
def backup_case(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('sq_live_backup_test', DEPLOY / 'live_strategy.py')
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    destination = tmp_path / 'backups'
    destination.mkdir()
    previous = destination / 'previous.sql.gz'
    previous.write_bytes(b'previous-backup')
    process = DumpProcess()
    popen = Mock(return_value=process)
    kill = Mock()
    monkeypatch.setattr(live, 'run', lambda *args, **kwargs: 'live-db')
    monkeypatch.setattr(live.subprocess, 'Popen', popen)
    monkeypatch.setattr(live.os, 'killpg', kill)
    storage = {'free': live.BACKUP_RESERVE + 10 * live.BACKUP_CHUNK,
               'files': 10000, 'available_files': 9000, 'paths': []}

    def statvfs(path):
        storage['paths'].append(Path(path))
        free = storage['free']
        if isinstance(free, list):
            free = free.pop(0)
        return SimpleNamespace(f_bavail=free, f_frsize=1, f_files=storage['files'],
                               f_favail=storage['available_files'])

    monkeypatch.setattr(live.os, 'statvfs', statvfs)
    return SimpleNamespace(live=live, data=tmp_path, destination=destination, previous=previous,
                           process=process, popen=popen, kill=kill, storage=storage)


def perform(case):
    case.live.backup(['not-real-compose'], {}, IMAGE, data=case.data)


def assert_previous_only(case):
    assert case.previous.read_bytes() == b'previous-backup'
    assert list(case.destination.iterdir()) == [case.previous]


@pytest.mark.parametrize('condition', ['zero_space', 'below_reserve', 'low_inode_ratio', 'no_inodes'])
def test_backup_checks_actual_destination_before_spawning_dump(backup_case, condition):
    case = backup_case
    if condition == 'zero_space':
        case.storage['free'] = 0
    elif condition == 'below_reserve':
        case.storage['free'] = case.live.BACKUP_RESERVE - 1
    elif condition == 'low_inode_ratio':
        case.storage['available_files'] = 499
    else:
        case.storage['available_files'] = 0
    with pytest.raises(ValueError, match='공간'):
        perform(case)
    case.popen.assert_not_called()
    assert case.storage['paths'] == [case.destination]
    assert_previous_only(case)


def test_shrinking_space_stops_bounded_copy_and_preserves_previous_backup(backup_case):
    case = backup_case
    chunk = case.live.BACKUP_CHUNK

    class BoundedStream(io.BytesIO):
        def read(self, size=-1):
            assert size == chunk
            return super().read(size)

    case.process.stdout = BoundedStream(b'x' * (2 * chunk + 100))
    case.storage['free'] = [case.live.BACKUP_RESERVE + 10 * chunk,
                            case.live.BACKUP_RESERVE + 10 * chunk,
                            case.live.BACKUP_RESERVE + chunk]
    with pytest.raises(ValueError, match='공간'):
        perform(case)
    assert case.process.stdout.closed
    assert case.process.waits == [20]
    assert case.kill.call_args_list[0].args == (case.process.pid, signal.SIGTERM)
    assert case.kill.call_args_list[-1].args == (case.process.pid, signal.SIGKILL)
    assert_previous_only(case)


def test_free_space_is_checked_again_after_gzip_close(backup_case):
    case = backup_case
    ample = case.live.BACKUP_RESERVE + 10 * case.live.BACKUP_CHUNK
    case.storage['free'] = [ample, ample, case.live.BACKUP_RESERVE - 1]
    with pytest.raises(ValueError, match='공간'):
        perform(case)
    assert_previous_only(case)


def test_gzip_write_failure_terminates_process_group_and_preserves_previous(backup_case, monkeypatch):
    case = backup_case
    original = case.live.gzip.open

    @contextmanager
    def broken(path, mode, **kwargs):
        if mode != 'wb':
            with original(path, mode, **kwargs) as stream:
                yield stream
            return
        with original(path, mode, **kwargs) as stream:
            def failed(_):
                raise OSError('쓰기 실패')
            yield SimpleNamespace(write=failed)

    monkeypatch.setattr(case.live.gzip, 'open', broken)
    with pytest.raises(OSError, match='쓰기 실패'):
        perform(case)
    assert case.kill.call_args_list[0].args[1] == signal.SIGTERM
    assert case.kill.call_args_list[-1].args[1] == signal.SIGKILL
    assert_previous_only(case)


def test_gzip_verification_failure_does_not_publish_or_remove_old_backup(backup_case, monkeypatch):
    case = backup_case
    original = case.live.gzip.open

    def open_archive(path, mode, **kwargs):
        if mode == 'rb':
            raise gzip.BadGzipFile('압축 검증 실패')
        return original(path, mode, **kwargs)

    monkeypatch.setattr(case.live.gzip, 'open', open_archive)
    with pytest.raises(gzip.BadGzipFile):
        perform(case)
    assert_previous_only(case)


def test_interrupted_copy_closes_pipe_and_cleans_up_process_group(backup_case):
    case = backup_case

    class InterruptedStream(io.BytesIO):
        def read(self, size=-1):
            raise KeyboardInterrupt

    case.process.stdout = InterruptedStream()
    with pytest.raises(KeyboardInterrupt):
        perform(case)
    assert case.process.stdout.closed
    assert case.kill.call_count == 2
    assert_previous_only(case)


def test_cleanup_escalates_to_kill_and_bounds_both_waits(backup_case):
    case = backup_case

    def stubborn(timeout):
        case.process.waits.append(timeout)
        if timeout == 20:
            raise subprocess.TimeoutExpired('dump', timeout)
        case.process.returncode = -9
        return -9

    case.process.wait = stubborn
    case.live.stop_backup_process(case.process)
    assert case.process.waits == [20, 5]
    assert [call.args for call in case.kill.call_args_list] == [
        (case.process.pid, signal.SIGTERM), (case.process.pid, signal.SIGKILL)]


def test_failed_dump_preserves_all_previous_files_and_removes_part(backup_case):
    case = backup_case
    case.process.returncode = 1
    with pytest.raises(ValueError, match='백업에 실패'):
        perform(case)
    assert_previous_only(case)


def test_success_uses_container_timeout_and_does_not_automatically_delete_backups(backup_case):
    case = backup_case
    retained = []
    for index in range(5):
        archive = case.destination / f'old-{index}.sql.gz'
        archive.write_bytes(b'old')
        retained.append(archive)
    perform(case)
    command = case.popen.call_args.args[0]
    assert command[:4] == ['timeout', '--kill-after=15', '1800', 'not-real-compose']
    assert 'exec timeout --kill-after=15 1800 mysqldump' in command[-1]
    assert case.popen.call_args.kwargs['start_new_session'] is True
    manifest_path = next(case.destination.glob('*.json'))
    manifest = json.loads(manifest_path.read_text())
    assert manifest['status'] == 'LOCAL_ONLY'
    assert gzip.decompress((case.destination / manifest['archive']).read_bytes()).startswith(b'CREATE TABLE')
    assert all(path.read_bytes() == b'old' for path in retained)
    assert case.previous.read_bytes() == b'previous-backup'
    assert not list(case.destination.glob('*.part'))
    assert case.process.waits == [30]
