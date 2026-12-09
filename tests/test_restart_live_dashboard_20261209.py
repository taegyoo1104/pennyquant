"""관리 화면 복구의 잠금·게이트·원장·시작 검증을 운영 접근 없이 검사합니다."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone, timedelta
import copy
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location('restart_live_dashboard', Path(__file__).resolve().parents[1] / 'deploy/gcp/restart_live_dashboard_20261209.py')
m = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)
NOW = datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc)
ACCOUNT = 1
REV = m.REV
IMAGE = 'sha256:' + 'b'*64
m.IMAGE = IMAGE
CONFIG = {'live.env': b'SAFE_VALUE=fixture\n', 'live-db.env': b'fixed-db-config', 'live/strategy.yaml': b'fixed-strategy'}


def report():
    return {'account_seq': ACCOUNT, 'account_verified': True, 'reconciled': True,
            'commission_verified': True, 'storage_ready': True, 'live_orders_enabled': False,
            'managed_positions': {}, 'buy_blockers': [], 'checked_at': NOW.isoformat()}


def ledger():
    trade = {'account_seq': ACCOUNT, 'mode': 'live', 'running': False,
             'pending_manual_sells_type': 'ARRAY', 'pending_manual_sells_count': 0,
             'run_id': 'old-trade-session', 'status': 'WAITING', 'armed': True,
             'draining': False, 'started_at': NOW.isoformat(), 'heartbeat': NOW.isoformat()}
    portfolio = {'account_seq': ACCOUNT, 'mode': 'live', 'version': 2, 'cancel_requests_type': 'ARRAY',
                 'cancel_requests_count': 0, 'positions_type': 'OBJECT', 'positions_count': 0,
                 'exit_intents_type': 'OBJECT', 'exit_intents_count': 0,
                 'orders_type': 'OBJECT', 'orders_count': 1, 'statuses': ['filled']}
    broker = {'account_seq': ACCOUNT, 'baseline_type': 'OBJECT', 'baseline_count': 0,
              'halt_reasons_type': 'ARRAY', 'halt_reasons_count': 0,
              'entry_blockers_type': 'ARRAY', 'entry_blockers_count': 0,
              'orders_type': 'OBJECT', 'orders_count': 1, 'statuses': ['FILLED']}
    adapter = {'mode': 'live', 'positions_type': 'OBJECT', 'positions_count': 0,
               'halt_reasons_type': 'ARRAY', 'halt_reasons_count': 0,
               'entry_blockers_type': 'ARRAY', 'entry_blockers_count': 0,
               'reconciled': True, 'observed_at': NOW.isoformat()}
    return dict(zip(m.NAMES, (trade, portfolio, broker, adapter)))


class GuardsTests(unittest.TestCase):
    def setUp(self):
        self.clock = mock.patch.object(m, 'now', return_value=NOW); self.clock.start(); self.addCleanup(self.clock.stop)

    def test_only_empty_preflight_blockers_are_allowed(self):
        for blockers in ([],):
            candidate = report(); candidate['buy_blockers'] = blockers; m.validate_report(candidate)
        for blockers in (['unknown blocker'], ['obsolete expiry'], ['other', 'other']):
            candidate = report(); candidate['buy_blockers'] = blockers
            with self.subTest(blockers=blockers), self.assertRaisesRegex(ValueError, 'REQUIRES_REVIEW'):
                m.validate_report(candidate)

    def test_freshness_identity_and_order_safety_are_mandatory(self):
        changes = [('account_seq', True), ('live_orders_enabled', True), ('managed_positions', {'AAPL': 1}),
                   ('storage_ready', False), ('checked_at', (NOW - timedelta(seconds=91)).isoformat()),
                   ('checked_at', (NOW + timedelta(seconds=1)).isoformat())]
        for key, value in changes:
            candidate = report(); candidate[key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                m.validate_report(candidate)

    def test_empty_live_ledger_with_terminal_history_is_accepted(self):
        m.validate_ledger(ledger(), ACCOUNT)

    def test_legacy_missing_manual_sells_are_empty_but_malformed_values_are_not(self):
        for missing in (None, 'NULL'):
            candidate = ledger(); trade = candidate[m.NAMES[0]]
            trade['pending_manual_sells_type'] = missing; trade['pending_manual_sells_count'] = None
            m.validate_ledger(candidate, ACCOUNT)
        for kind, count in ((None, 1), ('OBJECT', 0), ('STRING', 0), ('ARRAY', 1)):
            candidate = ledger(); trade = candidate[m.NAMES[0]]
            trade['pending_manual_sells_type'] = kind; trade['pending_manual_sells_count'] = count
            with self.subTest(kind=kind, count=count), self.assertRaisesRegex(ValueError, 'PENDING_MANUAL_SELLS'):
                m.validate_ledger(candidate, ACCOUNT)

    def test_same_image_recovery_never_downgrades_newer_capital_schema(self):
        for key, value in (('version', 3), ('version', True), ('capital_revision', 1), ('capital_type', 'OBJECT')):
            candidate = ledger(); candidate[m.NAMES[1]][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'NEWER_PORTFOLIO_STATE_PRESENT'):
                m.validate_ledger(candidate, ACCOUNT,previous=True)

    def test_newer_capital_checkpoint_stops_old_image_before_preflight(self):
        rows = '\n'.join(name+'\t'+json.dumps(value) for name,value in ledger().items())
        with mock.patch.object(m, 'sql', side_effect=['known', rows, '1']), self.assertRaisesRegex(ValueError, 'NEWER_CAPITAL_STATE_PRESENT'):
            m.read_ledger(ACCOUNT,previous=True)

    def test_actions_baseline_and_nonterminal_orders_are_all_rejected(self):
        cases = [(0, 'running', True), (0, 'pending_manual_sells_count', 1),
                 (1, 'cancel_requests_count', 1), (1, 'cancel_requests_type', None),
                 (1, 'positions_count', 1), (1, 'exit_intents_count', 1),
                 (1, 'statuses', ['accepted']), (2, 'baseline_count', 1),
                 (2, 'statuses', ['NEW']), (2, 'entry_blockers_count', 1),
                 (3, 'halt_reasons_count', 1),
                 (3, 'reconciled', False), (0, 'account_seq', ACCOUNT + 1)]
        for row, key, value in cases:
            candidate = ledger(); candidate[m.NAMES[row]][key] = value
            with self.subTest(row=row, key=key, value=value), self.assertRaises(ValueError):
                m.validate_ledger(candidate, ACCOUNT)

    def test_reconciliation_timestamp_cannot_be_stale_or_future(self):
        for offset in (-91, 1):
            candidate = ledger(); candidate[m.NAMES[3]]['observed_at'] = (NOW + timedelta(seconds=offset)).isoformat()
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, 'STALE_RECONCILIATION'):
                m.validate_ledger(candidate, ACCOUNT)

    def test_fixed_rows_and_hex_namespace_prevent_ambiguous_or_injected_queries(self):
        namespace = "scope' OR 1=1 --"
        rows = '\n'.join(name + '\t' + json.dumps(value) for name, value in ledger().items())
        query_mock = mock.Mock(side_effect=[namespace, rows, '0'])
        with mock.patch.object(m, 'sql', query_mock):
            self.assertEqual(m.read_ledger(ACCOUNT,previous=True), ledger())
        query = query_mock.call_args_list[1].args[0]
        self.assertIn('namespace=0x' + namespace.encode().hex(), query)
        self.assertNotIn(namespace, query)
        self.assertIn('LIMIT 5', query)
        for bad in ('\n'.join(rows.splitlines()[:3]), rows + '\n' + rows.splitlines()[0]):
            query_mock.side_effect = [namespace, bad]
            with mock.patch.object(m, 'sql', query_mock), self.assertRaisesRegex(ValueError, 'MISSING_LEDGER_ROWS'):
                m.read_ledger(ACCOUNT)

    def test_gate_cannot_be_cleared_by_another_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            gate = Path(directory) / 'gate.json'; gate.write_text('{"owner":"other"}')
            with mock.patch.object(m, 'GATE', gate):
                with self.assertRaisesRegex(ValueError, 'GATE_OWNER_CHANGED'):
                    m.clear_gate('ours')
            self.assertTrue(gate.exists())


class StartedRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.etc = Path(self.temp.name)
        self.owner = 'b' * 32
        (self.etc / 'live-recovery-required').write_text(json.dumps({'run_id': self.owner, 'image_id': IMAGE}))
        self.container = {'State': {'Running': True}, 'Image': IMAGE,
            'Config': {'Cmd': ['python','-m','sessionquant','live-strategy','--config','/app/live-config/strategy.yaml',
                             '--execute','--acknowledge-live-orders','--confirm-account-seq',str(ACCOUNT),'--port','8503'],
                       'Labels': {'sessionquant.manual_run': self.owner}, 'Env': ['SAFE_VALUE=fixture']}}
        self.state = ledger(); self.state[m.NAMES[0]]['run_id'] = 'new-trade-session'
        self.command_mock = mock.Mock(side_effect=self.run_command)
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        for name, value in [('ETC', self.etc), ('DOCKER', ['docker']), ('run', self.command_mock), ('now', mock.Mock(return_value=NOW)),
                            ('configuration', mock.Mock(return_value=CONFIG)),
                            ('candidate_guard',mock.Mock()),('load_helper',mock.Mock()),
                            ('service', mock.Mock(return_value={'ActiveState':'active','MainPID':'1','InvocationID':'new',
                                'Transient':'yes','Restart':'no','RemainAfterExit':'no'})),
                            ('read_ledger', mock.Mock(side_effect=lambda account: self.state))]:
            self.stack.enter_context(mock.patch.object(m, name, value))
        self.health = mock.MagicMock(); self.health.__enter__.return_value = self.health
        self.health.status = 200; self.health.read.return_value = b'ok'
        self.stack.enter_context(mock.patch.object(m, 'urlopen', return_value=self.health))

    def run_command(self, args):
        if args[:2] == ['docker', 'inspect']: return json.dumps([self.container])
        if args[:2] == ['docker', 'exec']: return json.dumps({'revision': REV, 'source': 'reviewed_archive'})
        raise AssertionError('Unexpected command')

    def verify(self):
        m.verify_started(IMAGE, ACCOUNT, {'run_id':'old-trade-session'}, {'run_id':'a'*32}, CONFIG, NOW)

    def test_new_matching_runtime_waiting_without_trading_is_accepted(self):
        self.verify()

    def test_wrong_image_account_or_reused_owner_is_rejected(self):
        original = copy.deepcopy(self.container)
        for mutation in ('image', 'account', 'owner'):
            self.container = copy.deepcopy(original)
            if mutation == 'image': self.container['Image'] = 'sha256:unexpected'
            if mutation == 'account': self.container['Config']['Cmd'][9] = str(ACCOUNT + 1)
            if mutation == 'owner': self.container['Config']['Labels']['sessionquant.manual_run'] = 'a' * 32
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, 'RUNTIME_IDENTITY_MISMATCH'):
                self.verify()

    def test_running_trading_or_reused_session_cannot_pass_start_verification(self):
        for key, value in [('running', True), ('run_id', 'old-trade-session'), ('armed', False), ('draining', True)]:
            self.state = ledger(); self.state[m.NAMES[0]]['run_id'] = 'new-trade-session'
            self.state[m.NAMES[0]][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError): self.verify()

    def test_configuration_applied_environment_and_dashboard_health_are_required(self):
        with mock.patch.object(m, 'configuration', return_value={'changed': b'value'}):
            with self.assertRaisesRegex(ValueError, 'CONFIGURATION_CHANGED'): self.verify()
        self.container['Config']['Env'] = ['SAFE_VALUE=wrong']
        with self.assertRaisesRegex(ValueError, 'APPLIED_ENVIRONMENT_MISMATCH'): self.verify()
        self.container['Config']['Env'] = ['SAFE_VALUE=fixture']; self.health.status = 503
        with self.assertRaisesRegex(ValueError, 'DASHBOARD_NOT_READY'): self.verify()

    def test_new_runtime_cannot_finish_recovery_with_adapter_blockers(self):
        self.state[m.NAMES[3]]['entry_blockers_count'] = 1
        with self.assertRaisesRegex(ValueError, 'NEW_ADAPTER_BLOCKED'):
            self.verify()


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name); self.etc = self.base/'etc'; (self.etc/'live').mkdir(parents=True)
        self.gate = self.etc/'live/cd-maintenance.json'; self.recovery = self.base/'recovery'
        self.old_marker = json.dumps({'status':'REVIEW_REQUIRED','run_id':'a'*32,'image_id':m.OLD_IMAGE}).encode()
        (self.etc/'live-recovery-required').write_bytes(self.old_marker)
        
        self.events = []; self.held = set(); self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.helper = SimpleNamespace(validate_environment=mock.Mock())
        original_gate, original_clear = m.create_gate, m.clear_gate
        def gate(owner, rev):
            self.events.append('gate'); self.assertTrue({'live-cd','cd','lifecycle'} <= self.held)
            self.assertTrue((self.etc/'live-recovery-required').exists())
            original_gate(owner, rev)
        def clear(owner):
            self.events.append('clear'); original_clear(owner)
        self.patches = {'ETC': self.etc, 'GATE': self.gate, 'now': mock.Mock(return_value=NOW),
            'configuration': mock.Mock(return_value=CONFIG), 'fresh_preflight': mock.Mock(side_effect=self.fresh),
            'locks': self.locks, 'stopped_runtime': mock.Mock(),
            'image_and_handoff': mock.Mock(), 'check_off_hours':mock.Mock(), 'candidate_guard':mock.Mock(), 'databases': mock.Mock(return_value={'live':'db-id'}),
            'fresh_backup': mock.Mock(side_effect=lambda helper: self.events.append('backup') or '/backup.sql.gz'),
            'prepare_checked_runner': mock.Mock(side_effect=lambda archive, ids: (archive/'checked-runner.py', archive/'database.json')),
            'read_ledger': mock.Mock(return_value=ledger()), 'private': mock.Mock(), 'private_directory': mock.Mock(),
            'create_gate': mock.Mock(side_effect=gate), 'clear_gate': mock.Mock(side_effect=clear),
            'start': mock.Mock(side_effect=self.start_runtime), 'verify_started': mock.Mock(side_effect=self.verify),
            'DATA': self.base}
        self.mocks = {name:self.stack.enter_context(mock.patch.object(m,name,value)) for name,value in self.patches.items()}
        self.stack.enter_context(mock.patch.object(m.os,'chown'))
        self.stack.enter_context(mock.patch('builtins.print'))

    @contextmanager
    def locks(self, names):
        self.events.append(('acquire', names)); self.held.update(names)
        try: yield (10,11,12,13,14)
        finally:
            self.events.append(('release', names)); self.held.difference_update(names)

    def fresh(self, descriptors, runner, receipt):
        self.assertEqual(descriptors,(10,11,12,13,14)); self.events.append('preflight')
        self.assertEqual(runner.parent, receipt.parent)
        self.assertTrue({'live-cd','cd','lifecycle','update','stop','backup','live-manual'} <= self.held)
        return report(), '/var/lib/sessionquant/live/reports/preflight-fixture.log'

    def start_runtime(self, image, account, runner, receipt):
        self.events.append('start'); self.assertEqual(self.held,{'live-cd','cd'}); self.assertTrue(self.gate.exists())
        self.assertFalse((self.etc/'live-recovery-required').exists())
        self.assertEqual(image,IMAGE); self.assertEqual(account,ACCOUNT)

    def verify(self, *args):
        self.events.append('verify'); self.assertEqual(self.held,{'live-cd','cd'}); self.assertTrue(self.gate.exists())

    def assert_archive_preserved(self):
        archives=list(self.recovery.glob('restart-*')); self.assertEqual(len(archives),1)
        self.assertEqual((archives[0]/'live-recovery-required').read_bytes(),self.old_marker)
        return archives[0]

    def test_success_orders_preflight_gate_marker_archival_launch_verification_and_clear(self):
        m.launch(self.helper)
        self.assertLess(self.events.index('backup'),self.events.index('preflight'))
        self.assertLess(self.events.index('gate'),self.events.index('start'))
        self.assertLess(self.events.index('start'),self.events.index('verify'))
        self.assertLess(self.events.index('verify'),self.events.index('clear'))
        self.assertFalse(self.gate.exists()); self.assertEqual(self.held,set())
        self.assertTrue((self.assert_archive_preserved()/'verified.json').exists())

    def test_fresh_preflight_failure_prevents_locks_gate_and_launch(self):
        self.mocks['fresh_preflight'].side_effect=ValueError('FRESH_PREFLIGHT_FAILED')
        with self.assertRaisesRegex(ValueError,'FRESH_PREFLIGHT_FAILED'): m.launch(self.helper)
        self.assertNotIn('start', self.events); self.assertFalse(self.gate.exists())
        self.mocks['start'].assert_not_called(); self.assertTrue((self.etc/'live-recovery-required').exists())

    def test_nonempty_ledger_prevents_gate_and_marker_archival(self):
        bad=ledger(); bad[m.NAMES[1]]['cancel_requests_count']=1; self.mocks['read_ledger'].return_value=bad
        with self.assertRaisesRegex(ValueError,'PENDING_CANCELLATIONS'): m.launch(self.helper)
        self.assertFalse(self.gate.exists()); self.assertTrue((self.etc/'live-recovery-required').exists())
        self.mocks['start'].assert_not_called()

    def test_backup_failure_does_not_start_preflight_or_move_marker(self):
        self.mocks['fresh_backup'].side_effect = ValueError('BACKUP_FAILED')
        with self.assertRaisesRegex(ValueError,'BACKUP_FAILED'): m.launch(self.helper)
        self.mocks['fresh_preflight'].assert_not_called()
        self.mocks['start'].assert_not_called()
        self.assertFalse(self.gate.exists())
        self.assertTrue((self.etc/'live-recovery-required').exists())

    def test_newer_schema_is_rejected_before_backup_or_preflight(self):
        bad = ledger(); bad[m.NAMES[1]]['version'] = 3
        self.mocks['read_ledger'].return_value = bad
        with self.assertRaisesRegex(ValueError,'NEWER_PORTFOLIO_STATE_PRESENT'): m.launch(self.helper)
        self.mocks['fresh_backup'].assert_not_called()
        self.mocks['fresh_preflight'].assert_not_called()
        self.assertTrue((self.etc/'live-recovery-required').exists())

    def test_start_failure_preserves_gate_and_both_archived_markers(self):
        self.mocks['start'].side_effect=ValueError('START_FAILED')
        with self.assertRaisesRegex(ValueError,'START_FAILED'): m.launch(self.helper)
        self.assertTrue(self.gate.exists()); self.assert_archive_preserved(); self.mocks['clear_gate'].assert_not_called()

    def test_verification_timeout_preserves_gate_and_old_evidence(self):
        self.mocks['verify_started'].side_effect=ValueError('NOT_READY')
        with mock.patch.object(m.time,'monotonic',side_effect=[0,200]):
            with self.assertRaisesRegex(ValueError,'START_VERIFICATION_FAILED'): m.launch(self.helper)
        self.assertTrue(self.gate.exists()); self.assert_archive_preserved(); self.mocks['clear_gate'].assert_not_called()


class InfrastructureTests(unittest.TestCase):
    def test_running_cd_or_existing_maintenance_prevents_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            etc = Path(directory)
            def states(unit=m.UNIT):
                return {'LoadState':'not-found'} if unit == m.UNIT else {'ActiveState':'active','SubState':'waiting'}
            with mock.patch.object(m, 'ETC', etc), mock.patch.object(m, 'service', side_effect=states):
                with self.assertRaisesRegex(ValueError, 'CD_MUST_BE_STOPPED'): m.stopped_runtime()
            (etc/'storage-blocked').touch()
            with mock.patch.object(m, 'ETC', etc), mock.patch.object(m, 'service', return_value={
                    'LoadState':'not-found','ActiveState':'inactive','SubState':'dead'}):
                with self.assertRaisesRegex(ValueError, 'MAINTENANCE_PRESENT'): m.stopped_runtime()

    def test_database_tag_change_prevents_compose_recreation(self):
        image = 'sha256:'+'a'*64
        db = {'Name':'/'+m.LIVE,'Id':'live-db-id','Image':image,
              'State':{'Running':True,'Health':{'Status':'healthy'},'StartedAt':'live-start'},
              'Config':{'Image':'mysql:8.4','Labels':{'com.docker.compose.project':'sessionquant-live',
                        'com.docker.compose.service':'live-db','com.docker.compose.image':image,
                        'com.docker.compose.config-hash':'known'}},
              'Mounts':[{'Type':'bind','Source':'/var/lib/sessionquant/live/mysql','Destination':'/var/lib/mysql','RW':True}]}
        paper = {'Name':'/sessionquant-db-1','Id':'paper-db-id','Image':image,
                 'State':{'Running':True,'Health':{'Status':'healthy'},'StartedAt':'paper-start'}}
        helper = SimpleNamespace(compose_command=lambda root:['compose'],image_environment=lambda image:({},IMAGE))
        with mock.patch.object(m, 'run', side_effect=[json.dumps([db,paper]),image,'live-db known']):
            expected = {'/'+m.LIVE:{'id':'live-db-id','image':image,'started_at':'live-start'},
                        '/sessionquant-db-1':{'id':'paper-db-id','image':image,'started_at':'paper-start'}}
            self.assertEqual(m.databases(helper), expected)
        db['Config']['Labels']['com.docker.compose.image'] = 'sha256:'+'c'*64
        with mock.patch.object(m, 'run', side_effect=[json.dumps([db,paper]),image,'live-db known']):
            self.assertEqual(m.databases(helper), expected)
        with mock.patch.object(m, 'run', side_effect=[json.dumps([db,paper]),'sha256:'+'b'*64]):
            with self.assertRaisesRegex(ValueError, 'DATABASE_IMAGE_WOULD_CHANGE'): m.databases(helper)
        with mock.patch.object(m, 'run', side_effect=[json.dumps([db,paper]),image,'live-db changed']):
            with self.assertRaisesRegex(ValueError, 'DATABASE_WOULD_BE_RECREATED'): m.databases(helper)

    def test_fresh_backup_must_match_image_digest_and_gzip(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory); (data/'backups').mkdir()
            path = data/'backups/live-fixture.sql.gz'
            def backup(*args, **kwargs):
                path.write_bytes(gzip.compress(b'SQL fixture'))
                manifest = {'status':'LOCAL_ONLY','image_id':m.OLD_IMAGE,'database':'sessionquant_live',
                            'archive':path.name,'bytes':path.stat().st_size,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                Path(str(path)+'.json').write_text(json.dumps(manifest))
            helper = SimpleNamespace(compose_command=lambda root:['compose'],backup=backup)
            with mock.patch.object(m, 'DATA', data), mock.patch.object(m, 'private'):
                self.assertEqual(m.fresh_backup(helper),str(path))
            path.unlink()
            def corrupt(*args, **kwargs):
                backup(); path.write_bytes(b'broken gzip')
            helper.backup = corrupt
            with mock.patch.object(m, 'DATA', data), mock.patch.object(m, 'private'):
                with self.assertRaisesRegex(ValueError, 'BACKUP_MANIFEST_MISMATCH'): m.fresh_backup(helper)


class ExistingDatabaseRunnerTests(unittest.TestCase):
    def setUp(self):
        self.compose = ['docker','--host','unix:///var/run/docker.sock','compose',
                        '--project-name','sessionquant-live','-f',str(m.ROOT/'deploy/gcp/compose.live.yaml')]
        self.expected = {'/live':{'id':'fixed-id','image':'fixed-image','started_at':'fixed-start'}}
        self.helper = SimpleNamespace(compose_command=lambda root: self.compose)
        self.proxy = m.ExistingDatabaseProcess(self.helper, self.expected)
        self.up = self.compose+['up','-d','--wait','--wait-timeout','240','live-db']

    def test_database_up_is_only_verified_never_executed(self):
        with mock.patch.object(m, 'databases', return_value=self.expected) as inspect_db, \
             mock.patch.object(m.subprocess, 'run') as execute:
            result = self.proxy.run(self.up, env={'SQ_LIVE_IMAGE':IMAGE}, check=True, timeout=270,
                                    stdin=m.subprocess.DEVNULL)
        self.assertEqual(result.returncode,0)
        inspect_db.assert_called_once_with(self.helper)
        execute.assert_not_called()

    def test_restarted_or_replaced_database_cannot_be_accepted(self):
        for field in ('id','image','started_at'):
            changed = copy.deepcopy(self.expected); changed['/live'][field] = 'changed'
            with self.subTest(field=field), mock.patch.object(m, 'databases', return_value=changed), \
                 mock.patch.object(m.subprocess,'run') as execute:
                with self.assertRaisesRegex(ValueError,'DATABASE_CONTAINER_CHANGED'):
                    self.proxy.run(self.up, env={'SQ_LIVE_IMAGE':IMAGE})
                execute.assert_not_called()

    def test_unhealthy_database_or_image_mismatch_never_starts_database(self):
        with mock.patch.object(m,'databases',side_effect=ValueError('DATABASE_NOT_HEALTHY')), \
             mock.patch.object(m.subprocess,'run') as execute:
            with self.assertRaisesRegex(ValueError,'DATABASE_NOT_HEALTHY'):
                self.proxy.run(self.up,env={'SQ_LIVE_IMAGE':IMAGE})
            with self.assertRaisesRegex(ValueError,'DATABASE_ENVIRONMENT_CHANGED'):
                self.proxy.run(self.up,env={'SQ_LIVE_IMAGE':'changed'})
            execute.assert_not_called()

    def test_unexpected_compose_up_is_rejected_and_other_operations_delegate(self):
        for command in (self.compose+['up','-d','live-db'], self.up+['--force-recreate'],
                        ['docker','compose','up','live-app']):
            with self.subTest(command=command), mock.patch.object(m.subprocess,'run') as execute:
                with self.assertRaisesRegex(ValueError,'UNEXPECTED_DATABASE_START'):
                    self.proxy.run(command)
                execute.assert_not_called()
        with mock.patch.object(m.subprocess,'run',return_value='delegated') as execute:
            self.assertEqual(self.proxy.run(self.compose+['ps'],timeout=7),'delegated')
            execute.assert_called_once_with(self.compose+['ps'],timeout=7)
        self.assertIs(self.proxy.Popen,m.subprocess.Popen)
        self.assertIs(self.proxy.SubprocessError,m.subprocess.SubprocessError)

    def test_helper_arguments_keep_preflight_unarmed_and_runtime_confirmation_exact(self):
        preflight = m.helper_arguments('preflight',(10,11,12,13,14))
        self.assertNotIn('--execute',preflight)
        self.assertIn('10,11,12,13,14',preflight)
        self.assertEqual(m.helper_arguments('run'),['run','--deployment-root',str(m.ROOT),'--image',IMAGE,
            '--execute','--acknowledge-live-orders','--confirm-account-seq','1'])
        for action,locks in (('setup',None),('preflight',None),('run',(1,))):
            with self.subTest(action=action),self.assertRaises(ValueError):m.helper_arguments(action,locks)

    def test_runner_receipt_integrity_and_old_helper_remain_bound(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory); archive = data/'recovery'/('restart-20261209-'+'a'*32)
            archive.mkdir(parents=True)
            with mock.patch.object(m,'private'),mock.patch.object(m,'private_directory'):
                runner,receipt = m.prepare_checked_runner(archive,self.expected)
                self.assertEqual(runner.read_bytes(),Path(m.__file__).read_bytes())
                helper = SimpleNamespace(main=mock.Mock())
                with mock.patch.object(m,'DATA',data),mock.patch.object(m,'__file__',str(runner)), \
                     mock.patch.object(m,'load_helper',return_value=helper), mock.patch.object(m,'verify_image'), \
                     mock.patch.object(m,'databases',return_value=self.expected):
                    m.checked_helper('preflight',str(receipt),(10,11,12,13,14))
                    helper.main.assert_called_once_with(m.helper_arguments('preflight',(10,11,12,13,14)))
                    self.assertIsInstance(helper.subprocess,m.ExistingDatabaseProcess)
                    runner.write_bytes(b'changed')
                    with self.assertRaisesRegex(ValueError,'RUNNER_RECEIPT_MISMATCH'):
                        m.checked_helper('run',str(receipt))


class PreparationTests(unittest.TestCase):
    def archive(self, files):
        data=io.BytesIO()
        with tarfile.open(fileobj=data,mode='w') as archive:
            for name,content in files.items():
                info=tarfile.TarInfo(name); info.size=len(content)
                archive.addfile(info,io.BytesIO(content))
        data.seek(0)
        return data

    def test_archive_rejects_traversal_symlinks_and_excess_size(self):
        for name,kind in (('../escape',tarfile.REGTYPE),('/absolute',tarfile.REGTYPE),
                          ('symlink',tarfile.SYMTYPE),('hardlink',tarfile.LNKTYPE)):
            info=tarfile.TarInfo(name); info.type=kind
            with self.subTest(name=name),self.assertRaisesRegex(ValueError,'UNSAFE_SOURCE_ARCHIVE'):
                m.source_members(SimpleNamespace(getmembers=lambda:[info]))
        info=tarfile.TarInfo('large'); info.size=m.MAX_SOURCE_ARCHIVE+1
        with self.assertRaisesRegex(ValueError,'SOURCE_ARCHIVE_TOO_LARGE'):
            m.source_members(SimpleNamespace(getmembers=lambda:[info]))

    def test_verified_tree_is_immutable_and_tamper_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)/'releases'/REV
            @contextmanager
            def archive():
                yield self.archive({'deploy/gcp/helper.py':b'fixed source', 'README.md':b'fixed docs'})
            with mock.patch.object(m,'ROOT',root),mock.patch.object(m,'source_archive',archive), \
                 mock.patch.object(m,'run',return_value=REV),mock.patch.object(m,'load_helper'), \
                 mock.patch.object(m,'OWNER_UID',os.getuid()):
                m.prepare_source()
                self.assertEqual((root/'README.md').read_bytes(),b'fixed docs')
                m.prepare_source()
                (root/'README.md').write_bytes(b'operator modification')
                with self.assertRaisesRegex(ValueError,'RELEASE_CHANGED'):m.prepare_source()
                self.assertEqual((root/'README.md').read_bytes(),b'operator modification')

    def test_unknown_commit_does_not_export_source(self):
        with mock.patch.object(m,'run',return_value='a'*40),mock.patch.object(m,'source_archive') as archive:
            with self.assertRaisesRegex(ValueError,'SOURCE_COMMIT_MISMATCH'):m.prepare_source()
            archive.assert_not_called()

    def test_calendar_check_stdin_reaches_container_and_cannot_trade(self):
        with mock.patch.object(m,'guard_source',return_value='checked calendar'),mock.patch.object(m,'run') as command:
            m.check_off_hours(image=m.OLD_IMAGE,min_open_seconds=5400)
        args=command.call_args.args[0]
        self.assertIn('-i',args)
        self.assertIn('--network',args); self.assertIn('none',args)
        self.assertIn('--read-only',args); self.assertIn(m.OLD_IMAGE,args)
        self.assertIn('min_open_seconds=5400',args[-1])
        self.assertEqual(command.call_args.kwargs['input'],'checked calendar')

    def test_candidate_guard_allows_only_known_stale_snapshot_in_memory(self):
        helper=SimpleNamespace(compose_command=lambda root:['docker','compose'])
        source="def validate(state,*args,**kwargs):\n    return state['live_adapter_status']['entry_blockers']\ndef main():\n    pass\n"
        with mock.patch.object(m,'guard_source',return_value=source),mock.patch.object(m,'run') as command:
            m.candidate_guard(helper,'preflight','[]')
        namespace={}; exec(command.call_args.kwargs['input'],namespace)
        for blockers,expected in ((['conditional_orders_unverified'],[]),(['other'],['other']),
                                   (['conditional_orders_unverified','other'],['conditional_orders_unverified','other'])):
            state={'live_adapter_status':{'entry_blockers':blockers}}
            self.assertEqual(namespace['g'].validate(state),expected)
            self.assertEqual(state['live_adapter_status']['entry_blockers'],blockers)
        self.assertIn('--no-deps',command.call_args.args[0])
        self.assertNotIn('--execute',command.call_args.args[0])
        with mock.patch.object(m,'guard_source',return_value=source),mock.patch.object(m,'run') as command:
            m.candidate_guard(helper,'started',NOW.isoformat(),container=m.NAME)
        self.assertEqual(command.call_args.kwargs['input'],source)
        self.assertEqual(command.call_args.args[0][:len(m.DOCKER)+3],m.DOCKER+['exec','-i',m.NAME])

    def test_build_is_fixed_revision_and_never_changes_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            data=Path(directory)
            with mock.patch.object(m,'DATA',data),mock.patch.object(m,'private_directory'), \
                 mock.patch.object(m.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as build, \
                 mock.patch.object(m,'run',return_value=IMAGE):
                self.assertEqual(m.build_candidate(),IMAGE)
            args=build.call_args.args[0]
            self.assertIn('SQ_BUILD_REVISION='+REV,args)
            self.assertIn('SQ_BUILD_SOURCE=reviewed_archive',args)
            self.assertEqual(args[-1],str(m.ROOT))
            self.assertEqual(len(list((data/'recovery').glob('build-*.log'))),1)


if __name__ == '__main__': unittest.main(verbosity=2)
