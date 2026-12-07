"""일회성 배포 권한·소스 고정·시도 기록·가드 전달을 운영 접근 없이 검사합니다."""
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from datetime import datetime, timezone, timedelta
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import stat
import tempfile
import sys
import types
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC=importlib.util.spec_from_file_location('manual_live_delivery',Path(__file__).with_name('manual_live_delivery_20261207.py'))
m=importlib.util.module_from_spec(SPEC);SPEC.loader.exec_module(m)
CURRENT=m.EXPIRES-timedelta(hours=1)
ACCOUNT=12345

def arguments(**changes):
    values={'allow_market_window':True,'revision':m.TARGET};values.update(changes)
    return SimpleNamespace(**values)


class AuthorizationTests(unittest.TestCase):
    def test_explicit_exact_revision_is_valid_only_on_authorized_day_before_expiry(self):
        m.authorize(arguments(),CURRENT)
        for current in (m.EXPIRES,m.EXPIRES+timedelta(seconds=1),m.EXPIRES-timedelta(days=1)):
            with self.subTest(current=current),self.assertRaisesRegex(ValueError,'AUTHORIZATION_EXPIRED'):
                m.authorize(arguments(),current)

    def test_missing_or_nonboolean_opt_in_and_different_revision_are_rejected(self):
        for args in (arguments(allow_market_window=False),arguments(allow_market_window=1),arguments(revision=m.EXPECTED_OLD)):
            with self.subTest(args=args),self.assertRaisesRegex(ValueError,'EXPLICIT_FIXED_REVISION_REQUIRED'):
                m.authorize(args,CURRENT)

    def test_cli_without_explicit_opt_in_has_no_download_or_host_side_effects(self):
        with mock.patch.object(m,'now',return_value=CURRENT),mock.patch.object(m,'fetch_dependencies') as fetch:
            with self.assertRaisesRegex(ValueError,'EXPLICIT_FIXED_REVISION_REQUIRED'):
                m.main(['--revision',m.TARGET])
        fetch.assert_not_called()

    def test_expired_cli_has_no_download_or_host_side_effects(self):
        with mock.patch.object(m,'now',return_value=m.EXPIRES),mock.patch.object(m,'fetch_dependencies') as fetch:
            with self.assertRaisesRegex(ValueError,'AUTHORIZATION_EXPIRED'):
                m.main(['--allow-market-window','--revision',m.TARGET])
        fetch.assert_not_called()


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.sources={name:(b'def deliver():\n    return 42\n' if name=='live_continuous_delivery.py' else ('# '+name+'\n').encode()) for name in m.HASHES}
        self.hashes={name:hashlib.sha256(data).hexdigest() for name,data in self.sources.items()}
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(m,'STATE',self.root))
        self.stack.enter_context(mock.patch.object(m,'HASHES',self.hashes))
        self.urls=[]
        self.stack.enter_context(mock.patch.object(m,'urlopen',side_effect=self.download))

    def download(self,url,timeout):
        self.urls.append(url);self.assertEqual(timeout,20)
        return io.BytesIO(self.sources[url.rsplit('/',1)[-1]])

    def test_dependencies_are_pinned_to_target_and_written_only_to_private_staging(self):
        installed=self.root/'installed.py';installed.write_bytes(b'installed untouched')
        directory=m.fetch_dependencies()
        self.assertEqual(directory.parent,self.root)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode),0o700)
        self.assertEqual(len(self.urls),4)
        self.assertTrue(all('/'+m.TARGET+'/deploy/gcp/' in url for url in self.urls))
        for name,data in self.sources.items():
            self.assertEqual((directory/name).read_bytes(),data)
            self.assertEqual(stat.S_IMODE((directory/name).stat().st_mode),0o600)
        self.assertEqual(installed.read_bytes(),b'installed untouched')

    def test_changed_source_or_oversized_response_is_rejected(self):
        name=next(iter(self.sources))
        for data in (b'unknown-source',b'x'*(256*1024+1),b''):
            self.sources[name]=data
            with self.subTest(size=len(data)),self.assertRaisesRegex(ValueError,'SOURCE_HASH_MISMATCH'):
                m.fetch_dependencies()

    def test_load_rechecks_all_four_hashes_before_executing_controller(self):
        directory=m.fetch_dependencies()
        (directory/'live_update_guard.py').write_bytes(b'changed-after-download')
        actual_lstat=Path.lstat
        def root_stat(path):
            value=actual_lstat(path)
            return SimpleNamespace(st_mode=value.st_mode,st_uid=0)
        with mock.patch.object(Path,'lstat',root_stat),mock.patch.object(m.importlib.util,'spec_from_file_location') as load:
            with self.assertRaisesRegex(ValueError,'PRIVATE_SOURCE_CHANGED'):m.load_controller(directory)
        load.assert_not_called()

    def test_manual_guard_program_rejects_unreviewed_source(self):
        with self.assertRaisesRegex(ValueError,'GUARD_SOURCE_CHANGED'):
            m.manual_guard_program('print("not the reviewed guard")')


