"""운영 VM에 접속하지 않고 로그 정책·백업·정보 노출 방지·표시 복원을 검증합니다."""
from contextlib import ExitStack, redirect_stdout
import gzip
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/gcp/recover_live_preflight_20261207.py'
SPEC = importlib.util.spec_from_file_location('live_preflight_recovery', SCRIPT)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)

IDENTITY_SQL = ('SELECT DATABASE(),@@datadir,@@log_bin,@@gtid_mode,@@binlog_format,'
                '@@binlog_expire_logs_auto_purge,@@persisted_globals_load,@@sync_binlog,@@innodb_flush_log_at_trx_commit')
IDENTITY = 'sessionquant_live\t/var/lib/mysql/\t1\tOFF\tROW\t1\t1\t1\t1'
SET_SQL = 'SET PERSIST binlog_transaction_compression=ON; SET PERSIST binlog_expire_logs_seconds=86400;'
VERIFY_SQL = ('SELECT @@SESSION.binlog_transaction_compression,@@GLOBAL.binlog_transaction_compression,'
              '@@GLOBAL.binlog_expire_logs_seconds,@@GLOBAL.sync_binlog,@@GLOBAL.innodb_flush_log_at_trx_commit')
CONSUMER_SQL = "SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE COMMAND LIKE 'Binlog Dump%'"


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.answers = {IDENTITY_SQL: IDENTITY, 'SHOW REPLICA STATUS': '', 'SHOW REPLICAS': '',
                        'SELECT COUNT(*) FROM mysql.slave_master_info': '0', CONSUMER_SQL: '0',
                        SET_SQL: '', VERIFY_SQL: '1\t1\t86400\t1\t1'}

    def apply(self):
        with mock.patch.object(module, 'sql', side_effect=self.answers.__getitem__) as sql:
            module.apply_policy()
            return [call.args[0] for call in sql.call_args_list]

    def test_only_expected_persistent_settings_are_written_after_checks(self):
        calls = self.apply()
        self.assertEqual(calls[-2:], [SET_SQL, VERIFY_SQL])
        writes = [value for value in calls if not value.startswith(('SELECT ', 'SHOW '))]
        self.assertEqual(writes, [SET_SQL])
        self.assertLess(calls.index(CONSUMER_SQL), calls.index(SET_SQL))

    def test_database_gtid_row_format_expiry_and_durability_prerequisites_are_required(self):
        fields = IDENTITY.split('\t')
        for index, value in enumerate(['other', '/wrong/', '0', 'ON', 'STATEMENT', '0', '0', '0', '2']):
            changed = fields.copy(); changed[index] = value
            self.answers[IDENTITY_SQL] = '\t'.join(changed)
            with self.subTest(index=index), mock.patch.object(module, 'sql', side_effect=self.answers.__getitem__) as sql:
                with self.assertRaisesRegex(ValueError, 'PRECONDITION_FAILED'):
                    module.apply_policy()
                self.assertFalse(any(call.args[0] == SET_SQL for call in sql.call_args_list))

    def test_replica_or_binlog_consumers_prevent_all_settings_changes(self):
        for key in ('SHOW REPLICA STATUS', 'SHOW REPLICAS',
                    'SELECT COUNT(*) FROM mysql.slave_master_info', CONSUMER_SQL):
            original = self.answers[key]; self.answers[key] = '1'
            with self.subTest(query=key), mock.patch.object(module, 'sql', side_effect=self.answers.__getitem__) as sql:
                with self.assertRaisesRegex(ValueError, 'REPLICATION_PRESENT'):
                    module.apply_policy()
                self.assertFalse(any(call.args[0] == SET_SQL for call in sql.call_args_list))
            self.answers[key] = original

    def test_verification_includes_new_session_compression_and_preserved_durability(self):
        for result in ('0\t1\t86400\t1\t1', '1\t0\t86400\t1\t1',
                       '1\t1\t604800\t1\t1', '1\t1\t86400\t0\t1', '1\t1\t86400\t1\t2'):
            self.answers[VERIFY_SQL] = result
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, 'VERIFICATION_FAILED'):
                self.apply()

    def test_sql_calls_launch_separate_mysql_clients_and_pass_queries_on_stdin(self):
        with mock.patch.object(module, 'run', return_value='ok') as run:
            module.sql(SET_SQL)
            module.sql(VERIFY_SQL)
        self.assertEqual(run.call_count, 2)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:6], module.DOCKER + ['exec', '-i', module.LIVE])
            self.assertIn('exec mysql', call.args[0][-1])
        self.assertEqual(run.call_args_list[0].kwargs['input'], SET_SQL + '\n')
        self.assertEqual(run.call_args_list[1].kwargs['input'], VERIFY_SQL + '\n')


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'verified.sql.gz'
        self.packed = gzip.compress(b'CREATE TABLE fixture (id INT);\n')
        self.path.write_bytes(self.packed)
        self.manifest = {'status': 'REMOTE_VERIFIED', 'database': 'sessionquant_live',
                         'archive': self.path.name, 'bytes': len(self.packed),
                         'sha256': hashlib.sha256(self.packed).hexdigest(),
                         'gcs': {'bytes': len(self.packed), 'generation': '123'},
                         'remote_manifest': {'generation': '124'}}
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(module, 'BACKUP', self.path))
        self.stack.enter_context(mock.patch.object(module, 'owned', side_effect=lambda path, *args: path.stat()))

    def check(self):
        Path(str(self.path) + '.json').write_text(json.dumps(self.manifest))
        module.check_backup()

    def test_matching_local_and_remote_manifest_and_gzip_are_accepted(self):
        self.check()

    def test_archive_corruption_is_rejected_before_preflight(self):
        self.path.write_bytes(self.packed + b'corrupt')
        with self.assertRaisesRegex(ValueError, 'BACKUP_NOT_VERIFIED'):
            self.check()

    def test_matching_hash_cannot_hide_invalid_gzip(self):
        broken = self.packed[:-5]
        self.path.write_bytes(broken)
        self.manifest.update(bytes=len(broken), sha256=hashlib.sha256(broken).hexdigest())
        self.manifest['gcs']['bytes'] = len(broken)
        with self.assertRaises((EOFError, gzip.BadGzipFile)):
            self.check()

    def test_remote_generation_and_matching_remote_size_are_required(self):
        for key, value in [('generation', ''), ('bytes', len(self.packed) + 1)]:
            original = self.manifest['gcs'][key]; self.manifest['gcs'][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'BACKUP_NOT_VERIFIED'):
                self.check()
            self.manifest['gcs'][key] = original


