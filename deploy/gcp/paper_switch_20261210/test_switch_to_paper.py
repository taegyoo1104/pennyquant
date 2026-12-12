"""전환 실패 경계를 검사합니다. Docker 데몬·systemd·외부 API는 호출하지 않습니다."""
import importlib.util
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location('switch_to_paper', Path(__file__).with_name('switch_to_paper.py'))
switch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(switch)

IMAGE = 'sha256:' + 'b' * 64
HEAD = '2' * 40
OLD_ID = 'a' * 64
EXEC = '{ path=/opt/sessionquant/deploy/gcp/start.sh ; argv[]=/opt/sessionquant/deploy/gcp/start.sh ; ignore_errors=no ; }'


def paper_service(action='reload'):
    return {'LoadState': 'loaded', 'ActiveState': 'active' if action == 'reload' else 'inactive',
            'SubState': 'exited' if action == 'reload' else 'dead', 'CanReload': 'yes',
            'ExecStart': EXEC, 'ExecReload': EXEC}


class FakeCD:
    DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']

    def __init__(self, directory):
        self.GATE = directory / 'gate.json'
        self.REVIEW = directory / 'review'
        self.live = SimpleNamespace(lifecycle_locks=nullcontext, verify_idle=lambda **kwargs: self.events.append('idle'))
        self.events = []
        self.revision = switch.REVISION
        self.account = 1
        self.calls = 0
        self.ownership_error = False
        self.change_runtime = False
        self.stop_error = False
        self.guard_error_at = None
        self.guard_calls = 0

    def owned_runtime(self):
        self.events.append('owned')
        if self.ownership_error:
            raise ValueError('RECOVERY_OWNER_MISMATCH')
        self.calls += 1
        changed = self.change_runtime and self.calls > 1
        return ({'Id': 'f' * 64 if changed else OLD_ID}, {'InvocationID': 'invocation'})

    def runtime_account(self, container):
        return self.account

    def build_info(self, **kwargs):
        return {'source': 'reviewed_archive', 'revision': self.revision if 'container' in kwargs else HEAD}

    def verify_applied_environment(self, container):
        self.events.append('environment')

    def guard(self, identifier, account):
        self.guard_calls += 1
        self.events.append(('guard', identifier, account))
        if self.guard_error_at == self.guard_calls:
            raise ValueError('POSITIONS')

    def create_gate(self, owner, revision):
        self.events.append(('create', owner))
        with self.GATE.open('x') as output:
            json.dump({'owner': owner, 'revision': revision, 'created_at': '2026-12-10T14:00:00+00:00'}, output)

    def wait_normal_stop(self, old):
        self.events.append(('stop', old['Id']))
        if self.stop_error:
            raise ValueError('RUNTIME_STOP_NOT_CONFIRMED')

    def clear_gate(self, owner):
        self.events.append(('clear', owner))
        if json.loads(self.GATE.read_text())['owner'] != owner:
            raise ValueError('MAINTENANCE_OWNER_MISMATCH')
        self.GATE.unlink()

    def run(self, arguments, **kwargs):
        self.events.append(('query', arguments))
        return 'PAPER_WAITING_FRESH'