class HookTests(unittest.TestCase):
    def setUp(self):
        def require(value,reason):
            if not value:raise ValueError(reason)
        self.deliver=mock.Mock()
        self.p=SimpleNamespace(paper=SimpleNamespace(api=mock.Mock(return_value={'sha':m.TARGET})),
            require=require,DOCKER=['docker'],run=mock.Mock(return_value=json.dumps({'account_seq':ACCOUNT})),deliver=self.deliver)
        self.program='reviewed-program-fixture'
        self.clock=mock.patch.object(m,'now',return_value=CURRENT);self.clock.start();self.addCleanup(self.clock.stop)
        m.configure_hooks(self.p,self.program,arguments())

    def test_every_controller_guard_phase_uses_the_same_override_and_real_arguments(self):
        self.p.guard('old',ACCOUNT)
        self.p.guard('old',ACCOUNT,'running')
        self.p.guard(None,ACCOUNT,'preflight','[]',compose=['docker','compose'],env={'SAFE':'fixture'})
        self.p.guard('new',ACCOUNT,'started','2026-12-07T17:00:00+00:00')
        self.assertEqual(self.p.run.call_count,4)
        for call in self.p.run.call_args_list:
            self.assertEqual(call.kwargs['input'],self.program);self.assertEqual(call.kwargs['timeout'],60)
        self.assertEqual(self.p.run.call_args_list[0].args[0],['docker','exec','-i','old','python','-','running',str(ACCOUNT)])
        self.assertIn('live-app',self.p.run.call_args_list[2].args[0])
        self.assertIs(self.p.deliver,self.deliver)

    def test_invalid_guard_mode_or_account_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ValueError,'INVALID_MANUAL_GUARD_MODE'):self.p.guard('old',ACCOUNT,'unknown')
        self.p.run.assert_not_called()
        self.p.run.return_value=json.dumps({'account_seq':ACCOUNT+1})
        with self.assertRaisesRegex(ValueError,'GUARD_ACCOUNT_MISMATCH'):self.p.guard('old',ACCOUNT)

    def test_main_target_pin_is_rechecked_on_every_main_api_call(self):
        self.assertEqual(self.p.paper.api('commits/main')['sha'],m.TARGET)
        p=SimpleNamespace(paper=SimpleNamespace(api=lambda path:{'sha':m.EXPECTED_OLD}),require=self.p.require,DOCKER=['docker'])
        m.configure_hooks(p,self.program,arguments())
        with self.assertRaisesRegex(ValueError,'PINNED_MAIN_CHANGED'):p.paper.api('commits/main')
        self.assertEqual(p.paper.api('other-path'),{'sha':m.EXPECTED_OLD})


