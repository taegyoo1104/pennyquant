"""실계좌 CD 설치는 호스트 코드를 고정하며 실행 중인 거래 프로그램을 조작하지 않는다."""
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
from unittest.mock import Mock

import pytest

DEPLOY = Path(__file__).parents[1]/'deploy/gcp'
REVISION = 'a'*40


@pytest.fixture
def installer():
    spec = importlib.util.spec_from_file_location('sq_live_install_test', DEPLOY/'live_cd_install.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def files():
    return {'deploy/gcp/example.py': b'print("reviewed")\n',
            'deploy/gcp/compose.live.yaml': b'services: {}\n'}


def test_bundle_is_root_scope_with_manifest_and_reinstall_never_rewrites(installer, tmp_path):
    bundle = installer.install_bundle(tmp_path/'cd', REVISION, files(), owner_uid=os.getuid())
    assert bundle == tmp_path/'cd/controller'/REVISION
    manifest = json.loads((bundle/'manifest.json').read_text())
    assert manifest['revision'] == REVISION
    assert manifest['files']['deploy/gcp/example.py'] == installer.sha256(files()['deploy/gcp/example.py']).hexdigest()
    for path in (bundle, *bundle.rglob('*')):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)
    before = (bundle/'manifest.json').stat().st_mtime_ns
    assert installer.install_bundle(tmp_path/'cd', REVISION, files(), owner_uid=os.getuid()) == bundle
    assert (bundle/'manifest.json').stat().st_mtime_ns == before
    target = bundle/'deploy/gcp/example.py'
    target.write_text('local modification')
    with pytest.raises(ValueError, match='덮어쓰지'):
        installer.install_bundle(tmp_path/'cd', REVISION, files(), owner_uid=os.getuid())
    assert target.read_text() == 'local modification'


def test_bundle_rejects_symlink_paths_and_unsafe_revision(installer, tmp_path):
    actual = tmp_path/'real'
    actual.mkdir()
    linked = tmp_path/'linked'
    linked.symlink_to(actual, target_is_directory=True)
    with pytest.raises(ValueError, match='심볼릭'):
        installer.install_bundle(linked/'cd', REVISION, files(), owner_uid=os.getuid())
    with pytest.raises(ValueError, match='커밋'):
        installer.install_bundle(tmp_path/'cd', '../outside', files(), owner_uid=os.getuid())
    with pytest.raises(ValueError, match='경로'):
        installer.install_bundle(tmp_path/'cd', REVISION, {'deploy/gcp/../../bad': b'bad'}, owner_uid=os.getuid())


def test_changed_main_or_failed_ci_cannot_install_host_code(installer, tmp_path, monkeypatch):
    def run(args, **kwargs):
        if args[1] == 'rev-parse':
            return REVISION+'\n'
        if args[1] == 'show':
            return (DEPLOY/'continuous_delivery.py').read_bytes()
        pytest.fail('CI 확인 전에 소스 번들을 읽으면 안 됩니다.')
    monkeypatch.setattr(installer, 'run', run)
    monkeypatch.setattr(installer, 'api', lambda path: {'sha': 'b'*40})
    with pytest.raises(ValueError, match='main과 다릅니다'):
        installer.checked_source(tmp_path)
    monkeypatch.setattr(installer, 'api', lambda path: {'sha': REVISION} if path == 'commits/main' else {'workflow_runs': []})
    with pytest.raises(installer.InstallError, match='CI 통과') as error:
        installer.checked_source(tmp_path)
    assert '검사 완료 후 다시 실행' in installer.failure_message(error.value)
    assert not list(tmp_path.iterdir())


def test_external_errors_never_expose_command_output_or_credentials(installer):
    secret = 'PRIVATE_TOKEN_FROM_COMMAND'
    for error in (ValueError(secret), OSError(secret),
                  subprocess.CalledProcessError(1, ['command', secret], output=secret, stderr=secret)):
        message = installer.failure_message(error)
        assert secret not in message and '설정을 완료하지 못했습니다' in message


def test_pinned_revision_reads_git_objects_without_checkout_or_fetch(installer, tmp_path, monkeypatch):
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        return REVISION
    monkeypatch.setattr(installer, 'run', run)
    monkeypatch.setattr(installer, 'api', lambda path: {'sha': 'b'*40})
    with pytest.raises(ValueError, match='main과 다릅니다'):
        installer.checked_source(tmp_path, revision=REVISION)
    assert commands == [['git', 'rev-parse', REVISION+'^{commit}']]
    commands.clear()
    with pytest.raises(ValueError, match='40자리'):
        installer.checked_source(tmp_path, revision='main')
    assert not commands


