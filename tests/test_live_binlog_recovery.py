"""실행 환경에 접속하지 않고 실계좌 바이너리 로그 복구의 차단 조건을 검증한다."""
import base64
from contextlib import ExitStack
import copy
import gzip
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).parents[1] / 'deploy/gcp/recover_live_binlogs_20261207.py'
SPEC = importlib.util.spec_from_file_location('live_binlog_recovery', SCRIPT)
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)

BOUNDARY = {'file': 'binlog.000794', 'position': 53505256}
SNAPSHOT = {'boundary': BOUNDARY, 'identity': ['sessionquant_live'],
            'containers': {'live': {'id': 'expected-container'}}}
HASHES = {'bytes': 100, 'md5_base64': 'known-md5', 'sha256': 'known-sha',
          'uncompressed_bytes': 2000}


class BoundaryTests(unittest.TestCase):
    def test_mysql_status_columns_are_parsed_without_sql_interpolation(self):
        self.assertEqual(recovery.parse_boundary('binlog.000794\t53505256\t\t\t'), BOUNDARY)

    def test_unsafe_or_ambiguous_status_is_rejected(self):
        for raw in ('', 'binlog.000794\t3', 'binlog.000794\t-1',
                    'binlog.000794\t1e3', 'binlog.000794;DROP TABLE x\t4',
                    "binlog.000794'\t4", '../binlog.000794\t4',
                    'binlog.000794\t4\nbinlog.000795\t4'):
            with self.subTest(raw=raw), self.assertRaises(recovery.RecoveryError):
                recovery.parse_boundary(raw)

    def test_purge_uses_exact_captured_file_and_never_flushes(self):
        with mock.patch.object(recovery, 'sql') as sql:
            recovery.purge(BOUNDARY)
        sql.assert_called_once_with("PURGE BINARY LOGS TO 'binlog.000794'")

    def test_invalid_purge_boundary_never_reaches_sql(self):
        with mock.patch.object(recovery, 'sql') as sql:
            with self.assertRaises(recovery.RecoveryError):
                recovery.purge({'file': "binlog.000794'; RESET MASTER; --"})
        sql.assert_not_called()

    def test_changed_position_is_rejected_even_with_same_current_file(self):
        changed = copy.deepcopy(SNAPSHOT)
        changed['boundary']['position'] += 1
        with mock.patch.object(recovery, 'snapshot', return_value=changed):
            with self.assertRaisesRegex(recovery.RecoveryError, 'STATE_CHANGED'):
                recovery.assert_unchanged(SNAPSHOT)


