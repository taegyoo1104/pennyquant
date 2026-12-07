#!/usr/bin/env python3
"""지정한 main 한 커밋을 이번 한 번만 시간대 제한의 예외로 배포합니다.

계좌·원장·백업·소유권·CI 검사는 그대로 유지하며 매매 시작은 요청하지 않습니다.
설치된 CD 파일과 타이머의 시간대 정책은 바꾸지 않습니다.
"""
from __future__ import annotations
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import signal
import stat
import sys
import tempfile
from urllib.request import urlopen
from uuid import uuid4

TARGET = '9d38133cb2ba29786e47f9674ee2911ffa4b138a'
EXPECTED_OLD = '5e974a793e31f24ac5f78f42c178b99038579abc'
EXPIRES = datetime(2026,12,7,18,0,tzinfo=timezone.utc)
STATE = Path('/var/lib/sessionquant/live-cd')
RECEIPT = STATE/('manual-window-20261207-'+TARGET+'.json')
HASHES = {
    'live_continuous_delivery.py': '59a836fb382cd8eb7fdd6e921d8a5d6b8a801e92c2901853cfc5c6bc4be21e44',
    'continuous_delivery.py': '09ef9742cc7fd34849cba23bd57f97a33efab7581c19f572575d513d9088483f',
    'live_strategy.py': '960717989ca6bf7769e8ca7d66c143760f8218a9d7cfbdc6fda95f35fc70dfbb',
    'live_update_guard.py': 'f72c981e6fd6870cc49adb9183ba0fe032648f7f33c674d0bfb5851a640080b8',
}


def need(condition, code):
    if not condition:
        raise ValueError(code)


def now():
    return datetime.now(timezone.utc)


def authorize(args, current):
    need(args.allow_market_window is True and args.revision == TARGET, 'EXPLICIT_FIXED_REVISION_REQUIRED')
    need(current.date() == EXPIRES.date() and current < EXPIRES, 'MANUAL_AUTHORIZATION_EXPIRED')


def sync_directory(path):
    descriptor = os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save_exclusive(path, value):
    with path.open('x') as handle:
        os.fchmod(handle.fileno(),0o600)
        json.dump(value,handle,sort_keys=True)
        handle.write('\n'); handle.flush(); os.fsync(handle.fileno())
    sync_directory(path.parent)


def fetch_dependencies():
    directory = Path(tempfile.mkdtemp(prefix='manual-window-20261207-',dir=STATE))
    for name, expected in HASHES.items():
        url = 'https://raw.githubusercontent.com/taegyoo1104/pennyquant/'+TARGET+'/deploy/gcp/'+name
        with urlopen(url,timeout=20) as response:
            data = response.read(256*1024+1)
        need(0 < len(data) <= 256*1024 and hashlib.sha256(data).hexdigest() == expected, 'SOURCE_HASH_MISMATCH')
        with (directory/name).open('xb') as output:
            os.fchmod(output.fileno(),0o600); output.write(data); output.flush(); os.fsync(output.fileno())
    sync_directory(directory); sync_directory(STATE)
    return directory