def test_checked_source_accepts_exact_main_ci_and_pinned_installer_without_host_checkout(installer, tmp_path, monkeypatch):
    source = {'deploy/gcp/'+name: (DEPLOY/name).read_bytes() for name in installer.REQUIRED}
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        if args[1] == 'rev-parse':
            return REVISION+'\n'
        if args[1] == 'ls-tree':
            return b''.join(('100644 blob '+'b'*40+'\t'+path+'\0').encode() for path in source)
        if args[1] == 'show':
            return source[args[2].split(':', 1)[1]]
        pytest.fail('호스트 체크아웃·원격 상태를 변경하면 안 됩니다.')
    monkeypatch.setattr(installer, 'run', run)
    workflow = {'id': 42, 'head_sha': REVISION, 'event': 'push', 'head_branch': 'main',
                'path': '.github/workflows/ci.yml', 'repository': {'full_name': installer.REPO},
                'status': 'completed', 'conclusion': 'success'}
    monkeypatch.setattr(installer, 'api', lambda path: {'sha': REVISION} if path == 'commits/main' else {'workflow_runs': [workflow]})
    revision, contents = installer.checked_source(tmp_path, revision=REVISION)
    assert revision == REVISION and contents == source
    assert {command[1] for command in commands} == {'rev-parse', 'ls-tree', 'show'}


def test_enable_pins_unit_and_only_enables_timer(installer, tmp_path, monkeypatch):
    etc, units, state = tmp_path/'etc', tmp_path/'units', tmp_path/'state'
    etc.mkdir()
    units.mkdir()
    original_secret = b'TOSS_CLIENT_SECRET=private-value\n'
    (etc/'live.env').write_bytes(original_secret)
    source = {**files(), **{'deploy/gcp/'+name: (DEPLOY/name).read_bytes()
                           for name in (installer.SERVICE, installer.TIMER)}}
    monkeypatch.setattr(installer, 'checked_source', lambda root, **kwargs: (REVISION, source))
    monkeypatch.setattr(installer, 'validate_runtime', Mock())
    monkeypatch.setattr(installer.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess(args, 3))
    commands = []
    monkeypatch.setattr(installer, 'run', lambda args, **kwargs: commands.append(args) or '')
    installer.enable(tmp_path, etc=etc, state=state, units=units, owner_uid=os.getuid())
    unit = (units/installer.SERVICE).read_text()
    assert f'ExecStart=/usr/bin/python3 {state}/controller/{REVISION}/deploy/gcp/live_continuous_delivery.py tick' in unit
    assert '@CONTROLLER_ROOT@' not in unit and '/opt/sessionquant' not in unit
    assert (etc/'live-cd-enabled').read_text().strip() == REVISION
    assert stat.S_IMODE((etc/'live-cd-enabled').stat().st_mode) == 0o600
    assert commands == [['systemctl', 'daemon-reload'], ['systemctl', 'enable', '--now', installer.TIMER]]
    assert (etc/'live.env').read_bytes() == original_secret


def test_validation_failure_does_not_enable_timer_or_change_units(installer, tmp_path, monkeypatch):
    etc, units = tmp_path/'etc', tmp_path/'units'
    etc.mkdir()
    units.mkdir()
    monkeypatch.setattr(installer.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess(args, 3))
    monkeypatch.setattr(installer, 'checked_source', lambda root, **kwargs: (REVISION, files()))
    monkeypatch.setattr(installer, 'validate_runtime', Mock(side_effect=ValueError('invalid configuration')))
    calls = Mock()
    monkeypatch.setattr(installer, 'run', calls)
    with pytest.raises(ValueError, match='invalid configuration'):
        installer.enable(tmp_path, etc=etc, units=units, state=tmp_path/'state', owner_uid=os.getuid())
    assert not (etc/'live-cd-enabled').exists() and not list(units.iterdir())
    calls.assert_not_called()


