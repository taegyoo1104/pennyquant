"""자동 운영 전환의 시간·잠금·실패 기록을 실제 서비스 실행 없이 확인한다."""
from datetime import datetime, timezone
import fcntl
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest


DEPLOY = Path(__file__).parents[1]/'deploy/gcp'
NOW = datetime(2026, 11, 30, 13, 30, tzinfo=timezone.utc)


@pytest.fixture
def automatic(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('sq_auto_operating_test', DEPLOY/'auto_operating.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ('CONFIG', 'STATE', 'CD_STATE', 'RUN'):
        target = tmp_path/name.lower()
        target.mkdir()
        monkeypatch.setattr(module, name, target)
    (module.CONFIG/'auto-operating-enabled').touch()
    monkeypatch.setattr(module, 'clock', lambda: NOW)
    plan = {'session_date': '2026-11-30', 'opens_at': '2026-11-30T14:30:00+00:00',
            'closes_at': '2026-11-30T21:00:00+00:00', 'eligible': True, 'reason': 'READY'}
    fixture = {'plan': plan, 'app': 'app', 'command': module.INSPECTION,
               'service': 'ActiveState=active\nSubState=exited\nCanReload=yes', 'calls': []}

    def run(args, **kwargs):
        fixture['calls'].append((args, kwargs))
        if args[:2] == ['docker', 'run']:
            return json.dumps(fixture['plan'])
        if args == module.COMPOSE+['ps', '--status', 'running', '--services', 'app']:
            return fixture['app']
        if args[:2] == ['docker', 'inspect']:
            return fixture['command']
        if args[:2] == ['systemctl', 'show']:
            return fixture['service']
        if args[:2] in (['systemctl', 'reload'], ['systemctl', 'start']):
            assert kwargs['timeout'] == 7500
            assert module.session_record()['status'] == 'ATTEMPTING'
            if fixture.get('during_start'):
                fixture['during_start']()
            if fixture.get('failure'):
                raise subprocess.CalledProcessError(1, args)
            if not fixture.get('missing_completion'):
                module.mark()
            return ''
        pytest.fail('예상하지 못한 명령: '+str(args))

    monkeypatch.setattr(module, 'run', run)
    monkeypatch.setattr(module.subprocess, 'run', lambda *args, **kwargs: subprocess.CompletedProcess([], 3))
    return module, fixture


def status(module):
    return json.loads((module.STATE/'status.json').read_text())


def actions(fixture):
    return [args[1] for args, _ in fixture['calls']
            if args[:2] in (['systemctl', 'reload'], ['systemctl', 'start'])]


@pytest.mark.parametrize('service,app,expected', [
    ('ActiveState=active\nSubState=exited\nCanReload=yes', 'app', 'reload'),
    ('ActiveState=active\nSubState=exited\nCanReload=yes', '', 'reload'),
    ('ActiveState=inactive\nSubState=dead\nCanReload=yes', 'app', 'start'),
    ('ActiveState=failed\nSubState=failed\nCanReload=yes', '', 'start'),
])
def test_operating_transition_never_restarts_or_stops_service(automatic, service, app, expected):
    module, fixture = automatic
    fixture.update(service=service, app=app)
    module.tick()
    assert actions(fixture) == [expected]
    assert status(module)['status'] == 'COMPLETE'
    assert module.session_record()['status'] == 'STARTED'
    assert not any('restart' in args or 'stop' in args for args, _ in fixture['calls'])
    assert not any('trade_control_state' in str(args) or 'dashboard_command' in str(args)
                   for args, _ in fixture['calls'])


def test_disabled_timer_creates_no_attempt_or_external_command(automatic):
    module, fixture = automatic
    (module.CONFIG/'auto-operating-enabled').unlink()
    module.tick()
    assert status(module)['status'] == 'DISABLED'
    assert not fixture['calls']
    assert not (module.STATE/'session.json').exists()


@pytest.mark.parametrize('blocker', ['maintenance', 'storage-blocked', 'projection-preparation-blocked',
                                   'live-recovery-required', 'cd'])
def test_maintenance_and_failed_cd_defer_before_calendar_or_app_access(automatic, blocker):
    module, fixture = automatic
    if blocker == 'cd':
        (module.CD_STATE/'attempt.json').write_text('{}')
    else:
        (module.CONFIG/blocker).touch()
    module.tick()
    assert status(module)['status'] == 'DEFERRED'
    assert not fixture['calls']
    assert not (module.STATE/'session.json').exists()


def test_live_deployment_gate_defers_operating_transition(automatic):
    module, fixture = automatic
    (module.CONFIG/'live').mkdir()
    (module.CONFIG/'live/cd-maintenance.json').write_text('{}')
    module.tick()
    assert status(module)['reason'] == 'LIVE_DEPLOYMENT_PENDING'
    assert not fixture['calls']
    assert not (module.STATE/'session.json').exists()


@pytest.mark.parametrize('unit', ['sessionquant-market-close.service', 'sessionquant-run-limit.service',
                                  'sessionquant-cost-guard.service', 'sessionquant-maintenance-catchup.service'])
def test_running_cleanup_defers_without_daily_attempt(automatic, monkeypatch, unit):
    module, fixture = automatic
    monkeypatch.setattr(module.subprocess, 'run', lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 0 if args[-1] == unit else 3))
    module.tick()
    assert status(module)['reason'] == 'MAINTENANCE_RUNNING'
    assert not fixture['calls']
    assert not (module.STATE/'session.json').exists()


@pytest.mark.parametrize('name', ['cd', 'update', 'lifecycle', 'backup', 'stop'])
def test_busy_lifecycle_defers_without_consuming_daily_attempt(automatic, name):
    module, fixture = automatic
    with (module.RUN/('sessionquant-'+name+'.lock')).open('a') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        module.tick()
    assert status(module)['reason'] == 'LIFECYCLE_BUSY'
    assert not fixture['calls']
    assert not (module.STATE/'session.json').exists()


def test_cd_and_update_remain_locked_while_systemd_can_take_lifecycle_lock(automatic):
    module, fixture = automatic

    def during_start():
        for name in ('cd', 'update'):
            with (module.RUN/('sessionquant-'+name+'.lock')).open('a') as contender:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with module.locked('lifecycle'):
            pass

    fixture['during_start'] = during_start
    module.tick()
    assert status(module)['status'] == 'COMPLETE'


@pytest.mark.parametrize('command', ['["sh","-c","exec trading"]', '["unexpected"]'])
def test_running_runtime_is_preserved_without_reload_or_start(automatic, command):
    module, fixture = automatic
    fixture['command'] = command
    module.tick()
    assert status(module)['reason'] == 'RUNTIME_ALREADY_ACTIVE'
    assert not actions(fixture)
    assert not (module.STATE/'session.json').exists()


def test_existing_normal_runtime_suppresses_same_day_start_after_operator_stops(automatic):
    module, fixture = automatic
    fixture['command'] = json.dumps(module.NORMAL_COMMAND)
    module.tick()
    assert status(module)['reason'] == 'ALREADY_RUNNING'
    assert module.session_record()['status'] == 'STARTED'
    fixture.update(app='', service='ActiveState=inactive\nSubState=dead\nCanReload=yes')
    module.tick()
    assert status(module)['reason'] == 'ALREADY_STARTED'
    assert not actions(fixture)


def test_recognizable_runtime_matches_installed_compose_command(automatic):
    import yaml
    module, _ = automatic
    command = yaml.safe_load((DEPLOY/'compose.yaml').read_text())['services']['app']['command']
    assert [part.replace('$$', '$') for part in command] == module.NORMAL_COMMAND


@pytest.mark.parametrize('service,reason', [
    ('ActiveState=active\nSubState=exited\nCanReload=no', 'SERVICE_RELOAD_UNAVAILABLE'),
    ('ActiveState=activating\nSubState=start\nCanReload=yes', 'SERVICE_BUSY_OR_UNKNOWN'),
    ('ActiveState=deactivating\nSubState=stop\nCanReload=yes', 'SERVICE_BUSY_OR_UNKNOWN'),
    ('ActiveState=active\nSubState=running\nCanReload=yes', 'SERVICE_BUSY_OR_UNKNOWN'),
    ('', 'SERVICE_BUSY_OR_UNKNOWN'),
])
def test_stale_or_busy_main_service_is_not_restarted(automatic, service, reason):
    module, fixture = automatic
    fixture['service'] = service
    module.tick()
    assert status(module)['reason'] == reason
    assert not actions(fixture)
    assert not (module.STATE/'session.json').exists()


@pytest.mark.parametrize('previous', ['STARTED', 'ATTEMPTING', 'FAILED'])
def test_same_session_does_not_retry_even_after_manual_stop_or_interruption(automatic, previous):
    module, fixture = automatic
    module.write_state('session.json', {'session_date': '2026-11-30', 'status': previous})
    fixture.update(app='', service='ActiveState=inactive\nSubState=dead\nCanReload=yes')
    module.tick()
    assert status(module)['reason'] == ('ALREADY_STARTED' if previous == 'STARTED' else 'ATTEMPT_REQUIRES_REVIEW')
    assert not actions(fixture)
    assert module.session_record()['status'] == previous


@pytest.mark.parametrize('previous', ['STARTED', 'ATTEMPTING', 'FAILED'])
def test_previous_session_record_does_not_block_next_trading_day(automatic, previous):
    module, fixture = automatic
    module.write_state('session.json', {'session_date': '2026-11-27', 'status': previous})
    module.tick()
    assert actions(fixture) == ['reload']
    assert module.session_record()['session_date'] == '2026-11-30'


@pytest.mark.parametrize('failure', ['failure', 'missing_completion'])
def test_failed_or_nonoperating_start_requires_review_without_daily_retry(automatic, failure):
    module, fixture = automatic
    fixture[failure] = True
    assert module.tick() is False
    assert module.session_record()['status'] == 'FAILED'
    assert status(module)['reason'] == 'START_REQUIRES_REVIEW'
    module.tick()
    assert actions(fixture) == ['reload']
    assert status(module)['reason'] == 'ATTEMPT_REQUIRES_REVIEW'


def test_outside_trading_window_preserves_inspection_and_session_record(automatic):
    module, fixture = automatic
    fixture['plan'] = {'eligible': False, 'reason': 'NON_TRADING_DAY'}
    module.tick()
    assert status(module)['status'] == 'WAITING'
    assert not actions(fixture)
    assert not (module.STATE/'session.json').exists()


@pytest.mark.parametrize('change', [
    {'eligible': 'true'}, {'opens_at': '2026-11-30T14:30:00'},
    {'session_date': '2026-11-27'}, {'opens_at': '2026-11-30T15:30:00+00:00'},
    {'closes_at': '2026-11-30T13:30:00+00:00'},
])
def test_unknown_or_inconsistent_calendar_never_consumes_attempt(automatic, change):
    module, fixture = automatic
    fixture['plan'].update(change)
    with pytest.raises(ValueError):
        module.tick()
    assert not actions(fixture)
    assert not (module.STATE/'session.json').exists()


def test_corrupt_session_record_fails_closed(automatic):
    module, fixture = automatic
    (module.STATE/'session.json').write_text('{')
    with pytest.raises(ValueError):
        module.tick()
    assert not actions(fixture)
    assert (module.STATE/'session.json').read_text() == '{'


def test_manual_start_marker_uses_new_york_date_and_does_not_invoke_commands(automatic, monkeypatch):
    module, fixture = automatic
    monkeypatch.setattr(module, 'clock', lambda: datetime(2026, 12, 1, 1, tzinfo=timezone.utc))
    module.mark()
    assert module.session_record()['session_date'] == '2026-11-30'
    assert module.session_record()['status'] == 'STARTED'
    assert not fixture['calls']


def test_manual_attempt_marker_uses_new_york_date_without_commands(automatic, monkeypatch):
    module, fixture = automatic
    monkeypatch.setattr(module, 'clock', lambda: datetime(2026, 12, 1, 1, tzinfo=timezone.utc))
    module.attempt()
    assert module.session_record()['session_date'] == '2026-11-30'
    assert module.session_record()['status'] == 'ATTEMPTING'
    assert not fixture['calls']


def test_manual_attempt_prevents_automatic_retry_but_manual_success_can_replace_it(automatic):
    module, fixture = automatic
    module.attempt()
    module.tick()
    assert status(module)['reason'] == 'ATTEMPT_REQUIRES_REVIEW'
    assert not actions(fixture)
    module.attempt()
    module.mark()
    module.tick()
    assert status(module)['reason'] == 'ALREADY_STARTED'
    assert not actions(fixture)


def test_timer_and_enabler_preserve_manual_trading_and_main_service_control():
    timer = (DEPLOY/'sessionquant-auto-operating.timer').read_text()
    service = (DEPLOY/'sessionquant-auto-operating.service').read_text()
    enable = (DEPLOY/'auto_operating_enable.sh').read_text()
    assert 'OnBootSec=1min' in timer and 'OnUnitInactiveSec=5min' in timer
    assert 'ConditionPathExists=/etc/sessionquant/auto-operating-enabled' in service
    assert 'TimeoutStartSec=7800' in service
    assert 'auto_operating.py tick' in service
    assert 'sessionquant.service sessionquant-auto-operating.service sessionquant-auto-operating.timer' in enable
    assert 'systemctl enable --now sessionquant-auto-operating.timer' in enable
    assert 'systemctl restart' not in enable