class BackupTests(unittest.TestCase):
    def test_compressed_cap_rejects_before_writing_over_limit(self):
        output = io.BytesIO()
        writer = recovery.CappedWriter(output, cap=3)
        self.assertEqual(writer.write(b'abc'), 3)
        with self.assertRaisesRegex(recovery.RecoveryError, 'LIMIT_EXCEEDED'):
            writer.write(b'd')
        self.assertEqual(output.getvalue(), b'abc')
        self.assertEqual(writer.count, 3)

    def test_gzip_footer_is_included_in_cap(self):
        payload = b'a' * 2000
        complete = io.BytesIO()
        with gzip.GzipFile(filename='', fileobj=complete, mode='wb', mtime=0) as packed:
            packed.write(payload)
        output = io.BytesIO()
        writer = recovery.CappedWriter(output, cap=len(complete.getvalue()) - 1)
        with self.assertRaisesRegex(recovery.RecoveryError, 'LIMIT_EXCEEDED'):
            with gzip.GzipFile(filename='', fileobj=writer, mode='wb', mtime=0) as packed:
                packed.write(payload)
        self.assertLessEqual(len(output.getvalue()), writer.cap)

    def test_short_write_is_not_accepted(self):
        handle = mock.Mock()
        handle.write.return_value = 1
        with self.assertRaisesRegex(recovery.RecoveryError, 'SHORT_BACKUP_WRITE'):
            recovery.CappedWriter(handle).write(b'ab')

    def verify(self, content, *, truncate=False):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'backup.sql.gz'
            packed = gzip.compress(content)
            path.write_bytes(packed[:-5] if truncate else packed)
            with mock.patch.object(recovery, 'private_regular', side_effect=lambda value: value.stat()):
                result = recovery.verify_dump(path)
            self.assertEqual(result['bytes'], len(packed))
            self.assertEqual(result['md5_base64'], base64.b64encode(hashlib.md5(packed).digest()).decode())
            self.assertEqual(result['sha256'], hashlib.sha256(packed).hexdigest())
            self.assertEqual(result['uncompressed_bytes'], len(content))
            return result

    def test_complete_dump_is_decompressed_and_hashed(self):
        self.verify(b'-- SQL dump\n' + b'x' * 2000 + b'\n-- Dump completed on 2026-12-07 22:00:00\n')

    def test_missing_completion_marker_is_rejected(self):
        with self.assertRaisesRegex(recovery.RecoveryError, 'MARKER_MISSING'):
            self.verify(b'-- SQL dump\n' + b'x' * 2000)

    def test_marker_followed_by_trailing_data_is_rejected(self):
        with self.assertRaisesRegex(recovery.RecoveryError, 'MARKER_MISSING'):
            self.verify(b'x' * 2000 + b'\n-- Dump completed on now\ntruncated later statement')

    def test_truncated_gzip_is_rejected_even_if_marker_was_present(self):
        with self.assertRaises((EOFError, gzip.BadGzipFile)):
            self.verify(b'x' * 2000 + b'\n-- Dump completed on now\n', truncate=True)

    def test_non_tmpfs_mount_is_rejected(self):
        mounts = '1 0 8:1 / / rw - ext4 /dev/root rw\n'
        with mock.patch.object(Path, 'read_text', return_value=mounts):
            with self.assertRaisesRegex(recovery.RecoveryError, 'NOT_ON_TMPFS'):
                recovery.check_tmpfs(Path('/dev/shm/recovery'))

    def test_nested_non_tmpfs_mount_overrides_outer_tmpfs(self):
        mounts = ('1 0 8:1 / / rw - ext4 /dev/root rw\n'
                  '2 1 0:1 / /dev/shm rw - tmpfs tmpfs rw\n'
                  '3 2 8:2 / /dev/shm/recovery rw - ext4 /dev/other rw\n')
        with mock.patch.object(Path, 'read_text', return_value=mounts):
            with self.assertRaisesRegex(recovery.RecoveryError, 'NOT_ON_TMPFS'):
                recovery.check_tmpfs(Path('/dev/shm/recovery/backup'))

    def test_initial_memory_reserve_failure_is_closed(self):
        with mock.patch.object(recovery, 'check_tmpfs'), \
             mock.patch.object(recovery.shutil, 'disk_usage', return_value=mock.Mock(free=10**10)), \
             mock.patch.object(recovery, 'memory_available', return_value=recovery.MEMORY_RESERVE):
            with self.assertRaisesRegex(recovery.RecoveryError, 'MEMORY_RESERVE_TOO_LOW'):
                recovery.check_resources(Path('/unused'), initial=True)


class RemoteMetadataTests(unittest.TestCase):
    def setUp(self):
        self.valid = {'bucket': 'private-backups', 'name': 'daily/backup.sql.gz',
                      'size': '100', 'md5Hash': HASHES['md5_base64'], 'generation': '12345'}

    def verify(self, value):
        return recovery.verify_remote_metadata(value, 'private-backups', 'daily/backup.sql.gz', HASHES)

    def test_verified_object_retains_immutable_generation(self):
        self.assertEqual(self.verify(self.valid)['generation'], '12345')

    def test_object_identity_size_checksum_and_generation_are_all_required(self):
        changes = [('bucket', 'other-bucket'), ('name', 'other-object'), ('size', '99'),
                   ('md5Hash', 'mismatch'), ('generation', ''), ('generation', '0'),
                   ('generation', 12345)]
        for key, value in changes:
            candidate = self.valid | {key: value}
            with self.subTest(key=key, value=value), self.assertRaises(recovery.RecoveryError):
                self.verify(candidate)


