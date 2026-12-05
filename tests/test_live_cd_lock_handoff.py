"""실계좌 CD의 실제 파일 잠금 전달과 검토 소스 경로를 격리 파일로 검사한다."""
from contextlib import ExitStack
import fcntl
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest

DEPLOY = Path(__file__).parents[1] / 'deploy/gcp'


@pytest.fixture
def live():
    spec = importlib.util.spec_from_file_location('sq_live_cd_handoff_test', DEPLOY / 'live_strategy.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def locked(live, tmp_path):
    paths = tuple(tmp_path / (name + '.lock') for name in ('lifecycle', 'update', 'stop', 'backup', 'live'))
    with live.lifecycle_locks(paths) as descriptors:
        yield paths, descriptors


def blocked(paths):
    for path in paths:
        with path.open('a') as rival:
            with pytest.raises(BlockingIOError):
                fcntl.flock(rival, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_lock_context_yields_ordered_fds_and_keeps_parent_locks_after_handoff(live, locked):
    paths, descriptors = locked
    assert len(descriptors) == 5 and len(set(descriptors)) == 5
    value = ','.join(map(str, descriptors))
    with live.inherited_lifecycle_locks(value, paths, owner_uid=os.getuid()) as received:
        assert received == descriptors
        blocked(paths)
    blocked(paths)
    with pytest.raises(RuntimeError, match='child failed'):
        with live.inherited_lifecycle_locks(value, paths, owner_uid=os.getuid()):
            raise RuntimeError('child failed')
    blocked(paths)


def test_real_subprocess_receives_fds_and_closing_child_does_not_release_parent(live, locked):
    paths, descriptors = locked
    script = '''
import os, runpy, sys
from pathlib import Path
module = runpy.run_path(sys.argv[1])
paths = tuple(Path(value) for value in sys.argv[3:])
try:
    with module['inherited_lifecycle_locks'](sys.argv[2], paths, owner_uid=os.getuid()) as fds:
        print('VALIDATED')
    for fd in fds:
        os.close(fd)
except ValueError:
    raise SystemExit(17)
'''
    command = [sys.executable, '-c', script, str(DEPLOY / 'live_strategy.py'),
               ','.join(map(str, descriptors)), *map(str, paths)]
    missing = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert missing.returncode == 17 and missing.stdout == ''
    received = subprocess.run(command, pass_fds=descriptors, capture_output=True, text=True, timeout=10)
    assert received.returncode == 0 and received.stdout.strip() == 'VALIDATED'
    blocked(paths)


@pytest.mark.parametrize('kind', ['partial', 'duplicate', 'reordered', 'malformed', 'empty', 'stdio', 'negative', 'foreign', 'wrong-owner'])
def test_bad_handoff_rejects_without_unlocking_parent(live, locked, tmp_path, kind):
    paths, descriptors = locked
    selected, owner = descriptors, os.getuid()
    with ExitStack() as stack:
        if kind == 'partial':
            selected = descriptors[:-1]
        elif kind == 'duplicate':
            selected = (*descriptors[:-1], descriptors[0])
        elif kind == 'reordered':
            selected = tuple(reversed(descriptors))
        elif kind == 'stdio':
            selected = (1, *descriptors[1:])
        elif kind == 'negative':
            selected = (-3, *descriptors[1:])
        elif kind == 'foreign':
            handle = stack.enter_context((tmp_path / 'foreign.lock').open('a'))
            selected = (*descriptors[:-1], handle.fileno())
        elif kind == 'wrong-owner':
            owner += 1
        value = ','.join(map(str, selected))
        if kind == 'malformed':
            value = 'PRIVATE_FD_VALUE,' + value
        elif kind == 'empty':
            value = ''
        with pytest.raises(ValueError) as error:
            with live.inherited_lifecycle_locks(value, paths, owner_uid=owner):
                pytest.fail('잘못된 잠금이 승인되었습니다.')
        assert 'PRIVATE_FD_VALUE' not in str(error.value)
    blocked(paths)


@pytest.mark.parametrize('kind', ['symlink', 'replacement'])
def test_path_replacement_cannot_substitute_a_locked_inode(live, locked, tmp_path, kind):
    paths, descriptors = locked
    displaced = tmp_path / 'original.lock'
    paths[-1].rename(displaced)
    if kind == 'symlink':
        paths[-1].symlink_to(displaced)
    else:
        paths[-1].write_text('replacement')
    with pytest.raises(ValueError):
        with live.inherited_lifecycle_locks(','.join(map(str, descriptors)), paths, owner_uid=os.getuid()):
            pytest.fail('다른 inode 또는 심볼릭 링크가 승인되었습니다.')
    blocked((*paths[:-1], displaced))


def test_pipe_descriptor_cannot_stand_in_for_regular_lock_file(live, locked):
    paths, descriptors = locked
    read_fd, write_fd = os.pipe()
    try:
        with pytest.raises(ValueError):
            with live.inherited_lifecycle_locks(','.join(map(str, (*descriptors[:-1], read_fd))), paths,
                                                owner_uid=os.getuid()):
                pytest.fail('파이프가 잠금 파일로 승인되었습니다.')
    finally:
        os.close(read_fd)
        os.close(write_fd)
    blocked(paths)


@pytest.fixture
def release(tmp_path):
    base = tmp_path / 'releases'
    path = base / ('a' * 40)
    (path / 'deploy/gcp').mkdir(parents=True)
    for name in ('live_strategy.py', 'compose.live.yaml', 'compose.yaml'):
        (path / 'deploy/gcp' / name).write_text('isolated reviewed source')
    return base, path


def test_exact_reviewed_release_path_is_accepted(live, release):
    base, path = release
    assert live.deployment_root(str(path), releases=base, owner_uid=os.getuid()) == path


@pytest.mark.parametrize('kind', ['wrong-parent', 'short-revision', 'uppercase', 'relative', 'dotdot',
                                 'symlink-revision', 'symlink-script', 'writable-base', 'writable-script', 'wrong-owner'])
def test_release_path_rejects_aliases_unreviewed_paths_and_unsafe_ownership(live, release, tmp_path, kind):
    base, path = release
    owner = os.getuid()
    if kind == 'wrong-parent':
        path = tmp_path / path.name
    elif kind == 'short-revision':
        path = base / 'abc123'
    elif kind == 'uppercase':
        path = base / ('A' * 40)
    elif kind == 'relative':
        path = Path('releases') / path.name
    elif kind == 'dotdot':
        path = base / '..' / 'releases' / path.name
    elif kind == 'symlink-revision':
        target = base / ('b' * 40)
        target.symlink_to(path, target_is_directory=True)
        path = target
    elif kind == 'symlink-script':
        script = path / 'deploy/gcp/live_strategy.py'
        script.unlink()
        script.symlink_to(path / 'deploy/gcp/compose.yaml')
    elif kind == 'writable-base':
        base.chmod(0o770)
    elif kind == 'writable-script':
        (path / 'deploy/gcp/live_strategy.py').chmod(0o666)
    elif kind == 'wrong-owner':
        owner += 1
    with pytest.raises(ValueError):
        live.deployment_root(str(path), releases=base, owner_uid=owner)


@pytest.mark.parametrize('name', ['live_strategy.py', 'compose.live.yaml', 'compose.yaml'])
def test_release_executable_and_compose_targets_must_be_regular_files(live, release, name):
    base, path = release
    target = path / 'deploy/gcp' / name
    target.unlink()
    target.mkdir()
    with pytest.raises(ValueError):
        live.deployment_root(str(path), releases=base, owner_uid=os.getuid())
