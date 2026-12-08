"""실주문·Docker 없이 실계좌 CD의 안전 경계와 실패 순서를 검증한다."""
from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
from unittest.mock import Mock

import pytest


DEPLOY = Path(__file__).parents[1] / 'deploy/gcp'
REVISION = 'b' * 40
PREVIOUS = 'a' * 40
IMAGE = 'sha256:' + 'c' * 64
OWNER = 'd' * 32


@pytest.fixture
def cd(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('live_cd_test', DEPLOY / 'live_continuous_delivery.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    state, etc = tmp_path / 'state', tmp_path / 'etc'
    state.mkdir()
    etc.mkdir()
    monkeypatch.setattr(module, 'OWNER_UID', os.getuid())
    monkeypatch.setattr(module, 'STATE', state)
    monkeypatch.setattr(module, 'ETC', etc)
    monkeypatch.setattr(module, 'ENABLED', etc / 'live-cd-enabled')
    monkeypatch.setattr(module, 'GATE', etc / 'live/cd-maintenance.json')
    monkeypatch.setattr(module, 'REVIEW', etc / 'live-recovery-required')
    monkeypatch.setattr(module.live, 'sync_directory', lambda path: None)
    return module


def container(image=IMAGE, identifier='old'):
    return {'Id': identifier, 'Image': image, 'State': {'Running': True},
            'Config': {'Labels': {'sessionquant.manual_run': OWNER}, 'Env': ['KEY=secret'],
                       'Cmd': ['python', '-m', 'sessionquant', 'live-strategy', '--config',
                               '/app/live-config/strategy.yaml', '--execute', '--acknowledge-live-orders',
                               '--confirm-account-seq', '7', '--port', '8503']}}


def test_runtime_requires_exact_confirmed_command(cd):
    value = container()
    assert cd.runtime_account(value) == 7
    for changed in ('0', '-1', '1.0', '07', '$(id)', True):
        value['Config']['Cmd'][9] = changed
        with pytest.raises(ValueError):
            cd.runtime_account(value)
    value = container()
    value['Config']['Cmd'].append('--other')
    with pytest.raises(ValueError):
        cd.runtime_account(value)


@pytest.mark.parametrize('change', ['marker_run', 'marker_image', 'not_running', 'service_dead'])
def test_runtime_owner_mismatch_blocks_without_mutation(cd, monkeypatch, change):
    value = container()
    unit = {'ActiveState': 'active', 'MainPID': '123', 'InvocationID': 'service-one', 'Transient': 'yes', 'Restart': 'no', 'RemainAfterExit': 'no'}
    marker = {'run_id': OWNER, 'image_id': IMAGE}
    if change == 'marker_run':
        marker['run_id'] = 'e' * 32
    elif change == 'marker_image':
        marker['image_id'] = 'another'
    elif change == 'not_running':
        value['State']['Running'] = False
    else:
        unit['ActiveState'] = 'inactive'
    cd.REVIEW.write_text(json.dumps(marker))
    monkeypatch.setattr(cd, 'inspect', lambda: value)
    monkeypatch.setattr(cd, 'service', lambda: unit)
    with pytest.raises(ValueError):
        cd.owned_runtime()
    assert cd.REVIEW.exists()


def test_build_info_uses_actual_container_and_rejects_unreviewed_image(cd, monkeypatch):
    command = Mock(return_value=json.dumps({'source': 'reviewed_archive', 'revision': REVISION}))
    monkeypatch.setattr(cd, 'run', command)
    assert cd.build_info(container='actual-id')['revision'] == REVISION
    assert command.call_args.args[0][:5] == cd.DOCKER + ['exec', 'actual-id']
    command.return_value = json.dumps({'source': 'git', 'revision': REVISION})
    with pytest.raises(ValueError, match='UNREVIEWED'):
        cd.build_info(image=IMAGE)


def test_disabled_does_not_inspect_or_contact_github(cd, monkeypatch):
    unexpected = Mock(side_effect=AssertionError('외부 호출 금지'))
    monkeypatch.setattr(cd.paper, 'api', unexpected)
    monkeypatch.setattr(cd, 'owned_runtime', unexpected)
    cd.deliver()
    assert json.loads((cd.STATE / 'status.json').read_text())['status'] == 'DISABLED'
    unexpected.assert_not_called()


@pytest.mark.parametrize('existing', ['attempt', 'gate'])
def test_failed_attempt_blocks_even_if_main_changed(cd, monkeypatch, existing):
    cd.ENABLED.touch()
    if existing == 'attempt':
        (cd.STATE / 'attempt.json').write_text('{}')
    else:
        cd.GATE.parent.mkdir()
        cd.GATE.write_text('{}')
    api = Mock(side_effect=AssertionError('이전 시도 검토 전 조회 금지'))
    monkeypatch.setattr(cd.paper, 'api', api)
    cd.deliver()
    assert json.loads((cd.STATE / 'status.json').read_text())['status'] == 'BLOCKED'
    api.assert_not_called()


@pytest.fixture
def flow(cd, monkeypatch):
    cd.ENABLED.touch()
    events = []
    old = container()
    monkeypatch.setattr(cd, 'owned_runtime', lambda: (old, {'InvocationID': 'one'}))
    monkeypatch.setattr(cd, 'build_info', lambda **kwargs: {'revision': PREVIOUS})
    monkeypatch.setattr(cd.paper, 'api', lambda path: {'workflow_runs': []} if 'actions/' in path else {'sha': REVISION})
    monkeypatch.setattr(cd.paper, 'ci_passed', lambda runs, sha: True)
    monkeypatch.setattr(cd, 'snapshot_configuration', lambda: {'live.env': b'secret'})
    monkeypatch.setattr(cd, 'verify_applied_environment', lambda current: events.append('environment'))
    monkeypatch.setattr(cd, 'configuration_unchanged', lambda current: events.append('configuration'))
    monkeypatch.setattr(cd, 'guard', lambda *args, **kwargs: events.append('guard:' + (args[2] if len(args) > 2 else 'running')))
    release = cd.STATE / 'release'
    monkeypatch.setattr(cd, 'source_release', lambda rev: release)
    monkeypatch.setattr(cd, 'build_image', lambda *args: events.append('build') or IMAGE)
    monkeypatch.setattr(cd, 'wait_normal_stop', lambda current: events.append('stop'))
    def gate(owner, rev):
        events.append('gate')
        cd.GATE.parent.mkdir(exist_ok=True)
        cd.GATE.write_text(json.dumps({'owner': owner}))
    monkeypatch.setattr(cd, 'create_gate', gate)
    @contextmanager
    def locks():
        events.append('lock')
        try:
            yield (41, 42, 43, 44, 45)
        finally:
            events.append('unlock')
    monkeypatch.setattr(cd.live, 'lifecycle_locks', locks)
    monkeypatch.setattr(cd.live, 'verify_idle', lambda **kwargs: events.append('idle'))
    monkeypatch.setattr(cd.live, 'compose_command', lambda **kwargs: ['compose'])
    monkeypatch.setattr(cd.live, 'image_environment', lambda image: ({'SQ_LIVE_IMAGE': IMAGE}, IMAGE))
    monkeypatch.setattr(cd.live, 'DATA', cd.STATE / 'live')
    def backup(*args):
        events.append('backup')
        directory = cd.live.DATA / 'backups'
        directory.mkdir(parents=True)
        (directory / 'live-20261205T000000Z-test.sql.gz').write_bytes(b'backup')
    monkeypatch.setattr(cd.live, 'backup', backup)
    monkeypatch.setattr(cd, 'verified_backup', lambda path: {})
    monkeypatch.setattr(cd, 'retain_success', lambda *args: events.append('retain'))
    def command(args, **kwargs):
        events.append('preflight')
        assert kwargs['pass_fds'] == (41, 42, 43, 44, 45)
        assert '--lock-fds' in args
        assert '--execute' not in args
        assert events[-2] == 'backup'
        return 'report'
    monkeypatch.setattr(cd, 'run', command)
    monkeypatch.setattr(cd, 'read_preflight', lambda *args: {'buy_blockers': ['ELIGIBILITY_EXPIRED']})
    monkeypatch.setattr(cd, 'start_runtime', lambda *args: events.append('start') or 'started')
    monkeypatch.setattr(cd, 'verify_started', lambda *args: events.append('verify'))
    return cd, events


def test_success_keeps_account_guard_backup_preflight_start_order(flow):
    cd, events = flow
    cd.deliver()
    assert events.index('build') < events.index('gate') < events.index('stop') < events.index('lock')
    assert events.index('lock') < events.index('backup') < events.index('preflight') < events.index('unlock')
    assert events.index('unlock') < events.index('start') < events.index('verify')
    assert events.count('guard:running') == 3
    assert 'guard:preflight' in events
    assert not cd.GATE.exists() and not (cd.STATE / 'attempt.json').exists()
    result = json.loads((cd.STATE / 'status.json').read_text())
    assert result == {'status': 'COMPLETE', 'checked_at': result['checked_at'], 'revision': REVISION,
                      'trading': 'MANUAL_START_REQUIRED'}
    assert 'secret' not in (cd.STATE / 'status.json').read_text()


@pytest.mark.parametrize('step', ['wait_normal_stop', 'read_preflight', 'start_runtime', 'verify_started'])
def test_any_uncertain_post_stop_failure_preserves_gate_and_attempt(flow, monkeypatch, step):
    cd, events = flow
    monkeypatch.setattr(cd, step, Mock(side_effect=RuntimeError('provider-secret')))
    with pytest.raises(RuntimeError):
        cd.deliver()
    assert cd.GATE.exists() and (cd.STATE / 'attempt.json').exists()
    result = (cd.STATE / 'status.json').read_text()
    assert 'provider-secret' not in result
    assert json.loads(result)['status'] == 'FAILED'
    assert 'start' not in events if step in ('wait_normal_stop', 'read_preflight') else True


def test_build_failure_keeps_old_runtime_without_gate(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd, 'build_image', Mock(side_effect=subprocess.TimeoutExpired('build', 1800)))
    with pytest.raises(subprocess.TimeoutExpired):
        cd.deliver()
    assert 'stop' not in events and 'backup' not in events
    assert not cd.GATE.exists()
    assert (cd.STATE / 'attempt.json').exists()


def test_configuration_change_after_build_does_not_stop(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd, 'configuration_unchanged', Mock(side_effect=ValueError('CONFIGURATION_CHANGED')))
    cd.deliver()
    assert 'stop' not in events and 'backup' not in events
    assert json.loads((cd.STATE / 'status.json').read_text())['status'] == 'DEFERRED'


def test_guard_change_after_build_clears_only_own_gate_and_does_not_stop(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd, 'guard', Mock(side_effect=[{}, ValueError('TRADING_ACTIVE')]))
    cd.deliver()
    assert 'stop' not in events and not cd.GATE.exists()
    assert not (cd.STATE / 'attempt.json').exists()


def test_candidate_reader_is_checked_before_old_runtime_is_stopped(flow, monkeypatch):
    cd, events = flow
    checks = []
    def guard(container_id, account, mode='running', value=None, **kwargs):
        checks.append((container_id, account, mode, kwargs))
        if container_id is None and mode == 'running':
            assert cd.GATE.exists()
            assert 'build' in events and 'stop' not in events
            assert kwargs == {'compose': ['compose'], 'env': {'SQ_LIVE_IMAGE': IMAGE}}
            events.append('candidate-reader')
    monkeypatch.setattr(cd, 'guard', guard)
    cd.deliver()
    assert checks[:3] == [('old', 7, 'running', {}),
        (None, 7, 'running', {'compose': ['compose'], 'env': {'SQ_LIVE_IMAGE': IMAGE}}),
        ('old', 7, 'running', {})]
    assert events.index('gate') < events.index('candidate-reader') < events.index('stop')
    assert 'backup' in events and 'start' in events


def test_unsupported_candidate_leaves_old_runtime_running_without_backup(flow, monkeypatch):
    cd, events = flow
    checks = []
    def guard(container_id, account, mode='running', value=None, **kwargs):
        checks.append((container_id, mode))
        if container_id is None:
            raise subprocess.CalledProcessError(1, 'private-command',
                stderr='SQ_CHECK_FAILED=AUTO_CAPITAL_READER_UNSUPPORTED\n')
    monkeypatch.setattr(cd, 'guard', guard)
    cd.deliver()
    assert checks == [('old', 'running'), (None, 'running')]
    assert not any(step in events for step in ('stop', 'lock', 'backup', 'preflight', 'start'))
    assert not cd.GATE.exists() and not (cd.STATE / 'attempt.json').exists()
    status = json.loads((cd.STATE / 'status.json').read_text())
    assert status['status'] == 'DEFERRED' and status['reason'] == 'PRESTOP_CONDITIONS_CHANGED'
    assert status['check'] == 'AUTO_CAPITAL_READER_UNSUPPORTED'


def test_candidate_image_identity_change_defers_before_stop(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd.live, 'image_environment', lambda image: ({'SQ_LIVE_IMAGE': 'wrong'}, 'wrong'))
    cd.deliver()
    assert 'stop' not in events and 'backup' not in events
    assert not cd.GATE.exists() and not (cd.STATE / 'attempt.json').exists()
    assert json.loads((cd.STATE / 'status.json').read_text())['status'] == 'DEFERRED'


def test_candidate_guard_command_only_runs_read_only_check_without_dependencies(cd, monkeypatch):
    command = Mock(return_value='{"account_seq": 7, "buy_blockers": []}')
    monkeypatch.setattr(cd, 'run', command)
    environment = {'SQ_LIVE_IMAGE': IMAGE}
    cd.guard(None, 7, 'running', compose=['candidate-compose'], env=environment)
    arguments = command.call_args.args[0]
    assert arguments == ['candidate-compose', 'run', '--rm', '--no-deps', '-T', 'live-app',
                         'python', '-', 'running', '7']
    assert 'initialize=False, dashboard=True' in command.call_args.kwargs['input']
    assert command.call_args.kwargs['env'] is environment
    assert command.call_args.kwargs['timeout'] == 45


def test_pending_ci_never_builds_or_stops(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd.paper, 'ci_passed', lambda *args: False)
    cd.deliver()
    assert events == []
    assert not (cd.STATE / 'attempt.json').exists()
    assert json.loads((cd.STATE / 'status.json').read_text())['reason'] == 'WAITING_FOR_MAIN_CI'


def test_current_is_actual_image_not_host_checkout(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd, 'build_info', lambda **kwargs: {'revision': REVISION})
    cd.deliver()
    assert events == []
    assert json.loads((cd.STATE / 'status.json').read_text())['status'] == 'CURRENT'


def test_runtime_unavailable_does_not_start_from_stale_state(flow, monkeypatch):
    cd, events = flow
    monkeypatch.setattr(cd, 'owned_runtime', Mock(side_effect=ValueError('RECOVERY_OWNER_MISMATCH')))
    cd.deliver()
    assert events == []
    assert json.loads((cd.STATE / 'status.json').read_text())['reason'] == 'MANAGED_RUNTIME_REVIEW_REQUIRED'


@pytest.mark.parametrize('entry', ['../escape', '/absolute', 'symlink', 'device'])
def test_source_archive_rejects_escape_and_nonregular_entries(cd, entry):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        item = tarfile.TarInfo(entry)
        if entry == 'symlink':
            item.type, item.linkname = tarfile.SYMTYPE, '/etc/sessionquant/live.env'
        elif entry == 'device':
            item.type = tarfile.CHRTYPE
        archive.addfile(item)
    buffer.seek(0)
    with tarfile.open(fileobj=buffer) as archive, pytest.raises(ValueError, match='UNSAFE_SOURCE'):
        cd.safe_archive_members(archive)


def test_source_protocol_requires_literal_supported_helper(cd, tmp_path):
    root = tmp_path / 'deploy/gcp'
    root.mkdir(parents=True)
    (root / 'live_update_guard.py').write_text('pass')
    for text in ('LIVE_CD_PROTOCOL = 0', 'LIVE_CD_PROTOCOL = int("1")', ''):
        (root / 'live_strategy.py').write_text(text)
        with pytest.raises(ValueError):
            cd.protocol_compatible(tmp_path)
    (root / 'live_strategy.py').write_text('LIVE_CD_PROTOCOL = 1')
    cd.protocol_compatible(tmp_path)


def test_gate_ownership_prevents_removing_other_attempt(cd):
    cd.GATE.parent.mkdir()
    cd.GATE.write_text(json.dumps({'owner': 'other'}))
    with pytest.raises(ValueError, match='OWNER'):
        cd.clear_gate(OWNER)
    assert cd.GATE.exists()


def test_environment_verification_compares_values_without_printing(cd, monkeypatch):
    monkeypatch.setattr(cd.live, 'environment_file', lambda path: {'KEY': 'secret', 'OPTIONAL': ''})
    cd.verify_applied_environment(container())
    value = container()
    value['Config']['Env'] = ['KEY=wrong']
    with pytest.raises(ValueError) as error:
        cd.verify_applied_environment(value)
    assert str(error.value) == 'ENVIRONMENT_NOT_APPLIED'


def test_normal_stop_targets_container_id_and_never_deletes_marker(cd, monkeypatch):
    commands = []
    monkeypatch.setattr(cd, 'run', lambda args, **kwargs: commands.append(args) or '')
    monkeypatch.setattr(cd, 'service', lambda: {'LoadState': 'not-found'})
    cd.wait_normal_stop(container(identifier='exact-container-id'))
    assert commands[0][-4:] == ['stop', '-t', '180', 'exact-container-id']
    cd.REVIEW.write_text('{}')
    monkeypatch.setattr(cd, 'service', lambda: {'LoadState': 'loaded', 'ActiveState': 'failed'})
    with pytest.raises(ValueError):
        cd.wait_normal_stop(container())
    assert cd.REVIEW.exists()


def test_start_preserves_account_requires_manual_trading_and_never_changes_tailscale(cd, monkeypatch, tmp_path):
    command = Mock()
    monkeypatch.setattr(cd, 'run', command)
    cd.start_runtime(tmp_path, IMAGE, 7)
    arguments = list(map(str, command.call_args.args[0]))
    assert '--property=Restart=no' in arguments
    assert arguments[-2:] == ['--confirm-account-seq', '7']
    assert '--deployment-root' in arguments
    assert not any('tailscale' in item or 'trade_control' in item for item in arguments)


def test_retry_cannot_bypass_post_stop_gate(cd, monkeypatch):
    (cd.STATE / 'attempt.json').write_text(json.dumps({'revision': REVISION, 'owner': OWNER}))
    cd.GATE.parent.mkdir()
    cd.GATE.touch()
    unexpected = Mock(side_effect=AssertionError('재실행 금지'))
    monkeypatch.setattr(cd, 'owned_runtime', unexpected)
    with pytest.raises(ValueError, match='MISMATCH'):
        cd.retry(REVISION)
    unexpected.assert_not_called()
    assert (cd.STATE / 'attempt.json').exists() and cd.GATE.exists()


@pytest.mark.parametrize('transient,restart', [('no', 'no'), ('yes', 'always'), ('', 'no')])
def test_persistent_or_restarting_controller_is_rejected_before_stop(cd, monkeypatch, transient, restart):
    cd.REVIEW.write_text(json.dumps({'run_id': OWNER, 'image_id': IMAGE}))
    monkeypatch.setattr(cd, 'inspect', container)
    monkeypatch.setattr(cd, 'service', lambda: {'ActiveState': 'active', 'MainPID': '123',
                        'InvocationID': 'one', 'Transient': transient, 'Restart': restart, 'RemainAfterExit': 'no'})
    with pytest.raises(ValueError, match='MANAGED_RUNTIME'):
        cd.owned_runtime()


def backup_file(cd, directory, index):
    import hashlib
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ('live-20261205T00000' + str(index) + 'Z-file.sql.gz')
    path.write_bytes(b'compressed-backup-' + str(index).encode())
    path.chmod(0o600)
    manifest = {'status': 'LOCAL_ONLY', 'database': 'sessionquant_live', 'archive': path.name,
                'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                'image_id': 'sha256:' + str(index) * 64}
    metadata = path.with_suffix(path.suffix + '.json')
    metadata.write_text(json.dumps(manifest))
    metadata.chmod(0o600)
    return path


def test_backup_verification_detects_changed_archive_before_deletion(cd, monkeypatch, tmp_path):
    monkeypatch.setattr(cd.live, 'DATA', tmp_path / 'live')
    path = backup_file(cd, cd.live.DATA / 'backups', 0)
    cd.verified_backup(path)
    path.write_bytes(b'corruption')
    with pytest.raises(ValueError, match='MANIFEST'):
        cd.verified_backup(path)
    assert path.exists()
    with pytest.raises(ValueError, match='INVALID_BACKUP_PATH'):
        cd.verified_backup(tmp_path / 'different.sql.gz')


def test_retention_removes_only_receipted_old_backup_and_preserves_manual_backup(cd, monkeypatch, tmp_path):
    monkeypatch.setattr(cd.live, 'DATA', tmp_path / 'live')
    paths = [backup_file(cd, cd.live.DATA / 'backups', index) for index in range(5)]
    image = lambda index: 'sha256:' + str(index) * 64
    revision = lambda index: str(index) * 40
    history = [{'revision': revision(i + 1), 'image': image(i + 1), 'backup': paths[i].name,
                'previous_revision': revision(i), 'previous_image': image(i)} for i in (2, 1, 0)]
    (cd.STATE / 'successful.json').write_text(json.dumps(history))
    for index in range(4):
        directory = cd.STATE / 'releases' / revision(index)
        directory.mkdir(parents=True)
        (directory / 'file').write_text('code')
    monkeypatch.setattr(cd, 'run', lambda *args, **kwargs: '')
    commands = []
    monkeypatch.setattr(cd.subprocess, 'run', lambda args, **kwargs: commands.append(args) or subprocess.CompletedProcess(args, 0))
    cd.retain_success(revision(4), image(4), paths[3], revision(3), image(3))
    assert not paths[0].exists()
    assert all(path.exists() for path in paths[1:])  # 4번은 CD 영수증이 없는 수동 백업이다.
    assert (cd.STATE / 'releases' / revision(1)).exists()  # 남긴 가장 오래된 백업의 이전 코드다.
    assert commands == []
    assert len(json.loads((cd.STATE / 'successful.json').read_text())) == 4
    cd.retain_success(revision(5), image(5), paths[4], revision(4), image(4))
    assert not paths[1].exists()
    assert not (cd.STATE / 'releases' / revision(1)).exists()
    assert commands[0][-3:] == ['image', 'rm', image(1)]


def test_retention_keeps_old_backup_if_any_container_uses_image(cd, monkeypatch, tmp_path):
    monkeypatch.setattr(cd.live, 'DATA', tmp_path / 'live')
    paths = [backup_file(cd, cd.live.DATA / 'backups', i) for i in range(4)]
    history = [{'revision': str(i + 1) * 40, 'image': 'sha256:' + str(i + 1) * 64, 'backup': paths[i].name,
                'previous_revision': str(i) * 40, 'previous_image': 'sha256:' + str(i) * 64}
               for i in (2, 1, 0)]
    (cd.STATE / 'successful.json').write_text(json.dumps(history))
    monkeypatch.setattr(cd, 'run', lambda *args, **kwargs: 'stopped-container')
    cd.retain_success(REVISION, IMAGE, paths[3], '3' * 40, 'sha256:' + '3' * 64)
    assert all(path.exists() for path in paths)
    assert len(json.loads((cd.STATE / 'successful.json').read_text())) == 4


def test_retry_preserves_failed_receipt_and_never_starts_runtime(cd, monkeypatch):
    attempt = {'revision': REVISION, 'owner': OWNER, 'previous_revision': PREVIOUS}
    (cd.STATE / 'attempt.json').write_text(json.dumps(attempt))
    monkeypatch.setattr(cd, 'owned_runtime', lambda: (container(), {}))
    monkeypatch.setattr(cd, 'build_info', lambda **kwargs: {'revision': PREVIOUS})
    guard = Mock()
    monkeypatch.setattr(cd, 'guard', guard)
    start = Mock(side_effect=AssertionError('자동 시작 금지'))
    monkeypatch.setattr(cd, 'start_runtime', start)
    cd.retry(REVISION)
    assert not (cd.STATE / 'attempt.json').exists()
    assert json.loads((cd.STATE / ('reviewed-' + OWNER + '.json')).read_text()) == attempt
    start.assert_not_called()
    guard.assert_called_once()


def test_restarted_state_is_verified_while_gate_still_exists(flow, monkeypatch):
    cd, events = flow
    def verify(*args):
        assert cd.GATE.exists()
        assert (cd.STATE / 'attempt.json').exists()
        events.append('verify')
    monkeypatch.setattr(cd, 'verify_started', verify)
    cd.deliver()
    assert not cd.GATE.exists()


def test_archive_release_is_verified_again_and_symlink_changes_block(cd, monkeypatch):
    buffer = io.BytesIO()
    files = {'deploy/gcp/live_strategy.py': b'LIVE_CD_PROTOCOL = 1\n',
             'deploy/gcp/live_update_guard.py': b'print("guard")\n', 'Dockerfile': b'FROM example\n'}
    with tarfile.open(fileobj=buffer, mode='w') as archive:
        for name, body in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(body)
            archive.addfile(item, io.BytesIO(body))
    @contextmanager
    def archive(*args):
        yield io.BytesIO(buffer.getvalue())
    monkeypatch.setattr(cd, 'source_archive', archive)
    monkeypatch.setattr(cd, 'run', lambda args, **kwargs: REVISION if 'rev-parse' in args else '')
    from types import SimpleNamespace
    monkeypatch.setattr(cd.shutil, 'disk_usage', lambda path: SimpleNamespace(free=10 * 1024 ** 3))
    release = cd.source_release(REVISION)
    assert release == cd.STATE / 'releases' / REVISION
    assert cd.source_release(REVISION) == release
    (release / 'Dockerfile').write_text('changed')
    with pytest.raises(ValueError, match='RELEASE_CHANGED'):
        cd.source_release(REVISION)
    (release / 'Dockerfile').unlink()
    (release / 'Dockerfile').symlink_to('/etc/passwd')
    with pytest.raises(ValueError, match='RELEASE_CHANGED'):
        cd.source_release(REVISION)


def test_preflight_requires_current_private_report_with_all_account_checks(cd, monkeypatch, tmp_path):
    monkeypatch.setattr(cd.live, 'DATA', tmp_path / 'live')
    directory = cd.live.DATA / 'reports'
    directory.mkdir(parents=True)
    path = directory / 'preflight-20261205T000000Z-test.log'
    report = {'mode': 'live_strategy_preflight', 'account_seq': 7, 'account_verified': True,
              'reconciled': True, 'commission_verified': True, 'storage_ready': True,
              'managed_positions': {}, 'live_orders_enabled': False,
              'buy_blockers': ['ELIGIBILITY_EXPIRED']}
    path.write_text('검사 시작\n' + json.dumps(report))
    assert cd.read_preflight('실행 기록: ' + str(path), 7) == report
    for key, wrong in [('reconciled', False), ('commission_verified', False), ('account_seq', 8),
                       ('managed_positions', {'AAPL': 1}), ('live_orders_enabled', True)]:
        changed = {**report, key: wrong}
        path.write_text(json.dumps(changed))
        with pytest.raises(ValueError, match='PREFLIGHT_NOT_READY'):
            cd.read_preflight('실행 기록: ' + str(path), 7)
    with pytest.raises(ValueError, match='REPORT_MISSING'):
        cd.read_preflight('실행 기록: /tmp/other.log', 7)


def test_new_main_or_ci_change_after_build_defers_without_stopping(flow, monkeypatch):
    cd, events = flow
    calls = iter([{'sha': REVISION}, {'workflow_runs': []}, {'sha': PREVIOUS}])
    monkeypatch.setattr(cd.paper, 'api', lambda path: next(calls))
    cd.deliver()
    assert 'build' in events and 'stop' not in events
    assert not cd.GATE.exists() and not (cd.STATE / 'attempt.json').exists()
    assert json.loads((cd.STATE / 'status.json').read_text())['reason'] == 'PRESTOP_CONDITIONS_CHANGED'


def test_archive_stream_enforces_limit_before_whole_payload_is_read(cd, monkeypatch):
    from types import SimpleNamespace
    stream = io.BytesIO(b'x' * 30)
    process = SimpleNamespace(stdout=stream, pid=123, wait=lambda **kwargs: 0, poll=lambda: 0)
    monkeypatch.setattr(cd.subprocess, 'Popen', lambda *args, **kwargs: process)
    monkeypatch.setattr(cd, 'MAX_SOURCE_ARCHIVE', 20)
    with pytest.raises(ValueError, match='TOO_LARGE'), cd.source_archive(cd.STATE / 'source.git', REVISION):
        pytest.fail('상한을 넘긴 원본은 추출하지 않아야 한다')
    assert stream.closed


def test_low_disk_prevents_even_git_fetch(cd, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(cd.shutil, 'disk_usage', lambda path: SimpleNamespace(free=1024))
    command = Mock(side_effect=AssertionError('여유 검사 전 다운로드 금지'))
    monkeypatch.setattr(cd, 'run', command)
    with pytest.raises(ValueError, match='STORAGE_RESERVE'):
        cd.source_release(REVISION)
    command.assert_not_called()


def test_backup_manifest_records_previous_image_before_schema_preflight(flow, monkeypatch):
    cd, events = flow
    original = cd.live.backup
    image_arguments = []
    def backup(compose, env, image):
        image_arguments.append(image)
        original(compose, env, image)
    monkeypatch.setattr(cd.live, 'backup', backup)
    monkeypatch.setattr(cd, 'build_image', lambda *args: 'sha256:' + 'e' * 64)
    monkeypatch.setattr(cd.live, 'image_environment', lambda image: ({}, image))
    cd.deliver()
    assert image_arguments == [IMAGE]


def test_progress_records_each_stage_without_account_details(flow, monkeypatch):
    cd, events = flow
    original = cd.record
    phases = []
    def record(status, **extra):
        if status == 'DEPLOYING':
            phases.append(extra['phase'])
        original(status, **extra)
    monkeypatch.setattr(cd, 'record', record)
    cd.deliver()
    assert phases == ['SOURCE', 'BUILD', 'PRESTOP', 'PRESTOP', 'STOP', 'BACKUP', 'PREFLIGHT', 'START', 'VERIFY', 'RETAIN']


def test_failure_diagnostics_only_allow_known_guard_codes(cd):
    error = subprocess.CalledProcessError(1, 'secret-command', output='private-account',
                                         stderr='private-key\nSQ_CHECK_FAILED=POSITIONS\n')
    assert cd.safe_error(error) == {'error_type': 'CalledProcessError', 'exit_code': 1, 'check': 'POSITIONS'}
    error.stderr = 'SQ_CHECK_FAILED=SECRET_ACCOUNT\n'
    assert 'check' not in cd.safe_error(error)
    assert cd.safe_error(ValueError('private-api-key')) == {'error_type': 'ValueError'}