class SwitchTests(unittest.TestCase):
    def setUp(self):
        quiet = patch('builtins.print')
        quiet.start()
        self.addCleanup(quiet.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cd = FakeCD(Path(self.temp.name))
        self.commands = []
        self.action = 'reload'
        self.paper_image = IMAGE
        self.paper_command = list(switch.NORMAL)
        self.paper_env = ['SQ_DASHBOARD_ACCESS=shared', 'SQ_DASHBOARD_ADMIN_HASH=scrypt$' + '1' * 32 + '$' + '2' * 128]
        self.inspection = False
        self.health = 'ok'

    def command(self, args, *, timeout=30):
        self.commands.append((args, timeout))
        if args[0] == 'curl':
            return self.health
        if 'sessionquant-db-1' in args:
            return 'existing-db-id'
        if 'up' in args:
            self.cd.events.append('inspection')
        if args[:2] == ['git', '-C']:
            return HEAD
        if 'image' in args and 'inspect' in args:
            return self.paper_image
        if args[-2:] == ['inspect', 'sessionquant-app-1']:
            return json.dumps([{'State': {'Running': True, 'Health': {'Status': 'healthy'}},
                                'Image': IMAGE, 'Config': {'Cmd': self.paper_command, 'Env': self.paper_env}}])
        return ''

    def service(self, name):
        if name == switch.AUTO_TIMER:
            return {'ActiveState': 'active'}
        return paper_service(self.action) if name == 'sessionquant.service' else {'ActiveState': 'inactive'}

    def probe(self, cd, container, **kwargs):
        self.cd.guard_calls += 1
        self.cd.events.append(('probe', container['Id'], kwargs))
        if self.cd.guard_error_at == self.cd.guard_calls:
            raise ValueError('POSITIONS')
        return {'status': 'READY', 'run_id': 'd' * 32}

    def execute(self, *, check_only=False):
        target = 'inspect-' + self.action if self.inspection else self.action
        with patch.object(switch, 'locked'), patch.object(switch, 'prerequisites', return_value=(target, IMAGE, HEAD)), \
                patch.object(switch, 'check_route'), patch.object(switch, 'check_inspection_plan'), patch.object(switch, 'paper_database'), \
                patch.object(switch, 'service', side_effect=self.service), patch.object(switch, 'run', side_effect=self.command), \
                patch.object(switch, 'shutdown_probe', side_effect=self.probe), patch('builtins.print'):
            switch.transition(self.cd, check_only=check_only)

    def test_check_only_checks_runtime_without_timer_gate_stop_or_start(self):
        self.execute(check_only=True)
        self.assertEqual(self.commands, [])
        self.assertFalse(self.cd.GATE.exists())
        self.assertEqual([event[0] for event in self.cd.events if isinstance(event, tuple)], ['probe'])
        self.assertEqual(self.cd.guard_calls, 1)

    def test_main_passes_check_only_flag_after_host_and_source_checks(self):
        with patch.object(switch.os, 'geteuid', return_value=0), \
                patch.object(switch.os, 'uname', return_value=SimpleNamespace(nodename='sessionquant-paper')), \
                patch.object(switch.os, 'umask'), patch.object(switch.sys, 'argv', ['switch_to_paper.py', '--check-only']), \
                patch.object(switch, 'load_cd', return_value=self.cd), patch.object(switch, 'transition') as transition, \
                patch('builtins.print'):
            switch.main()
        transition.assert_called_once_with(self.cd, check_only=True)

    def test_failure_reports_only_fixed_phase_code_and_returncode(self):
        secret = 'SECRET_SENTINEL'
        failure = subprocess.CalledProcessError(1, ['docker', secret], output=secret,
                                                stderr='SQ_CHECK_FAILED=' + secret)
        with patch.object(switch, 'PHASE', 'PAPER_OFFLINE_CONFIG'):
            report = switch.describe_failure(failure)
        self.assertEqual(report, '전환 중단: 단계=PAPER_OFFLINE_CONFIG 검사=COMMAND_FAILED 종료코드=1')
        self.assertNotIn(secret, report)
        failure.stderr = 'SQ_CHECK_FAILED=PAPER_ADMIN_HASH_INVALID\n'
        with patch.object(switch, 'PHASE', 'PAPER_OFFLINE_CONFIG'):
            report = switch.describe_failure(failure)
        self.assertIn('검사=PAPER_ADMIN_HASH_INVALID 종료코드=1', report)
        self.assertNotIn(secret, report)

    def test_untrusted_exception_messages_and_timeout_payloads_are_not_reported(self):
        secret = 'SECRET_SENTINEL'
        for failure in (ValueError(secret), switch.TransitionError(secret),
                        subprocess.TimeoutExpired(['docker', secret], 30, output=secret, stderr=secret)):
            with self.subTest(kind=type(failure).__name__), patch.object(switch, 'PHASE', 'PAPER_OFFLINE_CONFIG'):
                report = switch.describe_failure(failure)
            self.assertNotIn(secret, report)
            self.assertIn('단계=PAPER_OFFLINE_CONFIG', report)
        self.assertIn('검사=COMMAND_TIMEOUT', report)

    def test_service_not_found_exit_one_is_still_rejected(self):
        output = 'LoadState=not-found\nActiveState=inactive\nSubState=dead\n'
        failure = subprocess.CalledProcessError(1, ['systemctl'], output=output)
        with patch.object(switch.subprocess, 'run', side_effect=failure) as process:
            with self.assertRaises(subprocess.CalledProcessError):
                switch.service('sessionquant-market-close.service')
        self.assertIs(process.call_args.kwargs['check'], True)

    def test_service_failure_keeps_exact_phase_and_makes_no_mutations(self):
        failure = subprocess.CalledProcessError(1, ['systemctl'], output='LoadState=not-found\n')
        with patch.object(switch.Path, 'exists', return_value=False), patch.object(switch.Path, 'is_symlink', return_value=False), \
                patch.object(switch, 'service', side_effect=failure), patch.object(switch, 'run') as command, patch('builtins.print'):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                switch.prerequisites(self.cd)
        self.assertEqual(switch.describe_failure(caught.exception),
                         '전환 중단: 단계=PAPER_SERVICE_MARKET_CLOSE 검사=COMMAND_FAILED 종료코드=1')
        command.assert_not_called()
        self.assertEqual(self.cd.events, [])

    def starts(self):
        return [args for args, _ in self.commands if args[:1] == ['systemctl']
                and args[1] in {'start', 'reload', 'restart'}]

    def test_success_uses_exact_live_id_and_waits_before_clearing_gate_and_reload(self):
        self.execute()
        events = self.cd.events
        stop = events.index(('stop', OLD_ID))
        clear = next(i for i, event in enumerate(events) if isinstance(event, tuple) and event[0] == 'clear')
        self.assertLess(stop, clear)
        probes = [event for event in events if isinstance(event, tuple) and event[0] == 'probe']
        self.assertEqual([event[1] for event in probes], [OLD_ID, OLD_ID])
        self.assertEqual(probes[1][2]['run_id'], 'd' * 32)
        self.assertEqual(probes[1][2]['gate_owner'], events[clear][1])
        self.assertFalse(self.cd.GATE.exists())
        self.assertEqual(self.starts(), [['systemctl', 'reload', 'sessionquant.service']])
        self.assertIn((['systemctl', 'reload', 'sessionquant.service'], 7500), self.commands)
        self.assertIn((['systemctl', 'disable', '--now', 'sessionquant-live-cd.timer'], 30), self.commands)
        self.assertFalse(any(args[:2] == ['systemctl', 'stop'] for args, _ in self.commands))

    def test_inactive_paper_service_is_started_without_restart(self):
        self.action = 'start'
        self.execute()
        self.assertEqual(self.starts(), [['systemctl', 'start', 'sessionquant.service']])

    def test_closed_calendar_selects_inspection_only_with_preflight(self):
        def command(args, **kwargs):
            if args[0] == 'git':
                return HEAD
            if 'image' in args:
                return IMAGE
            if args[-1] == '--startup':
                return '0'
            self.fail('예상하지 않은 요청')
        with patch.object(switch.Path, 'exists', return_value=False), patch.object(switch.Path, 'is_symlink', return_value=False), \
                patch.object(switch, 'service', side_effect=self.service), patch.object(switch, 'run', side_effect=command), \
                patch.object(switch, 'paper_database'), patch.object(switch, 'check_route'), \
                patch.object(switch, 'check_inspection_plan') as plan:
            self.assertEqual(switch.prerequisites(self.cd), ('inspect-reload', IMAGE, HEAD))
            plan.assert_called_once()
            plan.side_effect = switch.TransitionError('PAPER_INSPECTION_CONFIG')
            with self.assertRaisesRegex(switch.TransitionError, 'PAPER_INSPECTION_CONFIG'):
                switch.prerequisites(self.cd)
        self.assertEqual(self.cd.events, [])

    def prepare_weekend(self):
        self.inspection = True
        self.action = 'start'
        self.paper_command = list(switch.INSPECTION)
        self.paper_env.append('SQ_DASHBOARD_READ_ONLY=1')

    def test_weekend_starts_only_paper_view_after_live_exit_then_existing_timer(self):
        self.prepare_weekend()
        self.execute()
        events = self.cd.events
        self.assertLess(events.index(('stop', OLD_ID)), events.index('idle'))
        self.assertLess(events.index('idle'), events.index('inspection'))
        self.assertFalse(self.cd.GATE.exists())
        apps = [args for args, _ in self.commands if 'up' in args]
        self.assertEqual(len(apps), 1)
        self.assertIn('--no-deps', apps[0])
        self.assertIn('--no-build', apps[0])
        self.assertEqual(apps[0][-1], 'app')
        self.assertEqual(self.starts(), [['systemctl', 'start', 'sessionquant-storage-guard.timer'],
                                         ['systemctl', 'start', switch.AUTO_TIMER]])

    def test_weekend_failed_shutdown_does_not_touch_paper(self):
        self.prepare_weekend()
        self.cd.stop_error = True
        with self.assertRaisesRegex(ValueError, 'RUNTIME_STOP_NOT_CONFIRMED'):
            self.execute()
        self.assertTrue(self.cd.GATE.exists())
        self.assertNotIn('inspection', self.cd.events)
        self.assertEqual(self.starts(), [])

    def test_weekend_new_recovery_marker_blocks_start(self):
        self.prepare_weekend()
        self.cd.REVIEW.touch()
        with self.assertRaisesRegex(ValueError, 'LIVE_STOP_UNCONFIRMED'):
            self.execute()
        self.assertTrue(self.cd.REVIEW.exists())
        self.assertNotIn('inspection', self.cd.events)
        self.assertEqual(self.starts(), [])

    def test_weekend_does_not_resume_timer_if_response_missing(self):
        self.prepare_weekend()
        self.health = 'not ready'
        with self.assertRaisesRegex(ValueError, 'PAPER_HEALTH_UNCONFIRMED'):
            self.execute()
        self.assertNotIn(['systemctl', 'start', switch.AUTO_TIMER], self.starts())

    def test_weekend_requires_the_inspection_process_and_readonly_access(self):
        for command, readonly in ((switch.NORMAL, True), (switch.INSPECTION, False)):
            with self.subTest(command=command, readonly=readonly):
                self.paper_command = list(command)
                self.paper_env.append('SQ_DASHBOARD_READ_ONLY=' + str(int(readonly)))
                with patch.object(switch, 'run', side_effect=self.command):
                    with self.assertRaisesRegex(ValueError, 'PAPER_INSPECTION_UNCONFIRMED'):
                        switch.paper_app(self.cd, IMAGE, inspection=True)

    def test_busy_real_lock_causes_no_checks_or_mutations_and_closes_fd(self):
        with patch.object(switch.os, 'open', return_value=53), \
                patch.object(switch.os, 'fstat', return_value=SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0)), \
                patch.object(switch.fcntl, 'flock', side_effect=BlockingIOError), \
                patch.object(switch.os, 'close') as close, patch.object(switch, 'prerequisites') as prereq, \
                patch.object(switch, 'run') as run:
            with self.assertRaises(BlockingIOError):
                switch.transition(self.cd)
        close.assert_called_once_with(53)
        prereq.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.cd.events, [])

    def test_wrong_revision_account_or_ownership_never_disables_timer_or_stops(self):
        for mutation, error in (('revision', 'LIVE_REVISION_MISMATCH'), ('account', 'UNEXPECTED_ACCOUNT'),
                                ('ownership', 'RECOVERY_OWNER_MISMATCH')):
            with self.subTest(mutation=mutation):
                self.cd = FakeCD(Path(self.temp.name))
                self.cd.revision = HEAD if mutation == 'revision' else switch.REVISION
                self.cd.account = 2 if mutation == 'account' else 1
                self.cd.ownership_error = mutation == 'ownership'
                self.commands.clear()
                with self.assertRaisesRegex(ValueError, error):
                    self.execute()
                self.assertEqual(self.commands, [])
                self.assertFalse(self.cd.GATE.exists())

    def test_preexisting_gate_creation_failure_preserves_its_owner(self):
        original = '{"owner":"another-operation"}'
        self.cd.GATE.write_text(original)
        with self.assertRaises(FileExistsError):
            self.execute()
        self.assertEqual(self.cd.GATE.read_text(), original)
        self.assertEqual(self.starts(), [])
        self.assertFalse(any(isinstance(event, tuple) and event[0] in {'stop', 'clear'} for event in self.cd.events))

    def test_failed_stop_leaves_own_gate_and_never_starts_paper(self):
        self.cd.stop_error = True
        with self.assertRaisesRegex(ValueError, 'RUNTIME_STOP_NOT_CONFIRMED'):
            self.execute()
        self.assertTrue(self.cd.GATE.exists())
        self.assertEqual(self.starts(), [])
        self.assertFalse(any(isinstance(event, tuple) and event[0] == 'clear' for event in self.cd.events))

    def test_runtime_changed_or_fresh_guard_failure_clears_own_gate_without_stop(self):
        for change in ('identity', 'guard'):
            with self.subTest(change=change):
                self.cd = FakeCD(Path(self.temp.name))
                self.cd.change_runtime = change == 'identity'
                self.cd.guard_error_at = 2 if change == 'guard' else None
                with self.assertRaisesRegex(ValueError, 'LIVE_RUNTIME_CHANGED|POSITIONS'):
                    self.execute()
                self.assertFalse(self.cd.GATE.exists())
                self.assertFalse(any(isinstance(event, tuple) and event[0] == 'stop' for event in self.cd.events))
                self.assertTrue(any(isinstance(event, tuple) and event[0] == 'clear' for event in self.cd.events))
                self.assertEqual(self.starts(), [])

    def test_after_gate_rechecks_ownership_after_the_bounded_probe(self):
        old, unit = self.cd.owned_runtime()
        with patch.object(switch, 'shutdown_probe', return_value={'status': 'READY'}) as probe:
            result = switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        self.assertEqual(result, {'status': 'READY'})
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.cd.calls, 3)

    def test_after_gate_other_probe_failure_is_not_retried(self):
        old, unit = self.cd.owned_runtime()
        fail = subprocess.CalledProcessError(1, ['docker'], stderr='SQ_CHECK_FAILED=POSITIONS\n')
        with patch.object(switch, 'shutdown_probe', side_effect=fail) as probe:
            with self.assertRaises(subprocess.CalledProcessError):
                switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        probe.assert_called_once()

    def test_after_gate_timeout_does_not_stop_live(self):
        old, unit = self.cd.owned_runtime()
        failure = subprocess.CalledProcessError(1, ['docker'], stderr='SQ_CHECK_FAILED=RECONCILIATION_TIMEOUT\n')
        with patch.object(switch, 'shutdown_probe', side_effect=failure) as probe:
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        self.assertIn('RECONCILIATION_TIMEOUT', switch.describe_failure(caught.exception))
        probe.assert_called_once()
        self.assertNotIn(('stop', OLD_ID), self.cd.events)

    def test_changed_paper_image_after_stop_preserves_gate_and_does_not_start(self):
        self.paper_image = 'sha256:' + 'c' * 64
        with self.assertRaisesRegex(ValueError, 'PAPER_CHANGED_DURING_STOP'):
            self.execute()
        self.assertIn(('stop', OLD_ID), self.cd.events)
        self.assertTrue(self.cd.GATE.exists())
        self.assertEqual(self.starts(), [])

    def test_healthy_inspection_dashboard_is_not_reported_as_operating(self):
        self.paper_command = ['python', '-m', 'sessionquant.inspection_dashboard']
        with self.assertRaisesRegex(ValueError, 'PAPER_OPERATING_NOT_CONFIRMED'):
            self.execute()

    def test_healthy_readonly_operating_command_is_not_accepted(self):
        self.paper_env = ['SQ_DASHBOARD_READ_ONLY=1']
        with self.assertRaisesRegex(ValueError, 'PAPER_READ_ONLY'):
            self.execute()

    def test_dashboard_health_without_fresh_waiting_engine_is_not_success(self):
        with patch.object(self.cd, 'run', return_value='STALE'):
            with self.assertRaisesRegex(switch.TransitionError, 'PAPER_ENGINE_WAITING_UNCONFIRMED'):
                self.execute()

    def test_healthy_dashboard_without_protected_shared_access_is_not_accepted(self):
        self.paper_env = ['SQ_DASHBOARD_ACCESS=admin']
        with self.assertRaisesRegex(switch.TransitionError, 'PAPER_AUTHENTICATION_UNCONFIRMED'):
            self.execute()

    def test_wrong_route_image_or_operating_window_prevents_mutation(self):
        address = 'sessionquant-paper.tailf05449.ts.net:8443'
        for fault in ('route', 'image', 'calendar'):
            with self.subTest(fault=fault):
                calls = []
                def command(args, **kwargs):
                    calls.append(args)
                    if args[0] == 'tailscale':
                        return json.dumps({'AllowFunnel': {address: True},
                            'Web': {address: {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:' + ('8503' if fault == 'route' else '8501')}}}}})
                    if args[0] == 'git':
                        return HEAD
                    if 'image' in args:
                        return IMAGE
                    return '899' if fault == 'calendar' else '3600'
                with patch.object(switch.Path, 'exists', return_value=False), patch.object(switch.Path, 'is_symlink', return_value=False), \
                        patch.object(switch, 'service', side_effect=self.service), patch.object(switch, 'run', side_effect=command), \
                        patch.object(switch, 'paper_database'), patch.object(self.cd, 'build_info',
                            return_value={'source': 'reviewed_archive', 'revision': '3' * 40 if fault == 'image' else HEAD}):
                    with self.assertRaisesRegex(switch.TransitionError, 'PAPER_ROUTE_MISMATCH|PAPER_IMAGE_REVISION_MISMATCH|PAPER_OPERATING_WINDOW_CLOSED'):
                        switch.prerequisites(self.cd)
                self.assertFalse(any(args[:1] == ['systemctl'] for args in calls))
                self.assertEqual(self.cd.events, [])

    def test_paper_service_definition_must_use_existing_start_script(self):
        for action in ('start', 'reload'):
            self.assertEqual(switch.paper_action(paper_service(action)), action)
        for mutation in ('ExecStart', 'ExecReload'):
            value = paper_service()
            value[mutation] = '{ path=/tmp/unreviewed.sh ; argv[]=/tmp/unreviewed.sh ; }'
            with self.assertRaises(switch.TransitionError):
                switch.paper_action(value)
        value = paper_service()
        value['ActiveState'], value['SubState'] = 'activating', 'start'
        with self.assertRaisesRegex(switch.TransitionError, 'PAPER_SERVICE_BUSY'):
            switch.paper_action(value)

    def test_main_rejects_wrong_user_or_host_before_loading_or_mutating(self):
        for uid, host in ((1000, 'sessionquant-paper'), (0, 'other-host')):
            with self.subTest(uid=uid, host=host), patch.object(switch.os, 'geteuid', return_value=uid), \
                    patch.object(switch.os, 'uname', return_value=SimpleNamespace(nodename=host)), \
                    patch.object(switch, 'load_cd') as load, patch.object(switch, 'transition') as transition:
                with self.assertRaisesRegex(switch.TransitionError, 'WRONG_HOST_OR_USER'):
                    switch.main()
                load.assert_not_called()
                transition.assert_not_called()

    def test_dependency_hash_mismatch_prevents_import(self):
        release = Path(self.temp.name) / 'release'
        directory = release / 'deploy/gcp'
        directory.mkdir(parents=True)
        (directory / 'guard.py').write_text('tampered dependency')
        with patch.object(switch, 'RELEASE', release), patch.object(switch, 'HASHES', {'guard.py': '0' * 64}), \
                patch.object(switch, 'secure'), patch.object(switch.importlib.util, 'spec_from_file_location') as importer:
            with self.assertRaisesRegex(switch.TransitionError, 'RELEASE_HASH_MISMATCH'):
                switch.load_cd()
            importer.assert_not_called()

    def test_paper_database_or_namespace_change_is_rejected_before_offline_probe(self):
        for fault in ('database_image', 'namespace'):
            with self.subTest(fault=fault):
                env = {'SQ_DB_NAMESPACE': 'paper-original'}
                plan = {'services': {'app': {'environment': env},
                                     'db': {'image': 'mysql:8.4', 'environment': {'MYSQL_DATABASE': 'sessionquant'}}}}
                database = {'State': {'Running': True, 'Health': {'Status': 'healthy'}}, 'Image': 'mysql-image',
                            'Config': {'Labels': {'com.docker.compose.config-hash': 'expected-hash'}}}
                previous = {'State': {'Running': False}, 'Image': IMAGE,
                            'Config': {'Env': ['SQ_DB_NAMESPACE=' + ('changed' if fault == 'namespace' else 'paper-original')]}}
                def command(args, **kwargs):
                    if args[-3:] == ['config', '--format', 'json']:
                        return json.dumps(plan)
                    if args[-2:] == ['inspect', 'sessionquant-db-1']:
                        return json.dumps([database])
                    if args[-3:] == ['config', '--hash', 'db']:
                        return 'db expected-hash'
                    if 'image' in args:
                        return 'new-mysql-image' if fault == 'database_image' else 'mysql-image'
                    if args[-2:] == ['inspect', 'sessionquant-app-1']:
                        return json.dumps([previous])
                    self.fail('예상하지 않은 명령: ' + repr(args))
                with patch.object(switch, 'run', side_effect=command), patch.object(self.cd, 'run') as offline:
                    with self.assertRaisesRegex(switch.TransitionError, 'PAPER_DATABASE_WOULD_CHANGE|PAPER_CONFIGURATION_CHANGED'):
                        switch.paper_database(self.cd, IMAGE)
                    offline.assert_not_called()

    def test_compose_rendered_environment_is_decoded_exactly_once(self):
        original = {'ONE': '$', 'TWO': '$$', 'WORD': '$TOKEN', 'BRACED': '${TOKEN}',
                    'MIXED': 'x$$y$z', 'HASH': 'scrypt$' + '1' * 32 + '$' + '2' * 128}
        rendered = {key: value.replace('$', '$$') for key, value in original.items()}
        rendered['UNSET'] = None
        self.assertEqual(switch.compose_environment(rendered), original)
        self.assertIsNone(rendered['UNSET'])
        self.assertEqual(rendered['TWO'], '$$$$')

    def test_malformed_compose_environment_is_rejected_without_echoing_values(self):
        secret = 'SECRET_SENTINEL'
        for value in ('not-a-mapping', {'KEY': 123}, {1: 'value'}, {'KEY': '$' + secret},
                      {'KEY': '$$$'}, {'KEY': 'prefix$$valid$' + secret}):
            with self.subTest(kind=type(value).__name__):
                with self.assertRaisesRegex(switch.TransitionError, '^PAPER_COMPOSE_ENVIRONMENT_ENCODING$') as caught:
                    switch.compose_environment(value)
                self.assertNotIn(secret, str(caught.exception))

    def test_real_compose_config_preserves_quoted_literal_dollars_without_daemon(self):
        directory = Path(self.temp.name)
        original = {'ONE': '$', 'TWO': '$$', 'WORD': '$TOKEN', 'BRACED': '${TOKEN}',
                    'MIXED': 'x$$y$z', 'HASH': 'scrypt$' + '1' * 32 + '$' + '2' * 128}
        (directory / 'values.env').write_text(''.join(key + "='" + value + "'\n" for key, value in original.items()))
        compose = directory / 'compose.yaml'
        compose.write_text('services:\n  app:\n    image: scratch\n    env_file: ./values.env\n')
        try:
            result = subprocess.run(['docker', 'compose', '-f', str(compose), 'config', '--format', 'json'],
                                    check=True, text=True, capture_output=True, timeout=15)
        except FileNotFoundError:
            self.skipTest('로컬 Docker CLI가 없습니다.')
        rendered = json.loads(result.stdout)['services']['app']['environment']
        self.assertEqual(switch.compose_environment(rendered), original)


class EmbeddedConfigTests(unittest.TestCase):
    def probe(self, overrides=None):
        environment = {'SQ_DASHBOARD_ACCESS': 'shared',
                       'SQ_DASHBOARD_ADMIN_HASH': 'scrypt$' + '1' * 32 + '$' + '2' * 128,
                       'SQ_MYSQL_PORT': '3306', 'SQ_MYSQL_PASSWORD': 'SECRET_SENTINEL'}
        environment.update(overrides or {})
        config_module = ModuleType('sessionquant.session_config')
        config_module.load_session_config = lambda path: SimpleNamespace(
            environment=os.environ.get('SQ_ENVIRONMENT', 'PAPER_LOCAL'), database_backend='mysql',
            source='toss', db_path='paper.db')
        database_module = ModuleType('sessionquant.database.config')
        database_module.MySQLConfig = SimpleNamespace(from_env=lambda: SimpleNamespace(
            environment=None, host='127.0.0.1', port=int(os.environ['SQ_MYSQL_PORT']),
            database='sessionquant', namespace='original'))
        database_module.namespace_for = lambda *args: 'paper_local_original'
        access_module = ModuleType('sessionquant.dashboard.access')
        access_module.shared_dashboard = lambda: os.environ.get('SQ_DASHBOARD_ACCESS') == 'shared'
        access_module.protected = lambda: True
        access_module.credential = lambda: os.environ.get('SQ_DASHBOARD_ADMIN_HASH', '')
        dashboard_module = ModuleType('sessionquant.dashboard')
        dashboard_module.access = access_module
        modules = {'sessionquant.session_config': config_module, 'sessionquant.database.config': database_module,
                   'sessionquant.dashboard': dashboard_module, 'sessionquant.dashboard.access': access_module}
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with patch.dict(sys.modules, modules), patch.dict(os.environ, {}, clear=True), \
                patch.object(sys, 'stdin', io.StringIO(json.dumps({'environment': environment, 'database': 'sessionquant'}))), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                exec(compile(switch.PAPER_CONFIG, '<paper-offline-probe>', 'exec', optimize=2), {'__name__': '__main__'})
            except SystemExit as error:
                code = error.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_valid_shared_mysql_configuration_passes_with_optimization_enabled(self):
        self.assertEqual(self.probe(), (0, 'PAPER_CONFIG_OK\n', ''))

    def test_invalid_mode_hash_port_and_environment_return_safe_precise_codes(self):
        for overrides, expected in (
            ({'SQ_DASHBOARD_ACCESS': 'admin'}, 'PAPER_ACCESS_NOT_SHARED'),
            ({'SQ_DASHBOARD_ADMIN_HASH': 'SECRET_SENTINEL'}, 'PAPER_ADMIN_HASH_INVALID'),
            ({'SQ_MYSQL_PORT': '13306'}, 'PAPER_DB_PORT_MISMATCH'),
            ({'SQ_ENVIRONMENT': 'LIVE_LOCAL'}, 'PAPER_ENVIRONMENT_MISMATCH'),
            ({'SQ_DASHBOARD_READ_ONLY': '1'}, 'PAPER_READ_ONLY'),
        ):
            with self.subTest(expected=expected):
                code, stdout, stderr = self.probe(overrides)
                self.assertEqual((code, stdout, stderr), (1, '', 'SQ_CHECK_FAILED=' + expected + '\n'))
                self.assertNotIn('SECRET_SENTINEL', stdout + stderr)


if __name__ == '__main__':
    unittest.main()
