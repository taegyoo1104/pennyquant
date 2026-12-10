"""일회성 전환의 실패 경계를 검사합니다. Docker·systemd·외부 API는 호출하지 않습니다."""
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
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
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cd = FakeCD(Path(self.temp.name))
        self.commands = []
        self.action = 'reload'
        self.paper_image = IMAGE
        self.paper_command = list(switch.NORMAL)
        self.paper_env = ['SQ_DASHBOARD_ACCESS=shared', 'SQ_DASHBOARD_ADMIN_HASH=scrypt$' + '1' * 32 + '$' + '2' * 128]

    def command(self, args, *, timeout=30):
        self.commands.append((args, timeout))
        if args[:2] == ['git', '-C']:
            return HEAD
        if 'image' in args and 'inspect' in args:
            return self.paper_image
        if args[-2:] == ['inspect', 'sessionquant-app-1']:
            return json.dumps([{'State': {'Running': True, 'Health': {'Status': 'healthy'}},
                                'Image': IMAGE, 'Config': {'Cmd': self.paper_command, 'Env': self.paper_env}}])
        return ''

    def service(self, name):
        return paper_service(self.action) if name == 'sessionquant.service' else {'ActiveState': 'inactive'}

    def probe(self, cd, container, **kwargs):
        self.cd.guard_calls += 1
        self.cd.events.append(('probe', container['Id'], kwargs))
        if self.cd.guard_error_at == self.cd.guard_calls:
            raise ValueError('POSITIONS')
        return {'status': 'READY', 'run_id': 'd' * 32}

    def execute(self):
        with patch.object(switch, 'locked'), patch.object(switch, 'prerequisites', return_value=(self.action, IMAGE, HEAD)), \
                patch.object(switch, 'service', side_effect=self.service), patch.object(switch, 'run', side_effect=self.command), \
                patch.object(switch, 'shutdown_probe', side_effect=self.probe), patch('builtins.print'):
            switch.transition(self.cd)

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

    def test_after_gate_retries_only_wait_for_new_reconciliation(self):
        old, unit = self.cd.owned_runtime()
        wait = subprocess.CalledProcessError(1, ['docker'], stderr='SQ_CHECK_FAILED=WAIT_POST_GATE_RECONCILIATION\n')
        with patch.object(switch, 'shutdown_probe', side_effect=[wait, {'status': 'READY'}]) as probe, \
                patch.object(switch.time, 'sleep') as sleep:
            result = switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        self.assertEqual(result, {'status': 'READY'})
        self.assertEqual(probe.call_count, 2)
        sleep.assert_called_once()
        self.assertEqual(self.cd.calls, 3)

    def test_after_gate_other_probe_failure_is_not_retried(self):
        old, unit = self.cd.owned_runtime()
        fail = subprocess.CalledProcessError(1, ['docker'], stderr='SQ_CHECK_FAILED=POSITIONS\n')
        with patch.object(switch, 'shutdown_probe', side_effect=fail) as probe, patch.object(switch.time, 'sleep') as sleep:
            with self.assertRaises(subprocess.CalledProcessError):
                switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        probe.assert_called_once()
        sleep.assert_not_called()

    def test_after_gate_timeout_does_not_stop_live(self):
        old, unit = self.cd.owned_runtime()
        with patch.object(switch.time, 'monotonic', side_effect=[0, 91]), patch.object(switch, 'shutdown_probe') as probe:
            with self.assertRaisesRegex(switch.TransitionError, 'POST_GATE_RECONCILIATION_TIMEOUT'):
                switch.after_gate(self.cd, old, unit, 'd' * 32, 'owner', '2026-12-10T14:00:00+00:00')
        probe.assert_not_called()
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
                    return '0' if fault == 'calendar' else '3600'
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


if __name__ == '__main__':
    unittest.main()