def test_runtime_validation_reads_protected_config_and_host_status_only(installer, tmp_path, monkeypatch):
    bundle = tmp_path/'bundle'
    (bundle/'deploy/gcp').mkdir(parents=True)
    (bundle/'deploy/gcp/live_strategy.py').write_bytes((DEPLOY/'live_strategy.py').read_bytes())
    etc = tmp_path/'etc'
    (etc/'live').mkdir(parents=True)
    app = {'TOSS_CLIENT_ID': 'private-client', 'TOSS_CLIENT_SECRET': 'private-secret',
           'SQ_MYSQL_DATABASE': 'sessionquant_live', 'SQ_MYSQL_USER': 'sessionquant_live',
           'SQ_MYSQL_PASSWORD': 'app-secret', 'SQ_DASHBOARD_ADMIN_HASH': 'scrypt$'+'a'*32+'$'+'b'*128}
    db = {'MYSQL_DATABASE': 'sessionquant_live', 'MYSQL_USER': 'sessionquant_live',
          'MYSQL_PASSWORD': 'app-secret', 'MYSQL_ROOT_PASSWORD': 'different-root-secret'}
    for name, values in (('live.env', app), ('live-db.env', db)):
        target = etc/name
        target.write_text(''.join(key+'='+value+'\n' for key, value in values.items()))
        target.chmod(0o600)
    config = etc/'live/strategy.yaml'
    config.write_text('minimum_amount: 1\n')
    config.chmod(0o640)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if '--property=Transient' in args:
            return 'yes'
        if '--property=Restart' in args:
            return 'no'
        return 'true' if args[0] == 'docker' else 'root' if 'show' in args else 'active'
    monkeypatch.setattr(installer, 'run', run)
    installer.validate_runtime(bundle, etc, owner_uid=os.getuid())
    assert len(calls) == 5
    assert all('stop' not in command and 'exec' not in command and 'run' not in command for command in calls)
    (etc/'live.env').chmod(0o644)
    calls.clear()
    with pytest.raises(ValueError, match='600'):
        installer.validate_runtime(bundle, etc, owner_uid=os.getuid())
    assert not calls
    (etc/'live.env').chmod(0o600)
    for property_name, unsafe in (('Transient', 'no'), ('Restart', 'always')):
        calls.clear()
        def unsafe_unit(args, **kwargs):
            if '--property='+property_name in args:
                calls.append(args)
                return unsafe
            return run(args, **kwargs)
        monkeypatch.setattr(installer, 'run', unsafe_unit)
        with pytest.raises(ValueError):
            installer.validate_runtime(bundle, etc, owner_uid=os.getuid())
        assert not any(command[0] == 'docker' for command in calls)


def test_disable_does_not_stop_cd_runtime_db_or_tailscale(installer, tmp_path, monkeypatch):
    marker = tmp_path/'live-cd-enabled'
    marker.write_text(REVISION)
    secret = tmp_path/'live.env'
    secret.write_text('TOSS_CLIENT_SECRET=preserve')
    commands = []
    monkeypatch.setattr(installer, 'run', lambda args, **kwargs: commands.append(args))
    installer.disable(etc=tmp_path)
    assert not marker.exists()
    assert commands == [['systemctl', 'disable', '--now', 'sessionquant-live-cd.timer']]
    assert secret.read_text() == 'TOSS_CLIENT_SECRET=preserve'


def test_installation_lock_does_not_wait_for_or_interrupt_delivery(installer, tmp_path):
    lock = tmp_path/'live-cd.lock'
    with lock.open('a') as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(ValueError, match='진행 중'):
            with installer.installation_lock(lock):
                pytest.fail('동시에 설치하면 안 됩니다.')


def test_host_identity_does_not_require_etc_hostname(installer, monkeypatch):
    monkeypatch.setattr(installer.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(installer.os, 'uname', lambda: type('Host', (), {'nodename': 'sessionquant-paper.us-central1-a.c.project.internal'})())
    installer.host_check()
    monkeypatch.setattr(installer.os, 'geteuid', lambda: 1000)
    with pytest.raises(ValueError, match='sudo'):
        installer.host_check()


def test_unit_and_timer_are_opt_in_and_do_not_restart_jobs():
    service = (DEPLOY/'sessionquant-live-cd.service').read_text()
    timer = (DEPLOY/'sessionquant-live-cd.timer').read_text()
    assert 'ConditionPathExists=/etc/sessionquant/live-cd-enabled' in service
    assert 'Restart=no' in service and 'TimeoutStartSec=7200' in service
    assert 'PYTHONDONTWRITEBYTECODE=1' in service and 'UMask=0077' in service
    assert 'OnUnitInactiveSec=5min' in timer and 'sessionquant-live-cd.service' in timer
    assert all(word not in service for word in ('ExecStartPre=', 'tailscale ', 'live-controller.service'))