def load_controller(directory):
    for name, expected in HASHES.items():
        path = directory/name; info = path.lstat()
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077
             and hashlib.sha256(path.read_bytes()).hexdigest() == expected, 'PRIVATE_SOURCE_CHANGED')
    spec = importlib.util.spec_from_file_location('checked_manual_live_cd',directory/'live_continuous_delivery.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


# 원래 가드를 별도 이름으로 읽고, 시간대 판정만 생략한 채 실제 시각으로 원장을 검사합니다.
GUARD_DRIVER = r'''
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json, sys
from sessionquant.database.repository import Repository
from sessionquant.live.strategy_config import load_live_strategy_config
async def verify_flat_broker(account):
    from sessionquant.collectors.toss_market import TossMarketClient
    from sessionquant.live.strategy_runtime import select_account
    market = TossMarketClient()
    check = original['need']
    try:
        check(await select_account(market,confirm_account_seq=account) == account,'ACCOUNT_MATCH')
        holdings = await market.holdings()
        check(isinstance(holdings,dict) and isinstance(holdings.get('items'),list)
              and holdings.get('hasNext',False) is False and holdings.get('nextCursor') is None,'POSITIONS')
        for row in holdings['items']:
            check(isinstance(row,dict) and type(row.get('quantity')) in (str,int,float),'POSITIONS')
            quantity = Decimal(str(row['quantity']))
            check(quantity.is_finite() and quantity == 0,'POSITIONS')
        opened = await market.orders('OPEN')
        check(isinstance(opened,dict) and opened.get('orders') == []
              and opened.get('hasNext') is False and opened.get('nextCursor') is None,'ORDERS')
        conditional = await market.conditional_orders('OPEN',limit=100)
        check(isinstance(conditional,dict) and conditional.get('conditionalOrders') == []
              and conditional.get('hasNext') is False and conditional.get('nextCursor') is None,'ORDERS')
    finally:
        await market.aclose()
try:
    mode, account = sys.argv[1], int(sys.argv[2])
    value = sys.argv[3] if len(sys.argv) == 4 else None
    if mode == 'preflight': value = json.loads(value)
    config = load_live_strategy_config('/app/live-config/strategy.yaml')
    # 새 토큰은 기존 토큰을 무효화할 수 있으므로, 앱이 멈춘 preflight 단계에서만 별도 조회합니다.
    # 실행 중인 기존·신규 앱에는 새 토큰을 발급하지 않고 해당 앱의 최신 대사 결과를 확인합니다.
    if mode == 'preflight': asyncio.run(asyncio.wait_for(verify_flat_broker(account),timeout=40))
    repo = Repository(config.db_path, backend='mysql', initialize=False, dashboard=True)
    try:
        state = original['read_state'](repo)
        rows = repo._execute("SELECT /*+ MAX_EXECUTION_TIME(3000) */ name, JSON_OBJECT("
            "'run_id',JSON_EXTRACT(payload,'$.run_id'),'draining',JSON_EXTRACT(payload,'$.draining'),"
            "'cancel_type',JSON_TYPE(JSON_EXTRACT(payload,'$.cancel_requests')),"
            "'cancel_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.cancel_requests')),"
            "'baseline_type',JSON_TYPE(JSON_EXTRACT(payload,'$.baseline')),"
            "'baseline_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.baseline'))) "
            "FROM pq_controls WHERE namespace=%s AND name IN (%s,%s,%s) LIMIT 4",
            (repo.namespace,'trade_control_state','live_portfolio_v1','fractional_strategy_v1'),fetch='all')
        extra = {name:json.loads(payload) for name,payload in rows}
        check = original['need']
        check(len(rows) == 3 and set(extra) == {'trade_control_state','live_portfolio_v1','fractional_strategy_v1'},'MISSING_STATE')
        trade, portfolio, broker = (extra[key] for key in ('trade_control_state','live_portfolio_v1','fractional_strategy_v1'))
        check(isinstance(trade.get('run_id'),str) and trade['run_id'] and trade.get('draining') is False,'TRADE_STATE')
        check(portfolio.get('cancel_type') == 'ARRAY' and type(portfolio.get('cancel_count')) is int
              and portfolio['cancel_count'] == 0,'PENDING_SELL')
        check(broker.get('baseline_type') == 'OBJECT' and type(broker.get('baseline_count')) is int
              and broker['baseline_count'] == 0,'POSITIONS')
        current = datetime.now(timezone.utc)
        pending = repo._execute("SELECT /*+ MAX_EXECUTION_TIME(3000) */ EXISTS(SELECT 1 FROM pq_order_intents "
            "FORCE INDEX(ix_namespace_captured) WHERE namespace=%s AND captured_at>=%s "
            "AND payload->>'$.kind'='dashboard_command' AND payload->>'$.status'='pending' "
            "AND payload->>'$.action' IN ('start','stop_all','sell_symbol') "
            "AND payload->>'$.run_id'=%s AND JSON_TYPE(JSON_EXTRACT(payload,'$.account_seq'))='INTEGER' "
            "AND CAST(payload->>'$.account_seq' AS UNSIGNED)=%s LIMIT 1)",
            (repo.namespace,(current-timedelta(seconds=60)).replace(tzinfo=None),trade['run_id'],account),fetch='one')
        check(isinstance(pending,(tuple,list)) and len(pending) == 1 and type(pending[0]) is int and pending[0] == 0,'PENDING_SELL')
    finally:
        repo.close()
    current = datetime.now(timezone.utc)
    result = original['validate'](state,account,mode,current,value=value,
                                config_blockers=config.configuration_blockers(current))
    print(json.dumps(result))
except Exception as error:
    code = str(error) if isinstance(error,original['NotReady']) else 'CHECK_ERROR'
    print('SQ_CHECK_FAILED='+code,file=sys.stderr)
    raise SystemExit(1)
'''


def manual_guard_program(source):
    need(hashlib.sha256(source.encode()).hexdigest() == HASHES['live_update_guard.py'], 'GUARD_SOURCE_CHANGED')
    return "original={'__name__':'reviewed_manual_guard'}\nexec(compile("+repr(source)+",'<reviewed-guard>','exec'),original)\n"+GUARD_DRIVER


def configure_hooks(controller, program, args):
    original_api = controller.paper.api
    def api(path):
        result = original_api(path)
        if path == 'commits/main':
            controller.require(result.get('sha') == TARGET,'PINNED_MAIN_CHANGED')
        return result
    controller.paper.api = api
    def guard(container, account, mode='running', value=None, *, compose=None, env=None):
        authorize(args,now())
        controller.require(mode in ('running','preflight','started'),'INVALID_MANUAL_GUARD_MODE')
        arguments = ['python','-',mode,str(account)] + ([] if value is None else [value])
        command = controller.DOCKER+['exec','-i',container] if container else compose+['run','--rm','--no-deps','-T','live-app']
        result = json.loads(controller.run(command+arguments,input=program,env=env,timeout=60))
        authorize(args,now())
        controller.require(result.get('account_seq') == account,'GUARD_ACCOUNT_MISMATCH')
        return result
    controller.guard = guard


def execute(controller, directory, args):
    with ExitStack() as stack:
        for name in ('live-cd','cd'):
            descriptor = os.open('/run/sessionquant-'+name+'.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
            stack.callback(os.close,descriptor)
            info = os.fstat(descriptor)
            need(stat.S_ISREG(info.st_mode) and info.st_uid == 0,'UNSAFE_LOCK')
            fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
        authorize(args,now())
        need(not RECEIPT.exists(),'MANUAL_ATTEMPT_ALREADY_CONSUMED')
        need(controller.ENABLED.is_file() and not (STATE/'attempt.json').exists() and not controller.GATE.exists(),'CD_NOT_READY')
        need(controller.paper.api('commits/main')['sha'] == TARGET,'PINNED_MAIN_CHANGED')
        runs = controller.paper.api('actions/workflows/ci.yml/runs?branch=main&event=push&head_sha='+TARGET+'&per_page=20')['workflow_runs']
        need(controller.paper.ci_passed(runs,TARGET),'MAIN_CI_NOT_SUCCESSFUL')
        old, _ = controller.owned_runtime()
        need(controller.build_info(container=old['Id'])['revision'] == EXPECTED_OLD,'UNEXPECTED_RUNTIME_REVISION')
        account = controller.runtime_account(old)
        controller.snapshot_configuration(); controller.verify_applied_environment(old)
        controller.guard(old['Id'],account)
        authorize(args,now())
        owner = uuid4().hex
        save_exclusive(RECEIPT,{'owner':owner,'revision':TARGET,'previous_revision':EXPECTED_OLD,'consumed_at':now().isoformat(),
            'expires_at':EXPIRES.isoformat(),'exception':'market_time_only','source_directory':str(directory),'source_hashes':HASHES})
        print('이번 1회 시간대 예외를 기록했습니다. 빈 계좌·미실행 매매·백업 등 나머지 배포 검사를 유지합니다.',flush=True)
        try:
            controller.deliver()
            status = json.loads((STATE/'status.json').read_text())
            need(status.get('status') == 'COMPLETE' and status.get('revision') == TARGET,'MANUAL_DEPLOYMENT_NOT_COMPLETE')
            save_exclusive(RECEIPT.with_name(RECEIPT.stem+'-result.json'),{'owner':owner,'status':'COMPLETE','finished_at':now().isoformat()})
            print('지정 버전 배포와 매매 시작 대기를 확인했습니다. 자동 매매 시작은 요청하지 않았습니다.',flush=True)
        except BaseException as error:
            try:
                save_exclusive(RECEIPT.with_name(RECEIPT.stem+'-result.json'),{'owner':owner,'status':'REVIEW_REQUIRED',
                    'finished_at':now().isoformat(),'error_type':type(error).__name__})
            except OSError:
                print('결과 기록 실패: RESULT_RECORD_FAILED. 기존 소비 기록과 CD 기록을 보존합니다.',file=sys.stderr)
            raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--allow-market-window',action='store_true')
    parser.add_argument('--revision',required=True)
    args = parser.parse_args(argv)
    authorize(args,now())
    need(os.geteuid() == 0 and os.uname().nodename.split('.')[0] == 'sessionquant-paper','WRONG_HOST_OR_USER')
    os.umask(0o077); sys.dont_write_bytecode = True
    def interrupted(signum,frame): raise KeyboardInterrupt
    for signum in (signal.SIGTERM,signal.SIGHUP): signal.signal(signum,interrupted)
    STATE.mkdir(mode=0o700,parents=True,exist_ok=True)
    info = STATE.lstat(); need(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077,'UNSAFE_STATE_DIRECTORY')
    need(not RECEIPT.exists(),'MANUAL_ATTEMPT_ALREADY_CONSUMED')
    print('고정 커밋의 제어 파일을 내려받아 해시를 검사합니다.',flush=True)
    directory = fetch_dependencies(); controller = load_controller(directory)
    configure_hooks(controller,manual_guard_program((directory/'live_update_guard.py').read_text()),args)
    execute(controller,directory,args)


if __name__ == '__main__':
    try: main()
    except (Exception,KeyboardInterrupt) as error:
        code = str(error) if type(error) is ValueError else type(error).__name__
        print('일회성 수동 배포 중단:',code,file=sys.stderr)
        print('기록된 시도·게이트·복구 표시를 보존합니다. 이미 소비된 예외를 자동 재시도하지 않습니다.',file=sys.stderr)
        raise SystemExit(1) from None