class DatabaseChecksTests(unittest.TestCase):
    def setUp(self):
        self.containers = {recovery.LIVE_CONTAINER: {'hostname': 'mysql-live'}}
        self.answers = {
            'SELECT DATABASE(), @@GLOBAL.datadir, @@GLOBAL.hostname, @@GLOBAL.log_bin, @@GLOBAL.gtid_mode, @@GLOBAL.binlog_expire_logs_seconds':
                'sessionquant_live\t/var/lib/mysql/\tmysql-live\t1\tOFF\t604800',
            'SHOW REPLICA STATUS': '', 'SHOW REPLICAS': '',
            'SELECT COUNT(*) FROM mysql.slave_master_info': '0',
            "SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE COMMAND LIKE 'Binlog Dump%'": '0',
            'SHOW BINARY LOG STATUS': 'binlog.000794\t53505256\t\t\t',
            'SHOW BINARY LOGS': 'binlog.000793\t67108864\tNo\nbinlog.000794\t53505256\tNo',
        }

    def snapshot(self):
        with mock.patch.object(recovery, 'sql', side_effect=self.answers.__getitem__):
            return recovery.database_snapshot(self.containers)

    def test_known_standalone_database_is_accepted(self):
        self.assertEqual(self.snapshot()['boundary'], BOUNDARY)

    def test_replication_or_consumer_presence_is_rejected(self):
        keys = ['SHOW REPLICA STATUS', 'SHOW REPLICAS',
                'SELECT COUNT(*) FROM mysql.slave_master_info',
                "SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE COMMAND LIKE 'Binlog Dump%'"]
        for key in keys:
            original = self.answers[key]
            self.answers[key] = '1'
            with self.subTest(query=key), self.assertRaises(recovery.RecoveryError):
                self.snapshot()
            self.answers[key] = original

    def test_different_gtid_mode_database_and_hostname_are_rejected(self):
        key = next(iter(self.answers))
        original = self.answers[key]
        for old, new in [('OFF', 'ON'), ('sessionquant_live', 'sessionquant'), ('mysql-live', 'other-host')]:
            self.answers[key] = original.replace(old, new)
            with self.subTest(change=new), self.assertRaises(recovery.RecoveryError):
                self.snapshot()
        self.answers[key] = original

    def test_current_log_must_be_final_list_entry(self):
        self.answers['SHOW BINARY LOGS'] += '\nbinlog.000795\t4\tNo'
        with self.assertRaisesRegex(recovery.RecoveryError, 'BINLOG_LIST_CHANGED'):
            self.snapshot()