class SummaryTests(unittest.TestCase):
    REPORT_PATH = '/var/lib/sessionquant/live/reports/preflight-fixture.log'
    ACCOUNT = 123456789

    def setUp(self):
        self.report = {'mode': 'live_strategy_preflight', 'account_seq': self.ACCOUNT,
                       'account_verified': True, 'reconciled': True, 'commission_verified': True,
                       'storage_ready': True, 'live_orders_enabled': False, 'managed_positions': {},
                       'buy_blockers': ['수수료 password=must-not-leak', '잔고 account=123456789', 'storage other-token'],
                       'secret': 'credential-must-not-leak'}

    def summarize(self):
        output = io.StringIO()
        raw = 'prefix\n' + json.dumps(self.report, ensure_ascii=False) + '\n'
        with redirect_stdout(output), mock.patch.object(module, 'owned', return_value=SimpleNamespace(st_size=len(raw))), \
             mock.patch.object(Path, 'read_text', return_value=raw):
            module.summarize('실행 기록: ' + self.REPORT_PATH, self.ACCOUNT)
        return output.getvalue()

    def test_output_contains_only_safe_summary_fields(self):
        raw = self.summarize()
        parsed = json.loads(raw)
        self.assertEqual(set(parsed), {'account_verified','reconciled','commission_verified','storage_ready',
                                      'account_match','live_orders_enabled','managed_positions_count','buy_blocker_labels'})
        for private in ('account_seq', str(self.ACCOUNT), 'password', 'must-not-leak', 'other-token', 'credential'):
            self.assertNotIn(private, raw)
        self.assertTrue(parsed['account_match'])

    def test_wrong_account_or_nonempty_positions_require_review(self):
        for key, value in [('account_seq', 999999), ('managed_positions', {'AAPL': 1}),
                           ('live_orders_enabled', True), ('storage_ready', False)]:
            original = self.report[key]; self.report[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'REQUIRES_REVIEW'):
                self.summarize()
            self.report[key] = original

    def test_malformed_order_flag_cannot_echo_report_secrets(self):
        self.report['live_orders_enabled'] = {'credential': 'malformed-report-secret'}
        output = io.StringIO()
        raw = json.dumps(self.report, ensure_ascii=False)
        with redirect_stdout(output), mock.patch.object(module, 'owned', return_value=SimpleNamespace(st_size=len(raw))), \
             mock.patch.object(Path, 'read_text', return_value=raw):
            with self.assertRaises(ValueError):
                module.summarize('실행 기록: ' + self.REPORT_PATH, self.ACCOUNT)
        self.assertNotIn('malformed-report-secret', output.getvalue())

    def test_nonstring_blockers_are_rejected(self):
        self.report['buy_blockers'] = [{'secret': 'credential'}]
        with self.assertRaisesRegex(ValueError, 'INVALID_BLOCKER'):
            self.summarize()


class MarkerRestorationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name); self.root = self.base / 'release'; self.etc = self.base / 'etc'
        (self.root / 'deploy/gcp').mkdir(parents=True); self.etc.mkdir()
        self.hashes = {}
        for filename in module.HASHES:
            path = self.root / 'deploy/gcp' / filename
            path.write_bytes(b'known-pinned-file')
            self.hashes[filename] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.blocked = self.etc / 'storage-blocked'; self.blocked.write_bytes(b'original-storage-marker')
        self.review = self.etc / 'live-recovery-required'; self.review.write_bytes(b'original-live-review-marker')
        self.db = {'Id': 'same-db-container', 'Config': {'Image': 'mysql:8.4',
                   'Labels': {'com.docker.compose.project': 'sessionquant-live',
                              'com.docker.compose.service': 'live-db',
                              'com.docker.compose.config-hash': 'pinned-config'}},
                   'Mounts': [{'Type': 'bind', 'Source': '/var/lib/sessionquant/live/mysql',
                               'Destination': '/var/lib/mysql', 'RW': True}]}
        self.stack = ExitStack(); self.addCleanup(self.stack.close)
        patches = {'ROOT': self.root, 'ETC': self.etc, 'HASHES': self.hashes,
                   'owned': mock.Mock(side_effect=lambda path, *args: path.stat()),
                   'run': mock.Mock(side_effect=self.fake_run), 'sql': mock.Mock(return_value='123456789'),
                   'check_backup': mock.Mock(), 'apply_policy': mock.Mock(),
                   'preflight': mock.Mock(return_value='safe-output'), 'summarize': mock.Mock()}
        self.mocks = {key: self.stack.enter_context(mock.patch.object(module, key, value)) for key, value in patches.items()}
        self.stack.enter_context(mock.patch.object(module.os, 'geteuid', return_value=0))
        self.stack.enter_context(mock.patch.object(module.os, 'uname', return_value=SimpleNamespace(nodename='sessionquant-paper')))
        self.stack.enter_context(mock.patch.object(module.os, 'umask'))
        self.stack.enter_context(mock.patch.object(module.os, 'open', return_value=999))
        self.stack.enter_context(mock.patch.object(module.os, 'close'))
        self.stack.enter_context(mock.patch.object(module.os, 'fstat', return_value=SimpleNamespace(st_uid=0)))
        self.stack.enter_context(mock.patch.object(module.shutil, 'disk_usage', return_value=SimpleNamespace(free=10 * 1024 ** 3)))
        self.stack.enter_context(mock.patch.object(module.os, 'statvfs', return_value=SimpleNamespace(f_files=1000, f_favail=500)))
        self.stack.enter_context(mock.patch.object(module.fcntl, 'flock'))
        self.stack.enter_context(mock.patch.object(module.signal, 'signal'))
        self.stack.enter_context(mock.patch('builtins.print'))

    def fake_run(self, args, **kwargs):
        rest = args[len(module.DOCKER):]
        if rest[:1] == ['ps']:
            return '' if '-a' in rest else module.LIVE + '\nsessionquant-db-1'
        if rest == ['inspect', module.LIVE]:
            return json.dumps([self.db])
        if rest[:2] == ['image', 'inspect']:
            return 'sha256:reviewed-image'
        if rest[:1] == ['run']:
            return json.dumps({'revision': module.REV, 'source': 'reviewed_archive'})
        if rest[:1] == ['compose']:
            return 'live-db pinned-config'
        raise AssertionError('Unexpected mocked command: ' + str(args))

    def assert_restored(self):
        self.assertEqual(self.blocked.read_bytes(), b'original-storage-marker')
        self.assertEqual(self.review.read_bytes(), b'original-live-review-marker')

    def test_success_restores_storage_marker_and_preserves_live_review_marker(self):
        module.main()
        self.assert_restored()
        self.mocks['preflight'].assert_called_once()
        self.mocks['summarize'].assert_called_once_with('safe-output', 123456789)

    def test_preflight_failure_still_restores_original_markers(self):
        self.mocks['preflight'].side_effect = ValueError('PREFLIGHT_FAILED')
        with self.assertRaisesRegex(ValueError, 'PREFLIGHT_FAILED'):
            module.main()
        self.assert_restored()

    def test_summary_failure_still_restores_original_markers(self):
        self.mocks['summarize'].side_effect = ValueError('PREFLIGHT_REQUIRES_REVIEW')
        with self.assertRaisesRegex(ValueError, 'REQUIRES_REVIEW'):
            module.main()
        self.assert_restored()

    def test_concurrent_storage_marker_is_preserved_separately(self):
        def preflight(*args):
            self.assertFalse(self.blocked.exists())
            self.blocked.write_bytes(b'concurrent-storage-marker')
            return 'safe-output'
        self.mocks['preflight'].side_effect = preflight
        module.main()
        self.assert_restored()
        concurrent = list(self.etc.glob('.live-preflight-*/storage-blocked.concurrent'))
        self.assertEqual(len(concurrent), 1)
        self.assertEqual(concurrent[0].read_bytes(), b'concurrent-storage-marker')

    def test_changed_live_marker_fails_closed_after_storage_marker_restoration(self):
        def preflight(*args):
            self.review.write_bytes(b'changed-review')
            return 'safe-output'
        self.mocks['preflight'].side_effect = preflight
        with self.assertRaisesRegex(ValueError, 'LIVE_RECOVERY_MARKER_CHANGED'):
            module.main()
        self.assertEqual(self.blocked.read_bytes(), b'original-storage-marker')
        self.assertEqual(self.review.read_bytes(), b'changed-review')

    def test_insufficient_disk_capacity_blocks_policy_and_marker_changes(self):
        with mock.patch.object(module.shutil, 'disk_usage', return_value=SimpleNamespace(free=1024)):
            with self.assertRaisesRegex(ValueError, 'STORAGE_RESERVE_TOO_LOW'):
                module.main()
        self.assert_restored()
        self.mocks['apply_policy'].assert_not_called()
        self.mocks['preflight'].assert_not_called()

    def test_insufficient_free_inodes_blocks_policy_and_marker_changes(self):
        with mock.patch.object(module.os, 'statvfs', return_value=SimpleNamespace(f_files=1000, f_favail=1)):
            with self.assertRaisesRegex(ValueError, 'STORAGE_RESERVE_TOO_LOW'):
                module.main()
        self.assert_restored()
        self.mocks['apply_policy'].assert_not_called()
        self.mocks['preflight'].assert_not_called()

    def test_policy_failure_does_not_temporarily_remove_storage_marker(self):
        self.mocks['apply_policy'].side_effect = ValueError('POLICY_FAILED')
        with self.assertRaisesRegex(ValueError, 'POLICY_FAILED'):
            module.main()
        self.assert_restored()
        self.assertEqual(list(self.etc.glob('.live-preflight-*')), [])
        self.mocks['preflight'].assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
