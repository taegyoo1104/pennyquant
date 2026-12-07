"""인계 차단 복구의 해시·백업·권한·잠금을 운영 접근 없이 검사합니다."""
from contextlib import ExitStack
import hashlib
import importlib.util
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC=importlib.util.spec_from_file_location('repair_handoff',Path(__file__).resolve().parents[1] / 'deploy/gcp/repair_live_handoff_guard_20261207.py')
m=importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(m)


class FileSafetyTests(unittest.TestCase):
    def file(self, *, uid=0, gid=0, mode=0o600, regular=True, canonical=True):
        path=mock.Mock()
        path.lstat.return_value=SimpleNamespace(st_mode=(stat.S_IFREG if regular else stat.S_IFLNK)|mode,st_uid=uid,st_gid=gid)
        path.resolve.return_value=path if canonical else Path('/elsewhere')
        path.read_bytes.return_value=b'approved'
        return path

    def test_exact_root_owned_private_regular_file_is_accepted(self):
        self.assertEqual(m.checked(self.file(),0o600),b'approved')

    def test_unknown_owner_group_mode_symlink_or_resolved_path_is_rejected(self):
        for kwargs in ({'uid':1},{'gid':1},{'mode':0o644},{'mode':0o620},{'regular':False},{'canonical':False}):
            with self.subTest(kwargs=kwargs),self.assertRaisesRegex(ValueError,'UNSAFE_FILE'):
                m.checked(self.file(**kwargs),0o600)

    def test_all_seven_locks_are_held_before_repair(self):
        descriptors=list(range(100,107)); events=[]
        with mock.patch.object(m.os,'geteuid',return_value=0), \
             mock.patch.object(m.os,'uname',return_value=SimpleNamespace(nodename='sessionquant-paper')), \
             mock.patch.object(m.os,'umask'), \
             mock.patch.object(m.os,'open',side_effect=descriptors) as opened, \
             mock.patch.object(m.os,'close') as closed, \
             mock.patch.object(m.os,'fstat',return_value=SimpleNamespace(st_mode=stat.S_IFREG|0o600,st_uid=0)), \
             mock.patch.object(m.fcntl,'flock',side_effect=lambda fd,flags:events.append(fd)), \
             mock.patch.object(m,'repair',side_effect=lambda:events.append('repair')):
            m.main()
        self.assertEqual(events,descriptors+['repair'])
        self.assertEqual([call.args[0] for call in opened.call_args_list],['/run/sessionquant-'+name+'.lock' for name in m.LOCKS])
        self.assertTrue(all(call.args[1]&m.os.O_NOFOLLOW for call in opened.call_args_list))
        self.assertEqual({call.args[0] for call in closed.call_args_list},set(descriptors))

    def test_lock_conflict_never_enters_repair(self):
        with mock.patch.object(m.os,'geteuid',return_value=0), \
             mock.patch.object(m.os,'uname',return_value=SimpleNamespace(nodename='sessionquant-paper')), \
             mock.patch.object(m.os,'umask'),mock.patch.object(m.os,'open',return_value=100), \
             mock.patch.object(m.os,'close'), \
             mock.patch.object(m.os,'fstat',return_value=SimpleNamespace(st_mode=stat.S_IFREG|0o600,st_uid=0)), \
             mock.patch.object(m.fcntl,'flock',side_effect=BlockingIOError),mock.patch.object(m,'repair') as repair:
            with self.assertRaises(BlockingIOError):m.main()
        repair.assert_not_called()


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.target=self.base/'host/lifecycle_lock.sh';self.source=self.base/'release/lifecycle_lock.sh'
        self.backups=self.base/'update-backups';self.etc=self.base/'etc'
        self.target.parent.mkdir();self.source.parent.mkdir();self.etc.mkdir();(self.etc/'live').mkdir()
        self.old=b'#!/bin/bash\necho old-fixture\n';self.new=b'#!/bin/bash\n# /etc/sessionquant/live/cd-maintenance.json\necho approved-fixture\n'
        self.target.write_bytes(self.old);self.target.chmod(0o600);self.source.write_bytes(self.new);self.source.chmod(0o600)
        for name in ('storage-blocked','live-recovery-required'):
            (self.etc/name).write_bytes(('original-'+name).encode());(self.etc/name).chmod(0o600)
        self.health=[{'State':{'Running':True,'Health':{'Status':'healthy'}}} for _ in range(2)]
        self.running='sessionquant-db-1\nsessionquant-live-live-db-1';self.events=[]
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        for name,value in [('TARGET',self.target),('SOURCE',self.source),('BACKUPS',self.backups),('ETC',self.etc),
                           ('OLD',hashlib.sha256(self.old).hexdigest()),('NEW',hashlib.sha256(self.new).hexdigest()),
                           ('checked',mock.Mock(side_effect=self.checked)),('run',mock.Mock(side_effect=self.run_command)),
                           ('sync',mock.Mock(side_effect=lambda path:self.events.append(('sync',path))))]:
            self.stack.enter_context(mock.patch.object(m,name,value))
        self.owner=self.stack.enter_context(mock.patch.object(m.os,'fchown'))
        real_lstat=Path.lstat
        def lstat(path,*args,**kwargs):
            result=real_lstat(path,*args,**kwargs)
            if path==self.backups:return SimpleNamespace(st_mode=result.st_mode,st_uid=0)
            return result
        self.stack.enter_context(mock.patch.object(Path,'lstat',lstat))
        self.stack.enter_context(mock.patch('builtins.print'))

    def checked(self,path,exact_mode=None):
        if exact_mode is not None:self.assertEqual(stat.S_IMODE(path.stat().st_mode),exact_mode)
        return path.read_bytes()

    def run_command(self,args):
        self.events.append(('command',args))
        if args==m.DOCKER+['ps','--format','{{.Names}}']:return self.running
        if args[:len(m.DOCKER)+1]==m.DOCKER+['inspect']:return json.dumps(self.health)
        if args==['bash','-n',str(self.source)]:return ''
        raise AssertionError('검사에 없는 명령')

    def assert_unchanged(self,expected=None):
        self.assertEqual(self.target.read_bytes(),self.old if expected is None else expected)
        self.assertEqual((self.etc/'storage-blocked').read_bytes(),b'original-storage-blocked')
        self.assertEqual((self.etc/'live-recovery-required').read_bytes(),b'original-live-recovery-required')

    def test_unknown_installed_hash_is_preserved_without_backup_or_commands(self):
        unknown=b'unknown-operator-content';self.target.write_bytes(unknown)
        with self.assertRaisesRegex(ValueError,'UNRECOGNIZED_GUARD_CONTENT'):m.repair()
        self.assert_unchanged(unknown);self.assertFalse(self.backups.exists());self.assertEqual(self.events,[])

    def test_changed_source_is_rejected_without_target_mutation(self):
        self.source.write_bytes(b'changed-source')
        with self.assertRaisesRegex(ValueError,'UNRECOGNIZED_GUARD_CONTENT'):m.repair()
        self.assert_unchanged();self.assertFalse(self.backups.exists());self.assertEqual(self.events,[])

    def test_any_running_application_rejects_repair(self):
        self.running+='\nsessionquant-live-manual'
        with self.assertRaisesRegex(ValueError,'UNEXPECTED_RUNNING_CONTAINER'):m.repair()
        self.assert_unchanged();self.assertFalse(self.backups.exists())

    def test_each_database_must_be_running_and_healthy(self):
        for index in range(2):
            self.health[index]['State']['Health']['Status']='unhealthy'
            with self.subTest(index=index),self.assertRaisesRegex(ValueError,'DATABASE_NOT_HEALTHY'):m.repair()
            self.health[index]['State']['Health']['Status']='healthy'
        self.assert_unchanged();self.assertFalse(self.backups.exists())

    def test_missing_recovery_marker_or_existing_gate_prevents_repair(self):
        marker=self.etc/'storage-blocked';old=marker.read_bytes();marker.unlink()
        with self.assertRaises(FileNotFoundError):m.repair()
        marker.write_bytes(old);marker.chmod(0o600)
        (self.etc/'live/cd-maintenance.json').write_text('{}')
        with self.assertRaisesRegex(ValueError,'PREVIOUS_HANDOFF_GATE_EXISTS'):m.repair()
        self.assert_unchanged();self.assertFalse(self.backups.exists())

    def test_approved_new_content_is_idempotent_and_keeps_mode_and_markers(self):
        self.target.write_bytes(self.new)
        with mock.patch.object(m.tempfile,'NamedTemporaryFile') as temporary:
            m.repair()
        temporary.assert_not_called();self.assert_unchanged(self.new);self.assertFalse(self.backups.exists())
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode),0o600)

    def test_verified_original_backup_and_manifest_exist_before_atomic_publish(self):
        original_replace=Path.replace
        def replace(path,target):
            if target==self.target:
                self.events.append(('publish',target));archives=list(self.backups.glob('live-handoff-*'));self.assertEqual(len(archives),1)
                backup=archives[0]/'lifecycle_lock.sh';manifest=archives[0]/'manifest.json'
                self.assertEqual(backup.read_bytes(),self.old);self.assertEqual(stat.S_IMODE(backup.stat().st_mode),0o600)
                data=json.loads(manifest.read_text());self.assertEqual(data['before_sha256'],m.OLD);self.assertEqual(data['after_sha256'],m.NEW)
                self.assertFalse(data['git_head_changed']);self.assertFalse(data['git_index_changed'])
                self.assertEqual(self.target.read_bytes(),self.old);self.assertEqual(path.read_bytes(),self.new)
                self.assertIn(('sync',archives[0]),self.events)
            return original_replace(path,target)
        with mock.patch.object(Path,'replace',replace):m.repair()
        self.assert_unchanged(self.new);self.assertEqual(stat.S_IMODE(self.target.stat().st_mode),0o600)
        self.assertTrue(all(call.args[1:]==(0,0) for call in self.owner.call_args_list))
        self.assertGreaterEqual(len(self.owner.call_args_list),3)
        publish=self.events.index(('publish',self.target));self.assertIn(('sync',self.target.parent),self.events[publish+1:])
        self.assertFalse(any(event[0]=='command' and event[1][0]=='git' for event in self.events))

    def test_target_changed_after_backup_is_preserved_and_never_published_over(self):
        original_save=m.save
        def save(path,data):
            original_save(path,data)
            if path.name=='manifest.json':self.target.write_bytes(b'concurrent-operator-edit')
        with mock.patch.object(m,'save',side_effect=save),mock.patch.object(Path,'replace') as replace:
            with self.assertRaisesRegex(ValueError,'FILE_CHANGED_BEFORE_INSTALL'):m.repair()
        replace.assert_not_called();self.assertEqual(self.target.read_bytes(),b'concurrent-operator-edit')
        archives=list(self.backups.glob('live-handoff-*'));self.assertEqual((archives[0]/'lifecycle_lock.sh').read_bytes(),self.old)
        self.assertEqual(list(self.target.parent.iterdir()),[self.target])


if __name__=='__main__':unittest.main(verbosity=2)