class ContainerIdentityTests(unittest.TestCase):
    def setUp(self):
        self.name = recovery.LIVE_CONTAINER
        self.value = {'Id': 'container-identity', 'Image': 'sha256:reviewed-mysql',
                      'Name': '/' + self.name, 'State': {'Running': True},
                      'Config': {'Image': 'mysql:8.4', 'Hostname': 'mysql-live',
                                 'Env': ['MYSQL_DATABASE=sessionquant_live', 'MYSQL_ROOT_PASSWORD=fixture-only'],
                                 'Labels': {'com.docker.compose.project': 'sessionquant-live',
                                            'com.docker.compose.service': 'live-db'}},
                      'Mounts': [{'Destination': '/var/lib/mysql', 'Type': 'bind',
                                  'Source': '/var/lib/sessionquant/live/mysql', 'RW': True}]}

    def snapshot(self, running=None):
        running = self.name if running is None else running
        def command(args):
            if args[3] == 'ps':
                return running
            if args[3:] == ['inspect', self.name]:
                return json.dumps([self.value])
            raise AssertionError('Unexpected command')
        with mock.patch.object(recovery, 'command', side_effect=command), \
             mock.patch.object(Path, 'resolve', lambda path: path):
            return recovery.container_snapshot()

    def test_known_live_database_identity_is_accepted(self):
        self.assertEqual(self.snapshot()[self.name]['id'], 'container-identity')

    def test_any_running_application_rejects_recovery(self):
        with self.assertRaisesRegex(recovery.RecoveryError, 'UNEXPECTED_RUNNING_CONTAINER'):
            self.snapshot(self.name + '\nsessionquant-live-manual')

    def test_wrong_datadir_is_rejected(self):
        self.value['Mounts'][0]['Source'] = '/var/lib/sessionquant/mysql'
        with self.assertRaisesRegex(recovery.RecoveryError, 'IDENTITY_MISMATCH'):
            self.snapshot()

    def test_same_container_name_does_not_override_service_identity(self):
        self.value['Config']['Labels']['com.docker.compose.service'] = 'live-app'
        with self.assertRaisesRegex(recovery.RecoveryError, 'IDENTITY_MISMATCH'):
            self.snapshot()

    def test_missing_expected_database_identity_is_rejected(self):
        self.value['Config']['Env'] = ['MYSQL_DATABASE=other', 'MYSQL_ROOT_PASSWORD=fixture-only']
        with self.assertRaisesRegex(recovery.RecoveryError, 'ENVIRONMENT_MISMATCH'):
            self.snapshot()


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ram = Path(self.temp.name) / 'ram'
        self.events = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        patches = {
            'RAM_ROOT': self.ram,
            'configured_bucket': mock.Mock(return_value='private-backups'),
            'safe_directory': mock.Mock(), 'check_tmpfs': mock.Mock(),
            'check_resources': mock.Mock(),
            'snapshot': mock.Mock(return_value=copy.deepcopy(SNAPSHOT)),
            'verify_dump': mock.Mock(return_value=HASHES.copy()),
            'assert_unchanged': mock.Mock(side_effect=lambda expected: self.events.append('check')),
            'dump_database': mock.Mock(side_effect=self.dump),
            'upload': mock.Mock(side_effect=self.upload),
            'purge': mock.Mock(side_effect=lambda boundary: self.events.append(('purge', boundary.copy()))),
            'archive_locally': mock.Mock(side_effect=lambda backup, manifest: self.events.append('archive') or backup),
        }
        self.mocks = {}
        for name, value in patches.items():
            self.mocks[name] = self.stack.enter_context(mock.patch.object(recovery, name, value))
        self.stack.enter_context(mock.patch('builtins.print'))

    def dump(self, path):
        self.events.append('dump')
        path.write_bytes(b'completed fixture backup')

    def upload(self, path, bucket, name, **kwargs):
        kind = 'upload-manifest' if path.suffix == '.json' else 'upload-backup'
        self.events.append(kind)
        return {'bucket': bucket, 'name': name, 'generation': '123', 'bytes': 100, 'md5_base64': 'known-md5'}

    def complete_backups(self):
        return list(self.ram.glob('*/*.sql.gz'))

    def test_purge_follows_both_verified_uploads_and_repeated_unchanged_check(self):
        recovery.recovery()
        self.assertEqual(self.events, ['dump', 'check', 'upload-backup', 'upload-manifest',
                                       'check', ('purge', BOUNDARY), 'archive'])
        self.assertEqual(len(self.complete_backups()), 1)

    def test_upload_failure_never_purges_and_keeps_completed_tmpfs_dump(self):
        self.mocks['upload'].side_effect = recovery.RecoveryError('GCS_UPLOAD_FAILED')
        with self.assertRaisesRegex(recovery.RecoveryError, 'GCS_UPLOAD_FAILED'):
            recovery.recovery()
        self.mocks['purge'].assert_not_called()
        self.mocks['archive_locally'].assert_not_called()
        self.assertEqual(len(self.complete_backups()), 1)
        state = json.loads(next(self.ram.glob('*/state.json')).read_text())
        self.assertTrue(state['dump_verified'])

    def test_manifest_upload_failure_never_purges(self):
        self.mocks['upload'].side_effect = [self.upload(Path('x.gz'), 'private-backups', 'obj'),
                                           recovery.RecoveryError('GCS_MANIFEST_FAILED')]
        with self.assertRaisesRegex(recovery.RecoveryError, 'GCS_MANIFEST_FAILED'):
            recovery.recovery()
        self.mocks['purge'].assert_not_called()
        self.assertEqual(len(self.complete_backups()), 1)

    def test_state_change_after_upload_never_purges(self):
        self.mocks['assert_unchanged'].side_effect = [None, recovery.RecoveryError('STATE_CHANGED')]
        with self.assertRaisesRegex(recovery.RecoveryError, 'STATE_CHANGED'):
            recovery.recovery()
        self.mocks['purge'].assert_not_called()
        self.assertEqual(len(self.complete_backups()), 1)

    def test_failed_dump_removes_only_its_incomplete_backup(self):
        def fail_dump(path):
            path.write_bytes(b'partial')
            raise recovery.RecoveryError('MYSQLDUMP_FAILED')
        self.mocks['dump_database'].side_effect = fail_dump
        with self.assertRaisesRegex(recovery.RecoveryError, 'MYSQLDUMP_FAILED'):
            recovery.recovery()
        self.assertEqual(self.complete_backups(), [])
        self.mocks['upload'].assert_not_called()
        self.mocks['purge'].assert_not_called()

    def test_failed_post_purge_archive_keeps_remote_and_tmpfs_recovery_evidence(self):
        self.mocks['archive_locally'].side_effect = recovery.RecoveryError('LOCAL_ARCHIVE_FAILED')
        with self.assertRaisesRegex(recovery.RecoveryError, 'LOCAL_ARCHIVE_FAILED'):
            recovery.recovery()
        self.mocks['purge'].assert_called_once_with(BOUNDARY)
        self.assertEqual(len(self.complete_backups()), 1)
        state = json.loads(next(self.ram.glob('*/state.json')).read_text())
        self.assertIn('purged_at', state)
        self.assertIn('remote_backup', state)
        self.assertIn('remote_manifest', state)


if __name__ == '__main__':
    unittest.main(verbosity=2)
