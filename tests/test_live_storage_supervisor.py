"""실계좌 호스트 감시가 디스크 부족 때 신규 매수 차단 상태만 전달하는지 확인한다."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def live():
    path = Path(__file__).parents[1] / 'deploy/gcp/live_strategy.py'
    spec = importlib.util.spec_from_file_location('sq_live_storage_supervisor_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_storage_health_is_atomic_readable_and_bound_to_run(live, tmp_path, monkeypatch):
    ownership = Mock()
    monkeypatch.setattr(live.os, 'fchown', ownership)
    path = tmp_path / 'storage.json'
    live.storage_health(path, 'ours')
    healthy = json.loads(path.read_text())
    assert healthy['version'] == 1 and healthy['run_id'] == 'ours'
    assert healthy['status'] == 'OK' and healthy['reason'] == 'READY'
    assert path.stat().st_mode & 0o777 == 0o640
    assert ownership.call_args.args[1:] == (0, 1000)
    live.storage_health(path, 'ours', 'LOW_DISK_SPACE')
    assert json.loads(path.read_text())['status'] == 'BLOCKED'
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize('problem', ['space', 'inodes', 'error'])
def test_actual_storage_filesystem_and_inode_checks_fail_closed(live, tmp_path, monkeypatch, problem):
    mysql = tmp_path / 'mysql'
    mysql.mkdir()
    seen = []

    def usage(path):
        seen.append(path)
        if problem == 'error':
            raise OSError('저장소 확인 실패')
        return SimpleNamespace(free=live.STORAGE_RESERVE - 1 if problem == 'space' else 8 * 1024 ** 3)

    monkeypatch.setattr(live.shutil, 'disk_usage', usage)
    monkeypatch.setattr(live.os, 'statvfs', lambda _: SimpleNamespace(f_files=1000, f_favail=1))
    assert live.storage_problem([mysql]) == {
        'space': 'LOW_DISK_SPACE', 'inodes': 'LOW_INODES', 'error': 'STORAGE_CHECK_FAILED'}[problem]
    assert seen == [mysql]


def test_first_start_checks_nearest_existing_directory(live, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(live.shutil, 'disk_usage', lambda path:
                        seen.append(path) or SimpleNamespace(free=8 * 1024 ** 3))
    monkeypatch.setattr(live.os, 'statvfs', lambda _: SimpleNamespace(f_files=1000, f_favail=900))
    assert live.storage_problem([tmp_path / 'new/mysql']) is None
    assert seen == [tmp_path]


class Process:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.returncode = None
        self.terminate = Mock()
        self.kill = Mock()
        self.waits = []

    def wait(self, timeout):
        self.waits.append(timeout)
        value = next(self.steps)
        if isinstance(value, BaseException):
            raise value
        self.returncode = value
        return value

    def poll(self):
        return self.returncode


def test_low_space_latches_without_terminating_live_reconciliation(live, tmp_path, monkeypatch):
    process = Process([subprocess.TimeoutExpired('docker', 5), subprocess.TimeoutExpired('docker', 5), 0])
    monkeypatch.setattr(live.subprocess, 'Popen', lambda *args, **kwargs: process)
    problems = iter([None, 'LOW_DISK_SPACE', None])
    monkeypatch.setattr(live, 'storage_problem', lambda _: next(problems))
    published = []
    monkeypatch.setattr(live, 'storage_health', lambda path, run_id, reason: published.append(reason))
    result = live.supervise_runtime(['docker'], {}, io.StringIO(), tmp_path/'storage.json', 'ours', [tmp_path])
    assert result == (0, 'LOW_DISK_SPACE')
    assert published == [None, 'LOW_DISK_SPACE', 'LOW_DISK_SPACE']
    assert process.waits == [5, 5, 5]
    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_health_write_failure_is_latched_without_terminating_app(live, tmp_path, monkeypatch):
    process = Process([subprocess.TimeoutExpired('docker', 5), 0])
    monkeypatch.setattr(live.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(live, 'storage_problem', lambda _: None)
    publish = Mock(side_effect=[OSError('디스크 기록 실패'), None])
    monkeypatch.setattr(live, 'storage_health', publish)
    result = live.supervise_runtime(['docker'], {}, io.StringIO(), tmp_path/'storage.json', 'ours', [tmp_path])
    assert result == (0, 'HEALTH_WRITE_FAILED')
    assert publish.call_args.args[-1] == 'HEALTH_WRITE_FAILED'
    process.terminate.assert_not_called()
    process.kill.assert_not_called()


def test_operator_interrupt_reaps_docker_client_but_does_not_report_success(live, tmp_path, monkeypatch):
    process = Process([KeyboardInterrupt(), subprocess.TimeoutExpired('docker', 10), 137])
    monkeypatch.setattr(live.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(live, 'storage_problem', lambda _: None)
    monkeypatch.setattr(live, 'storage_health', lambda *args: None)
    with pytest.raises(KeyboardInterrupt):
        live.supervise_runtime(['docker'], {}, io.StringIO(), tmp_path/'storage.json', 'ours', [tmp_path])
    process.terminate.assert_called_once()
    process.kill.assert_called_once()
    assert process.waits == [5, 10, 10]
