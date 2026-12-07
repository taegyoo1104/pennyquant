"""관리 화면 복구의 잠금·게이트·원장·시작 검증을 운영 접근 없이 검사합니다."""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone, timedelta
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location('restart_live_dashboard', Path(__file__).resolve().parents[1] / 'deploy/gcp/restart_live_dashboard_20261207.py')
m = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)
NOW = datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc)
ACCOUNT = 12345
REV = '5e974a793e31f24ac5f78f42c178b99038579abc'
IMAGE = 'sha256:reviewed-image'
CONFIG = {'live.env': b'SAFE_VALUE=fixture\n', 'live-db.env': b'fixed-db-config', 'live/strategy.yaml': b'fixed-strategy'}


def report():
    return {'account_seq': ACCOUNT, 'account_verified': True, 'reconciled': True,
            'commission_verified': True, 'storage_ready': True, 'live_orders_enabled': False,
            'managed_positions': {}, 'buy_blockers': [m.EXPIRY], 'checked_at': NOW.isoformat()}


def ledger():
    trade = {'account_seq': ACCOUNT, 'mode': 'live', 'running': False,
             'pending_manual_sells_type': 'ARRAY', 'pending_manual_sells_count': 0,
             'run_id': 'old-trade-session', 'status': 'WAITING', 'armed': True,
             'draining': False, 'started_at': NOW.isoformat(), 'heartbeat': NOW.isoformat()}
    portfolio = {'account_seq': ACCOUNT, 'mode': 'live', 'cancel_requests_type': 'ARRAY',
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

    def test_changed_preflight_helper_is_never_imported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'helper.py'; path.write_text("raise RuntimeError('must not execute')")
            with mock.patch.object(m, 'private'):
                with self.assertRaisesRegex(ValueError, 'PREFLIGHT_HELPER_CHANGED'):
                    m.load_helper(path)

    def test_only_empty_or_exact_configuration_expiry_blocker_is_allowed(self):
        for blockers in ([], [m.EXPIRY]):
            candidate = report(); candidate['buy_blockers'] = blockers; m.validate_report(candidate)
        for blockers in (['unknown blocker'], [m.EXPIRY, 'other'], [m.EXPIRY, m.EXPIRY]):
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

    def test_actions_baseline_and_nonterminal_orders_are_all_rejected(self):
        cases = [(0, 'running', True), (0, 'pending_manual_sells_count', 1),
                 (1, 'cancel_requests_count', 1), (1, 'cancel_requests_type', None),
                 (1, 'positions_count', 1), (1, 'exit_intents_count', 1),
                 (1, 'statuses', ['accepted']), (2, 'baseline_count', 1),
                 (2, 'statuses', ['NEW']), (2, 'entry_blockers_count', 1),
                 (3, 'entry_blockers_count', 1), (3, 'halt_reasons_count', 1),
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
        p = SimpleNamespace(sql=mock.Mock(side_effect=[namespace, rows]))
        self.assertEqual(m.read_ledger(p, ACCOUNT), ledger())
        query = p.sql.call_args_list[-1].args[0]
        self.assertIn('namespace=0x' + namespace.encode().hex(), query)
        self.assertNotIn(namespace, query)
        self.assertIn('LIMIT 5', query)
        for bad in ('\n'.join(rows.splitlines()[:3]), rows + '\n' + rows.splitlines()[0]):
            p.sql.side_effect = [namespace, bad]
            with self.assertRaisesRegex(ValueError, 'MISSING_LEDGER_ROWS'):
                m.read_ledger(p, ACCOUNT)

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
        self.p = SimpleNamespace(DOCKER=['docker'], REV=REV, run=mock.Mock(side_effect=self.run_command))
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        for name, value in [('ETC', self.etc), ('now', mock.Mock(return_value=NOW)),
                            ('configuration', mock.Mock(return_value=CONFIG)),
                            ('service', mock.Mock(return_value={'ActiveState':'active','MainPID':'1','InvocationID':'new',
                                'Transient':'yes','Restart':'no','RemainAfterExit':'no'})),
                            ('read_ledger', mock.Mock(side_effect=lambda p, account: self.state))]:
            self.stack.enter_context(mock.patch.object(m, name, value))
        self.health = mock.MagicMock(); self.health.__enter__.return_value = self.health
        self.health.status = 200; self.health.read.return_value = b'ok'
        self.stack.enter_context(mock.patch.object(m, 'urlopen', return_value=self.health))

    def run_command(self, args):
        if args[:2] == ['docker', 'inspect']: return json.dumps([self.container])
        if args[:2] == ['docker', 'exec']: return json.dumps({'revision': REV, 'source': 'reviewed_archive'})
        raise AssertionError('Unexpected command')

    def verify(self):
        m.verify_started(self.p, IMAGE, ACCOUNT, {'run_id':'old-trade-session'}, {'run_id':'a'*32}, CONFIG, NOW)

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


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name); self.etc = self.base/'etc'; (self.etc/'live').mkdir(parents=True)
        self.gate = self.etc/'live/cd-maintenance.json'; self.recovery = self.base/'recovery'
        self.old_marker = json.dumps({'run_id':'a'*32,'image_id':IMAGE}).encode()
        (self.etc/'live-recovery-required').write_bytes(self.old_marker)
        (self.etc/'storage-blocked').write_bytes(b'original-storage-marker')
        self.events = []; self.held = set(); self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.p = SimpleNamespace(DOCKER=['docker'], LIVE='live-db', REV=REV, ROOT=self.base/'release', run=mock.Mock(side_effect=self.run_command))
        original_gate, original_clear = m.create_gate, m.clear_gate
        def gate(owner, rev):
            self.events.append('gate'); self.assertTrue({'live-cd','cd','lifecycle'} <= self.held)
            self.assertTrue((self.etc/'storage-blocked').exists()); self.assertTrue((self.etc/'live-recovery-required').exists())
            original_gate(owner, rev)
        def clear(owner):
            self.events.append('clear'); original_clear(owner)
        self.patches = {'ETC': self.etc, 'GATE': self.gate, 'now': mock.Mock(return_value=NOW),
            'configuration': mock.Mock(return_value=CONFIG), 'fresh_preflight': mock.Mock(side_effect=self.fresh),
            'locks': self.locks, 'service': mock.Mock(return_value={'LoadState':'not-found'}),
            'read_ledger': mock.Mock(return_value=ledger()), 'private': mock.Mock(),
            'create_gate': mock.Mock(side_effect=gate), 'clear_gate': mock.Mock(side_effect=clear),
            'start': mock.Mock(side_effect=self.start_runtime), 'verify_started': mock.Mock(side_effect=self.verify),
            'Path': self.path}
        self.mocks = {name:self.stack.enter_context(mock.patch.object(m,name,value)) for name,value in self.patches.items()}
        self.stack.enter_context(mock.patch.object(m.os,'chown'))
        self.stack.enter_context(mock.patch('builtins.print'))

    def path(self, value):
        if str(value) == '/opt/sessionquant/deploy/gcp/lifecycle_lock.sh':
            return SimpleNamespace(lstat=lambda:SimpleNamespace(st_uid=0,st_mode=0o100644),
                                   read_text=lambda:'/etc/sessionquant/live/cd-maintenance.json')
        if str(value) == '/var/lib/sessionquant/live/recovery': return self.recovery
        return Path(value)

    @contextmanager
    def locks(self, names):
        self.events.append(('acquire', names)); self.held.update(names)
        try: yield
        finally:
            self.events.append(('release', names)); self.held.difference_update(names)

    def run_command(self, args):
        if args[:2] == ['docker','ps']: return 'live-db\nsessionquant-db-1'
        if args[:3] == ['docker','image','inspect']: return IMAGE
        raise AssertionError('Unexpected command')

    def fresh(self, p, helper):
        self.assertEqual(self.held,set()); self.events.append('preflight')
        return report(), '/var/lib/sessionquant/live/reports/preflight-fixture.log'

    def start_runtime(self, p, image, account):
        self.events.append('start'); self.assertEqual(self.held,{'live-cd','cd'}); self.assertTrue(self.gate.exists())
        self.assertFalse((self.etc/'storage-blocked').exists()); self.assertFalse((self.etc/'live-recovery-required').exists())
        self.assertEqual(image,IMAGE); self.assertEqual(account,ACCOUNT)

    def verify(self, *args):
        self.events.append('verify'); self.assertEqual(self.held,{'live-cd','cd'}); self.assertTrue(self.gate.exists())

    def assert_archive_preserved(self):
        archives=list(self.recovery.glob('restart-*')); self.assertEqual(len(archives),1)
        self.assertEqual((archives[0]/'storage-blocked').read_bytes(),b'original-storage-marker')
        self.assertEqual((archives[0]/'live-recovery-required').read_bytes(),self.old_marker)
        return archives[0]

    def test_success_orders_preflight_gate_marker_archival_launch_verification_and_clear(self):
        m.launch(self.p,Path('/verified-helper.py'))
        self.assertEqual(self.events[0],'preflight')
        self.assertLess(self.events.index('gate'),self.events.index('start'))
        self.assertLess(self.events.index('start'),self.events.index('verify'))
        self.assertLess(self.events.index('verify'),self.events.index('clear'))
        self.assertFalse(self.gate.exists()); self.assertEqual(self.held,set())
        self.assertTrue((self.assert_archive_preserved()/'verified.json').exists())

    def test_fresh_preflight_failure_prevents_locks_gate_and_launch(self):
        self.mocks['fresh_preflight'].side_effect=ValueError('FRESH_PREFLIGHT_FAILED')
        with self.assertRaisesRegex(ValueError,'FRESH_PREFLIGHT_FAILED'): m.launch(self.p,Path('/helper.py'))
        self.assertEqual(self.events,[]); self.assertFalse(self.gate.exists())
        self.mocks['start'].assert_not_called(); self.assertTrue((self.etc/'storage-blocked').exists())

    def test_nonempty_ledger_prevents_gate_and_marker_archival(self):
        bad=ledger(); bad[m.NAMES[1]]['cancel_requests_count']=1; self.mocks['read_ledger'].return_value=bad
        with self.assertRaisesRegex(ValueError,'PENDING_CANCELLATIONS'): m.launch(self.p,Path('/helper.py'))
        self.assertFalse(self.gate.exists()); self.assertTrue((self.etc/'storage-blocked').exists())
        self.mocks['start'].assert_not_called()

    def test_start_failure_preserves_gate_and_both_archived_markers(self):
        self.mocks['start'].side_effect=ValueError('START_FAILED')
        with self.assertRaisesRegex(ValueError,'START_FAILED'): m.launch(self.p,Path('/helper.py'))
        self.assertTrue(self.gate.exists()); self.assert_archive_preserved(); self.mocks['clear_gate'].assert_not_called()

    def test_verification_timeout_preserves_gate_and_old_evidence(self):
        self.mocks['verify_started'].side_effect=ValueError('NOT_READY')
        with mock.patch.object(m.time,'monotonic',side_effect=[0,200]):
            with self.assertRaisesRegex(ValueError,'START_VERIFICATION_FAILED'): m.launch(self.p,Path('/helper.py'))
        self.assertTrue(self.gate.exists()); self.assert_archive_preserved(); self.mocks['clear_gate'].assert_not_called()


if __name__ == '__main__': unittest.main(verbosity=2)