class GuardProgramTests(unittest.TestCase):
    class NotReady(ValueError):pass

    def setUp(self):
        self.extra={'trade_control_state':{'run_id':'current-run','draining':False},
                    'live_portfolio_v1':{'cancel_type':'ARRAY','cancel_count':0},
                    'fractional_strategy_v1':{'baseline_type':'OBJECT','baseline_count':0}}
        self.pending=(0,)
        self.repo=SimpleNamespace(namespace='fixture-namespace',_execute=mock.Mock(side_effect=self.query),close=mock.Mock())
        self.config=SimpleNamespace(db_path='fixture-db',configuration_blockers=mock.Mock(return_value=[]))
        self.broker=SimpleNamespace(holdings=mock.AsyncMock(return_value={'items':[],'hasNext':False,'nextCursor':None}),
            orders=mock.AsyncMock(return_value={'orders':[],'hasNext':False,'nextCursor':None}),
            conditional_orders=mock.AsyncMock(return_value={'conditionalOrders':[],'hasNext':False,'nextCursor':None}),
            aclose=mock.AsyncMock())
        self.broker_factory=mock.Mock(return_value=self.broker)
        self.select_account=mock.AsyncMock(return_value=ACCOUNT)
        self.original={'need':self.need,'NotReady':self.NotReady,'read_state':mock.Mock(return_value={'fixed':'state'}),
            'validate':mock.Mock(return_value={'account_seq':ACCOUNT}),
            'off_hours':mock.Mock(side_effect=AssertionError('시간대 검사를 호출하면 안 됩니다'))}
        self.modules={}
        for name in ('sessionquant','sessionquant.database','sessionquant.live','sessionquant.collectors'):
            value=types.ModuleType(name);value.__path__=[];self.modules[name]=value
        for name,attrs in {
            'sessionquant.database.repository':{'Repository':mock.Mock(return_value=self.repo)},
            'sessionquant.live.strategy_config':{'load_live_strategy_config':mock.Mock(return_value=self.config)},
            'sessionquant.collectors.toss_market':{'TossMarketClient':self.broker_factory},
            'sessionquant.live.strategy_runtime':{'select_account':self.select_account},
        }.items():
            value=types.ModuleType(name);value.__dict__.update(attrs);self.modules[name]=value

    def need(self,condition,code):
        if not condition:raise self.NotReady(code)

    def query(self,query,params,fetch):
        if fetch=='all':return [(name,json.dumps(row)) for name,row in self.extra.items()]
        self.assertEqual(fetch,'one');return self.pending

    def run_program(self,mode='running'):
        args=['guard',mode,str(ACCOUNT)]+(['[]'] if mode=='preflight' else ['2026-12-07T17:00:00+00:00'] if mode=='started' else [])
        output,error=io.StringIO(),io.StringIO()
        with mock.patch.dict(sys.modules,self.modules),mock.patch.object(sys,'argv',args),redirect_stdout(output),redirect_stderr(error):
            exec(compile(m.GUARD_DRIVER,'<offline-guard>','exec'),{'original':self.original})
        return output.getvalue()

    def test_original_validation_receives_real_utc_and_current_run_scoped_queue_query(self):
        before=datetime.now(timezone.utc);self.run_program();after=datetime.now(timezone.utc)
        call=self.original['validate'].call_args
        self.assertEqual(call.args[:3],({'fixed':'state'},ACCOUNT,'running'))
        self.assertLessEqual(before,call.args[3]);self.assertLessEqual(call.args[3],after)
        self.assertEqual(call.args[3].tzinfo,timezone.utc);self.original['off_hours'].assert_not_called()
        query,params=self.repo._execute.call_args.args
        self.assertIn("'start','stop_all','sell_symbol'",query)
        self.assertIn("JSON_TYPE(JSON_EXTRACT(payload,'$.account_seq'))='INTEGER'",query)
        self.assertEqual(params[0],'fixture-namespace');self.assertEqual(params[2:],('current-run',ACCOUNT))
        self.repo.close.assert_called_once()

    def test_pending_or_unverifiable_queue_prevents_original_validation(self):
        for pending in ((1,),None,(False,),('0',),()):
            self.pending=pending;self.original['validate'].reset_mock()
            with self.subTest(pending=pending),self.assertRaises(SystemExit):self.run_program()
            self.original['validate'].assert_not_called()
        self.assertEqual(self.repo.close.call_count,5)

    def test_baseline_cancellations_and_draining_must_all_be_empty_or_false(self):
        cases=[('trade_control_state','draining',True),('live_portfolio_v1','cancel_count',1),
               ('live_portfolio_v1','cancel_type',None),('fractional_strategy_v1','baseline_count',1),
               ('fractional_strategy_v1','baseline_type',None)]
        for row,key,value in cases:
            prior=self.extra[row][key];self.extra[row][key]=value;self.original['validate'].reset_mock()
            with self.subTest(row=row,key=key),self.assertRaises(SystemExit):self.run_program()
            self.original['validate'].assert_not_called();self.extra[row][key]=prior

    def test_fresh_broker_queries_run_only_in_preflight_and_never_submit_orders(self):
        self.run_program('running');self.run_program('started');self.broker_factory.assert_not_called()
        self.run_program('preflight');self.broker_factory.assert_called_once()
        self.select_account.assert_awaited_once_with(self.broker,confirm_account_seq=ACCOUNT)
        self.broker.holdings.assert_awaited_once_with();self.broker.orders.assert_awaited_once_with('OPEN')
        self.broker.conditional_orders.assert_awaited_once_with('OPEN',limit=100);self.broker.aclose.assert_awaited_once()
        self.assertEqual(self.original['validate'].call_args.kwargs['value'],[])

    def test_nonempty_paginated_or_uncertain_broker_results_prevent_validation(self):
        cases=[('holdings',{'items':[{'quantity':'1'}],'hasNext':False,'nextCursor':None}),
               ('holdings',{'items':[],'hasNext':True,'nextCursor':'more'}),
               ('orders',{'orders':[{'id':'fixture-order'}],'hasNext':False,'nextCursor':None}),
               ('conditional_orders',{'conditionalOrders':[],'hasNext':True,'nextCursor':'more'})]
        for name,value in cases:
            method=getattr(self.broker,name);old=method.return_value;method.return_value=value
            self.original['validate'].reset_mock()
            with self.subTest(name=name,value=value),self.assertRaises(SystemExit):self.run_program('preflight')
            self.original['validate'].assert_not_called();method.return_value=old
        self.assertEqual(self.broker.aclose.await_count,len(cases))


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.receipt=self.root/'manual-consumed.json'
        self.enabled=self.root/'enabled';self.enabled.write_text('')
        self.events=[];self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.p=SimpleNamespace(ENABLED=self.enabled,GATE=self.root/'gate',
            paper=SimpleNamespace(api=mock.Mock(side_effect=self.api),ci_passed=mock.Mock(return_value=True)),
            owned_runtime=mock.Mock(return_value=({'Id':'old-container'},{})),
            build_info=mock.Mock(return_value={'revision':m.EXPECTED_OLD}),runtime_account=mock.Mock(return_value=ACCOUNT),
            snapshot_configuration=mock.Mock(),verify_applied_environment=mock.Mock(),
            guard=mock.Mock(side_effect=lambda *a,**kw:self.events.append('guard')),
            deliver=mock.Mock(side_effect=self.deliver))
        for name,value in [('STATE',self.root),('RECEIPT',self.receipt),('now',mock.Mock(return_value=CURRENT)),
                           ('sync_directory',mock.Mock())]:
            self.stack.enter_context(mock.patch.object(m,name,value))
        self.stack.enter_context(mock.patch.object(m.os,'open',side_effect=[100,101]))
        self.stack.enter_context(mock.patch.object(m.os,'close'))
        self.stack.enter_context(mock.patch.object(m.os,'fstat',return_value=SimpleNamespace(st_mode=stat.S_IFREG|0o600,st_uid=0)))
        self.stack.enter_context(mock.patch.object(m.fcntl,'flock'))
        self.stack.enter_context(mock.patch('builtins.print'))

    def api(self,path):
        return {'sha':m.TARGET} if path=='commits/main' else {'workflow_runs':[{'fixture':True}]}

    def deliver(self):
        self.events.append('deliver');self.assertTrue(self.receipt.exists())
        self.assertEqual(json.loads(self.receipt.read_text())['revision'],m.TARGET)
        (self.root/'status.json').write_text(json.dumps({'status':'COMPLETE','revision':m.TARGET}))

    def execute(self):m.execute(self.p,self.root/'private-staging',arguments())

    def test_receipt_is_consumed_after_safety_checks_and_before_standard_delivery(self):
        self.execute()
        self.assertEqual(self.events,['guard','deliver'])
        self.assertEqual(stat.S_IMODE(self.receipt.stat().st_mode),0o600)
        receipt=json.loads(self.receipt.read_text());self.assertEqual(receipt['exception'],'market_time_only')
        self.assertEqual(receipt['previous_revision'],m.EXPECTED_OLD)
        result=json.loads(self.receipt.with_name('manual-consumed-result.json').read_text())
        self.assertEqual(result['status'],'COMPLETE')

    def test_consumed_receipt_prevents_any_controller_checks_or_retry(self):
        self.receipt.write_text('{}')
        with self.assertRaisesRegex(ValueError,'MANUAL_ATTEMPT_ALREADY_CONSUMED'):self.execute()
        self.p.paper.api.assert_not_called();self.p.deliver.assert_not_called()

    def test_failed_ci_old_runtime_or_initial_guard_does_not_consume_authorization(self):
        self.p.paper.ci_passed.return_value=False
        with self.assertRaisesRegex(ValueError,'MAIN_CI_NOT_SUCCESSFUL'):self.execute()
        self.assertFalse(self.receipt.exists());self.p.deliver.assert_not_called()

    def test_unexpected_current_runtime_is_rejected_before_consumption(self):
        self.p.build_info.return_value={'revision':'0'*40}
        with self.assertRaisesRegex(ValueError,'UNEXPECTED_RUNTIME_REVISION'):self.execute()
        self.assertFalse(self.receipt.exists());self.p.deliver.assert_not_called()

    def test_guard_failure_prevents_receipt_and_delivery(self):
        self.p.guard.side_effect=ValueError('PENDING_ACTION')
        with self.assertRaisesRegex(ValueError,'PENDING_ACTION'):self.execute()
        self.assertFalse(self.receipt.exists());self.p.deliver.assert_not_called()

    def test_delivery_failure_keeps_consumed_receipt_and_records_review_required(self):
        self.p.deliver.side_effect=RuntimeError('fixture failure')
        with self.assertRaises(RuntimeError):self.execute()
        self.assertTrue(self.receipt.exists())
        result=json.loads(self.receipt.with_name('manual-consumed-result.json').read_text())
        self.assertEqual(result['status'],'REVIEW_REQUIRED');self.assertEqual(result['error_type'],'RuntimeError')

    def test_deferred_standard_delivery_is_not_reported_as_success(self):
        self.p.deliver.side_effect=lambda:(self.root/'status.json').write_text(json.dumps({'status':'DEFERRED','revision':m.TARGET}))
        with self.assertRaisesRegex(ValueError,'MANUAL_DEPLOYMENT_NOT_COMPLETE'):self.execute()
        self.assertTrue(self.receipt.exists())
        self.assertEqual(json.loads(self.receipt.with_name('manual-consumed-result.json').read_text())['status'],'REVIEW_REQUIRED')


if __name__=='__main__':unittest.main(verbosity=2)
