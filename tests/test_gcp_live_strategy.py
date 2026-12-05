"""실계좌 운영 준비를 실제 Docker·증권사 호출 없이 검사한다."""
from contextlib import contextmanager
import fcntl
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml


DEPLOY = Path(__file__).parents[1] / 'deploy/gcp'
IMAGE = 'sha256:' + 'a' * 64


@pytest.fixture
def live():
    spec = importlib.util.spec_from_file_location('sq_live_ops_test', DEPLOY / 'live_strategy.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def arguments(action='preflight', **extra):
    return SimpleNamespace(action=action, execute=False, acknowledge_live_orders=False,
                           confirm_account_seq=None, **extra)


@pytest.fixture
def secrets_files(live, tmp_path):
    app = {'TOSS_CLIENT_ID': 'private-client', 'TOSS_CLIENT_SECRET': 'private-secret',
           'SQ_MYSQL_DATABASE': 'sessionquant_live', 'SQ_MYSQL_USER': 'sessionquant_live',
           'SQ_MYSQL_PASSWORD': 'app-secret',
           'SQ_DASHBOARD_ADMIN_HASH': 'scrypt$' + 'a' * 32 + '$' + 'b' * 128}
    db = {'MYSQL_DATABASE': 'sessionquant_live', 'MYSQL_USER': 'sessionquant_live',
          'MYSQL_PASSWORD': 'app-secret', 'MYSQL_ROOT_PASSWORD': 'root-secret'}

    def write():
        for name, values in [('live.env', app), ('live-db.env', db)]:
            path = tmp_path / name
            path.write_text(''.join(f'{key}={value}\n' for key, value in values.items()))
            path.chmod(0o600)
    write()
    return tmp_path, app, db, write


def test_private_environment_preserves_raw_hash_and_does_not_print_secrets(live, secrets_files):
    path, app, db, _ = secrets_files
    assert live.validate_environment(path, owner_uid=os.getuid()) == (app, db)
    (path / 'live.env').chmod(0o644)
    with pytest.raises(ValueError) as error:
        live.validate_environment(path, owner_uid=os.getuid())
    assert 'private' not in str(error.value) and 'app-secret' not in str(error.value)


@pytest.mark.parametrize('mutation', ['namespace', 'paper_db', 'root_user', 'same_password', 'no_admin', 'mismatch'])
def test_unsafe_environment_is_rejected(live, secrets_files, mutation):
    path, app, db, write = secrets_files
    if mutation == 'namespace':
        app['SQ_DB_NAMESPACE'] = 'paper'
    elif mutation == 'paper_db':
        app['SQ_MYSQL_DATABASE'] = 'sessionquant'
    elif mutation == 'root_user':
        app['SQ_MYSQL_USER'] = db['MYSQL_USER'] = 'root'
    elif mutation == 'same_password':
        db['MYSQL_ROOT_PASSWORD'] = app['SQ_MYSQL_PASSWORD']
    elif mutation == 'no_admin':
        app.pop('SQ_DASHBOARD_ADMIN_HASH')
    else:
        db['MYSQL_PASSWORD'] = 'another-secret'
    write()
    with pytest.raises(ValueError):
        live.validate_environment(path, owner_uid=os.getuid())


def test_environment_rejects_symlink_and_duplicate_keys(live, tmp_path):
    target = tmp_path / 'actual'
    target.write_text('KEY=value\nKEY=other\n')
    target.chmod(0o600)
    link = tmp_path / 'env'
    link.symlink_to(target)
    for path in (target, link):
        with pytest.raises(ValueError):
            live.environment_file(path, owner_uid=os.getuid())


def test_setup_only_creates_private_files_and_never_overwrites(live, tmp_path, monkeypatch, capsys):
    answers = iter(['client-id', 'client-secret', '관리자암호' * 4, '관리자암호' * 4])
    monkeypatch.setattr(live.getpass, 'getpass', lambda _: next(answers))
    monkeypatch.setattr(live.os, 'chown', lambda *args: None)
    command = Mock(side_effect=AssertionError('외부 명령 금지'))
    monkeypatch.setattr(live.subprocess, 'run', command)
    live.setup(tmp_path)
    app, db = live.validate_environment(tmp_path, owner_uid=os.getuid())
    assert app['SQ_MYSQL_PASSWORD'] == db['MYSQL_PASSWORD'] != db['MYSQL_ROOT_PASSWORD']
    assert app['SQ_DASHBOARD_ADMIN_HASH'].startswith('scrypt$')
    from sessionquant.dashboard.access import verify_password
    assert verify_password('관리자암호' * 4, app['SQ_DASHBOARD_ADMIN_HASH'])
    config = yaml.safe_load((tmp_path / 'live/strategy.yaml').read_text())
    assert config['minimum_amount'] is None
    assert config['allowed_symbols'] == []
    assert config['base_config'].startswith('/app/config/')
    output = capsys.readouterr().out
    assert 'client-secret' not in output and 'scrypt$' not in output
    assert '최대 50개' in output and '미설정 상태' in output
    with pytest.raises(ValueError, match='이미'):
        live.setup(tmp_path)
    command.assert_not_called()


def test_preflight_cannot_forward_activation_and_run_requires_all_confirmation(live):
    args = arguments()
    command = live.runtime_command(args, ['compose'], run_id='owner')
    assert command[-1] == '--no-dashboard'
    assert command[command.index('--env') + 1] == 'SQ_LIVE_HEALTH_RUN_ID=owner'
    assert '--execute' not in command
    args.execute = True
    with pytest.raises(ValueError):
        live.runtime_command(args, ['compose'], run_id='owner')
    args.action = 'run'
    with pytest.raises(ValueError):
        live.runtime_command(args, ['compose'], run_id='owner')
    args.acknowledge_live_orders = True
    args.confirm_account_seq = 3
    command = live.runtime_command(args, ['compose'], run_id='owner')
    assert command[-5:] == ['--acknowledge-live-orders', '--confirm-account-seq', '3', '--port', '8503']
    assert 'sessionquant.manual_run=owner' in command


def test_host_locks_are_held_for_whole_session_and_released_on_error(live, tmp_path):
    paths = [tmp_path / name for name in ('lifecycle', 'backup')]
    with pytest.raises(RuntimeError):
        with live.lifecycle_locks(paths):
            for path in paths:
                with path.open('a') as contender:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise RuntimeError('중단')
    with live.lifecycle_locks(paths):
        pass


@pytest.mark.parametrize('command', ['["sh","-c","exec trading"]', '["python","-m","unknown"]'])
def test_operating_paper_is_rejected_without_stopping_any_service(live, tmp_path, monkeypatch, command):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return command if 'inspect' in args else 'app'
    monkeypatch.setattr(live, 'run', run)
    with pytest.raises(ValueError, match='Paper'):
        live.verify_idle(root=tmp_path, etc=tmp_path)
    assert not any('stop' in args for args in calls)


def test_stopped_container_is_preserved_for_review(live, tmp_path, monkeypatch):
    replies = iter(['', 'orphan-id'])
    monkeypatch.setattr(live, 'run', lambda *a, **kw: next(replies))
    with pytest.raises(ValueError, match='남아'):
        live.verify_idle(root=tmp_path, etc=tmp_path)


def test_inspection_dashboard_is_allowed_without_reconfiguration(live, tmp_path, monkeypatch):
    replies = iter(['app', '["python","-m","sessionquant.inspection_dashboard"]', '', ''])
    monkeypatch.setattr(live, 'run', lambda *a, **kw: next(replies))
    live.verify_idle(root=tmp_path, etc=tmp_path)


def test_shutdown_never_stops_another_execution(live, monkeypatch):
    replies = iter(['container-id', 'another-owner'])
    monkeypatch.setattr(live, 'run', lambda *a, **kw: next(replies))
    stop = Mock()
    monkeypatch.setattr(live.subprocess, 'run', stop)
    with pytest.raises(ValueError, match='식별자'):
        live.stop_owned_container('ours')
    stop.assert_not_called()


def test_shutdown_verifies_owned_container_is_no_longer_running(live, monkeypatch):
    replies = iter(['container-id', 'ours', 'still-running'])
    monkeypatch.setattr(live, 'run', lambda *a, **kw: next(replies))
    stop = Mock()
    monkeypatch.setattr(live.subprocess, 'run', stop)
    with pytest.raises(ValueError, match='종료'):
        live.stop_owned_container('ours')
    assert stop.call_args.args[0][-4:] == ['stop', '-t', '180', live.CONTAINER]


@pytest.fixture
def manual_run(live, tmp_path, monkeypatch):
    etc, data = tmp_path / 'etc', tmp_path / 'data'
    (etc / 'live').mkdir(parents=True)
    (etc / 'live/strategy.yaml').write_text('test')
    monkeypatch.setattr(live, 'ETC', etc)
    monkeypatch.setattr(live, 'DATA', data)
    monkeypatch.setattr(live.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(live.os, 'uname', lambda: SimpleNamespace(nodename='sessionquant-paper'))
    monkeypatch.setattr(live.os, 'umask', lambda _: None)
    monkeypatch.setattr(live.os, 'chown', lambda *args: None)
    monkeypatch.setattr(live.os, 'fchown', lambda *args: None)
    monkeypatch.setattr(live.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(live.shutil, 'disk_usage', lambda _: SimpleNamespace(free=8 * 1024 ** 3))
    monkeypatch.setattr(live, 'validate_environment', lambda: None)
    monkeypatch.setattr(live, 'verify_idle', lambda **kwargs: None)
    monkeypatch.setattr(live, 'image_environment', lambda _: ({}, IMAGE))
    fixture = {'lock': False, 'exit': 0, 'review': etc / 'live-recovery-required', 'calls': []}

    @contextmanager
    def locked():
        fixture['lock'] = True
        try:
            yield
        finally:
            fixture['lock'] = False
    monkeypatch.setattr(live, 'lifecycle_locks', locked)

    def execute(args, **kwargs):
        fixture['calls'].append(args)
        assert fixture['lock']
        if 'up' in args:
            return SimpleNamespace(returncode=0)
        if '--execute' in args:
            assert fixture['review'].is_file()
        if fixture.get('interrupt'):
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=fixture['exit'])
    monkeypatch.setattr(live.subprocess, 'run', execute)

    def popen(args, **kwargs):
        result = execute(args, **kwargs)
        return SimpleNamespace(wait=lambda **kw: result.returncode, poll=lambda: result.returncode)

    monkeypatch.setattr(live.subprocess, 'Popen', popen)

    def stopped(run_id):
        assert fixture['lock']
        if fixture.get('stop_error'):
            raise ValueError('종료 확인 실패')
    monkeypatch.setattr(live, 'stop_owned_container', stopped)
    fixture['args'] = ['run', '--image', IMAGE, '--execute', '--acknowledge-live-orders', '--confirm-account-seq', '3']
    return fixture


def test_clean_flat_exit_removes_only_own_recovery_marker(live, manual_run):
    live.main(manual_run['args'])
    assert not manual_run['review'].exists()
    assert not manual_run['lock']


@pytest.mark.parametrize('problem', ['exit', 'interrupt', 'stop_error'])
def test_failure_or_unverified_shutdown_keeps_recovery_marker(live, manual_run, problem):
    manual_run[problem] = 2 if problem == 'exit' else True
    with pytest.raises((ValueError, KeyboardInterrupt)):
        live.main(manual_run['args'])
    assert manual_run['review'].is_file()
    assert not manual_run['lock']


def test_previous_review_prevents_rearming_without_touching_container(live, manual_run):
    manual_run['review'].write_text('{}')
    with pytest.raises(ValueError, match='이전'):
        live.main(manual_run['args'])
    assert not manual_run['calls']


def test_low_space_blocks_before_database_or_execution(live, manual_run, monkeypatch):
    monkeypatch.setattr(live.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1024 ** 3))
    with pytest.raises(ValueError, match='디스크'):
        live.main(manual_run['args'])
    assert not manual_run['calls']
    assert not manual_run['review'].exists()


def test_storage_latch_preserves_review_after_flat_successful_exit(live, manual_run, monkeypatch):
    monkeypatch.setattr(live, 'supervise_runtime', lambda *args: (0, 'LOW_DISK_SPACE'))
    with pytest.raises(ValueError, match='저장 공간 보호'):
        live.main(manual_run['args'])
    assert manual_run['review'].is_file()
    assert not manual_run['lock']


def test_database_initialization_rechecks_storage_before_starting_app(live, manual_run, monkeypatch):
    problems = iter([None, 'LOW_DISK_SPACE'])
    monkeypatch.setattr(live, 'storage_problem', lambda paths: next(problems))
    with pytest.raises(ValueError, match='DB 준비 후'):
        live.main(manual_run['args'])
    assert len(manual_run['calls']) == 1 and 'up' in manual_run['calls'][0]
    assert not manual_run['review'].exists()


def test_image_is_pinned_locally_and_compose_ignores_remote_docker_host(live, monkeypatch):
    commands = []
    def run(args):
        commands.append(args)
        return IMAGE
    monkeypatch.setattr(live, 'run', run)
    env, image = live.image_environment('sessionquant:reviewed')
    assert env['SQ_LIVE_IMAGE'] == image == IMAGE
    assert commands[0][:3] == ['docker', '--host', 'unix:///var/run/docker.sock']
    assert 'pull' not in commands[0]
    assert live.compose_command()[:3] == commands[0][:3]


@pytest.mark.parametrize('exit_code', [0, 1])
def test_backup_is_local_verified_and_failure_keeps_previous_backup(live, tmp_path, monkeypatch, exit_code):
    (tmp_path / 'backups').mkdir()
    previous = tmp_path / 'backups/previous.sql.gz'
    previous.write_bytes(b'keep')
    # 압축·기존 백업 보존 검사는 실행 머신의 남은 공간에 의존하지 않는다.
    # 부족 공간과 inode 경계는 별도 용량 검사에서 재현한다.
    monkeypatch.setattr(live.os, 'statvfs', lambda _: SimpleNamespace(
        f_bavail=8 * 1024 ** 3, f_frsize=1, f_files=10000, f_favail=9000))
    monkeypatch.setattr(live, 'run', lambda *a, **kw: 'live-db')
    process = SimpleNamespace(stdout=io.BytesIO(b'CREATE TABLE sample(id INT);\n'),
                              wait=lambda: exit_code, poll=lambda: exit_code)
    monkeypatch.setattr(live.subprocess, 'Popen', lambda *a, **kw: process)
    if exit_code:
        with pytest.raises(ValueError):
            live.backup(['compose'], {}, IMAGE, data=tmp_path)
        assert list((tmp_path / 'backups').iterdir()) == [previous]
    else:
        live.backup(['compose'], {}, IMAGE, data=tmp_path)
        manifest = json.loads(next((tmp_path / 'backups').glob('*.json')).read_text())
        assert manifest['status'] == 'LOCAL_ONLY'
        assert gzip.decompress((tmp_path / 'backups' / manifest['archive']).read_bytes()).startswith(b'CREATE TABLE')
    assert previous.read_bytes() == b'keep'


def test_backup_does_not_create_a_missing_database(live, tmp_path, monkeypatch):
    monkeypatch.setattr(live, 'run', lambda *a, **kw: '')
    with pytest.raises(ValueError, match='빈 DB'):
        live.backup(['compose'], {}, IMAGE, data=tmp_path)
    assert not (tmp_path / 'backups').exists()


def test_compose_is_private_manual_and_independent_of_paper():
    compose = yaml.safe_load((DEPLOY / 'compose.live.yaml').read_text())
    assert compose['name'] == 'sessionquant-live'
    db, app = (compose['services'][name] for name in ('live-db', 'live-app'))
    assert db['ports'] == ['127.0.0.1:13306:3306']
    assert db['volumes'] == ['/var/lib/sessionquant/live/mysql:/var/lib/mysql']
    assert app['environment']['SQ_DASHBOARD_ACCESS'] == 'admin'
    assert app['environment']['SQ_MYSQL_PORT'] == '13306'
    assert app['environment']['SQ_ENVIRONMENT'] == 'LIVE_LOCAL'
    assert app['environment']['SQ_LIVE_HEALTH_PATH'] == '/app/live-health/storage.json'
    assert '/var/lib/sessionquant/live/health:/app/live-health:ro' in app['volumes']
    assert app['env_file'][0]['format'] == 'raw'
    assert app['command'][-1] == '--no-dashboard'
    assert '--execute' not in app['command']
    assert app['restart'] == db['restart'] == 'no'
    assert 'docker.sock' not in str(app['volumes'])
    assert '/etc/sessionquant/app.env' not in str(app)


def test_recovery_marker_blocks_cd_before_any_external_command(monkeypatch):
    spec = importlib.util.spec_from_file_location('sq_live_cd_test', DEPLOY / 'continuous_delivery.py')
    cd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cd)
    monkeypatch.setattr(Path, 'exists', lambda path: path.name == 'live-recovery-required')
    external = Mock(side_effect=AssertionError('외부 명령 금지'))
    monkeypatch.setattr(cd.subprocess, 'run', external)
    assert cd.readiness() == 'MAINTENANCE_BLOCKED'
    external.assert_not_called()


def test_lifecycle_entrypoints_refuse_unreviewed_live_session():
    source = (DEPLOY / 'lifecycle_lock.sh').read_text()
    assert '/etc/sessionquant/live-recovery-required' in source
    assert 'exit 1' in source.split('/etc/sessionquant/live-recovery-required', 1)[1]
