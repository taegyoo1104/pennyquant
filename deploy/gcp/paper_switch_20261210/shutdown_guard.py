"""실계좌에서 모의매매로 전환하기 위한 조회 전용 종료 검사."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import stat
import sys
import time
from types import SimpleNamespace

REVISION = '0b9a1499edc16d91f63630d5e678ef83f9c7fcf9'
GUARD_SHA256 = '3bc2fb14b5057fd1d4e2d20c11656eb15f9a1fbf76bc28354ea04c678d4d6753'
GATE = Path('/app/live-config/cd-maintenance.json')


class ShutdownNotReady(ValueError):
    """외부에 출력해도 되는 고정 검사 코드."""


def need(condition, code):
    if not condition:
        raise ShutdownNotReady(code)


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        need(result.tzinfo is not None, 'FRESHNESS')
        return result
    except (TypeError, ValueError):
        raise ShutdownNotReady('FRESHNESS') from None


def empty_shape(row, field, kind, code):
    count = row.get(field + '_count')
    need(row.get(field + '_type') == kind and type(count) is int and count == 0, code)


def validate_shutdown(state, account, run_id, now, *, guard, gate_created_at=None):
    """매매 중인 빈 계좌도 종료할 수 있다. 저장된 매매 상태는 바꾸지 않는다."""
    need(type(account) is int and account > 0 and isinstance(now, datetime)
         and now.tzinfo is not None, 'ARGUMENT')
    need(set(state) == set(guard.NAMES) and all(isinstance(row, dict) for row in state.values()), 'MISSING_STATE')
    trade, portfolio, broker, adapter = (state[name] for name in guard.NAMES)
    actual_run = trade.get('run_id')
    need(isinstance(actual_run, str) and re.fullmatch('[0-9a-f]{32}', actual_run)
         and (run_id is None or run_id == actual_run), 'RUN_ID_MISMATCH')
    need(trade.get('mode') == 'live' and type(trade.get('running')) is bool
         and type(trade.get('account_seq')) is int and trade['account_seq'] == account, 'TRADE_STATE')
    need(trade.get('pending_manual_sells') is None or trade.get('pending_manual_sells') == [], 'PENDING_SELL')
    pending = trade.get('pending_capital_commands')
    need(type(pending) is int and pending == 0, 'PENDING_CAPITAL_ADJUSTMENT')
    guard.validate_capital_schema(portfolio)
    guard.validate_auto_capital(trade, portfolio, account)
    need(portfolio.get('mode') == 'live' and all(type(row.get('account_seq')) is int
         and row['account_seq'] == account for row in (portfolio, broker)), 'ACCOUNT_MATCH')
    need(adapter.get('mode') == 'live' and type(adapter.get('reconciled')) is bool,
         'RECONCILIATION_FORMAT')
    for row in (adapter, broker):
        reasons = row.get('halt_reasons')
        need(isinstance(reasons, list), 'RECONCILIATION_FORMAT')
        need('holdings_mismatch' not in reasons, 'HOLDINGS_MISMATCH')
        need('external_open_order' not in reasons, 'EXTERNAL_OPEN_ORDER')
        need(not reasons, 'RECONCILIATION_HALTED')
    for row in (portfolio, adapter):
        empty_shape(row, 'positions', 'OBJECT', 'POSITIONS')
    empty_shape(broker, 'baseline', 'OBJECT', 'BASELINE_HOLDINGS')
    empty_shape(portfolio, 'exit_intents', 'OBJECT', 'EXIT_INTENTS')
    empty_shape(portfolio, 'cancel_requests', 'ARRAY', 'PENDING_CANCELLATIONS')
    for row, terminal in ((portfolio, {'filled', 'cancelled', 'rejected'}),
                          (broker, {'FILLED', 'CANCELED', 'REJECTED'})):
        count, statuses = row.get('orders_count'), row.get('statuses')
        statuses = [] if statuses is None and type(count) is int and count == 0 else statuses
        need(row.get('orders_type') == 'OBJECT' and type(count) is int and 0 <= count <= guard.ORDER_LIMIT
             and isinstance(statuses, list) and len(statuses) == count
             and all(type(value) is str and value in terminal for value in statuses), 'ORDERS')
    observed, heartbeat = timestamp(adapter.get('observed_at')), timestamp(trade.get('heartbeat'))
    for value in (observed, heartbeat):
        need(0 <= (now - value).total_seconds() <= 90, 'FRESHNESS')
    barrier = None
    if gate_created_at is not None:
        barrier = timestamp(gate_created_at)
        need(0 <= (now - barrier).total_seconds() <= 300, 'GATE_TIME')

    # 자격 조회가 늦은 경우에도 실제 조건주문과 다른 차단 사유를 먼저 구분한다.
    blocks = [adapter.get('entry_blockers'), broker.get('entry_blockers')]
    need(isinstance(blocks[0], list) and isinstance(blocks[1], list), 'RECONCILIATION_FORMAT')
    condition = broker.get('conditional_status')
    need(condition != 'PRESENT' and all('external_conditional_order' not in item for item in blocks),
         'EXTERNAL_CONDITIONAL_ORDER')
    need(all(item in ([], ['conditional_orders_unverified']) for item in blocks), 'ENTRY_BLOCKED')
    need(condition in ('CLEAR', 'UNVERIFIED'), 'CONDITIONAL_CHECK_FORMAT')
    checked = timestamp(broker.get('conditional_at'))
    need(checked <= now, 'FRESHNESS')
    # get_order()는 계좌 대사 도중 이전 observed_at과 함께 false를 기록한다.
    # 기록이 끝날 때까지 기다릴 수만 있다. false는 어떤 경우에도 통과시키지 않는다.
    need(adapter['reconciled'] is True, 'WAIT_RECONCILIATION')
    need(not any(blocks) and condition == 'CLEAR' and (now - checked).total_seconds() < 30
         and (barrier is None or checked >= barrier), 'WAIT_CONDITIONAL_CHECK')
    if barrier is not None:
        need(observed >= barrier and heartbeat >= barrier, 'WAIT_POST_GATE_RECONCILIATION')
    return {'status': 'READY', 'run_id': actual_run, 'trading_running': trade['running'],
            'reconciled_at': observed.isoformat()}


def read_shutdown_state(repo, guard):
    """고정 제어 행의 크기·형식만 추가로 읽는다. 원본 주문 목록은 읽지 않는다."""
    state = guard.read_state(repo)
    rows = repo._execute(
        "SELECT /*+ MAX_EXECUTION_TIME(3000) */ name,JSON_OBJECT("
        "'conditional_status',JSON_EXTRACT(payload,'$.conditional_orders_check.status'),"
        "'conditional_at',JSON_EXTRACT(payload,'$.conditional_orders_check.checked_at'),"
        "'baseline_type',JSON_TYPE(JSON_EXTRACT(payload,'$.baseline')),"
        "'baseline_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.baseline')),"
        "'cancel_requests_type',JSON_TYPE(JSON_EXTRACT(payload,'$.cancel_requests')),"
        "'cancel_requests_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.cancel_requests'))) "
        'FROM pq_controls WHERE namespace=%s AND name IN (%s,%s) LIMIT 3',
        (repo.namespace, 'fractional_strategy_v1', 'live_portfolio_v1'), fetch='all')
    need(len(rows) == 2 and {row[0] for row in rows} == {'fractional_strategy_v1', 'live_portfolio_v1'},
         'MISSING_STATE')
    for name, payload in rows:
        need(name in state, 'MISSING_STATE')
        state[name].update(json.loads(payload))
    return state


def verify_gate(owner, created_at, *, path=GATE, owner_uid=0):
    if owner is None:
        need(created_at is None and not path.exists() and not path.is_symlink(), 'UNEXPECTED_GATE')
        return
    need(isinstance(owner, str) and re.fullmatch('[0-9a-f]{32}', owner)
         and isinstance(created_at, str), 'GATE_ARGUMENT')
    info = path.lstat()
    need(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == owner_uid
         and not info.st_mode & 0o022 and info.st_size <= 4096, 'UNSAFE_GATE')
    value = json.loads(path.read_text())
    need(type(value.get('version')) is int and value['version'] == 1 and value.get('owner') == owner
         and value.get('revision') == REVISION and value.get('created_at') == created_at, 'GATE_OWNER_MISMATCH')


WAIT_LIMITS = {
    'WAIT_RECONCILIATION': 'RECONCILIATION_TIMEOUT',
    'WAIT_CONDITIONAL_CHECK': 'CONDITIONAL_CHECK_TIMEOUT',
    'WAIT_POST_GATE_RECONCILIATION': 'POST_GATE_RECONCILIATION_TIMEOUT',
}


def wait_for_snapshot(repo, guard, options):
    """한 번의 컨테이너 조회에서 갱신 중인 행만 짧게 기다린다. 매번 새 스냅샷을 사용한다."""
    until = time.monotonic() + 60
    run_id = options['run_id']
    incomplete = None
    waiting = set()
    timeout = 'RECONCILIATION_TIMEOUT'
    while time.monotonic() < until:
        guard.off_hours(datetime.now(timezone.utc))
        verify_gate(options['gate_owner'], options['gate_created_at'])
        # 두 SELECT 사이에 주문·포지션이 갱신돼도 서로 다른 시점의 행을 섞지 않는다.
        repo._execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        with repo.transaction():
            state = read_shutdown_state(repo, guard)
        now = datetime.now(timezone.utc)
        guard.off_hours(now)
        verify_gate(options['gate_owner'], options['gate_created_at'])
        try:
            result = validate_shutdown(state, options['account'], run_id, now, guard=guard,
                                       gate_created_at=options['gate_created_at'])
            need(incomplete is None or timestamp(result['reconciled_at']) > incomplete, 'WAIT_RECONCILIATION')
        except ShutdownNotReady as error:
            code = str(error)
            if code not in WAIT_LIMITS:
                raise
            run_id = state[guard.NAMES[0]]['run_id']
            if code == 'WAIT_RECONCILIATION':
                observed = timestamp(state[guard.NAMES[3]]['observed_at'])
                incomplete = max(incomplete or observed, observed)
            waiting.add(code)
            timeout = WAIT_LIMITS[code]
            time.sleep(min(1, max(0, until - time.monotonic())))
        else:
            need(time.monotonic() < until, timeout)
            return dict(result, waited=sorted(waiting))
    raise ShutdownNotReady(timeout)


def probe_main(guard_source, options):
    """컨테이너 안에서 실행한다. API 클라이언트와 주문 실행기는 생성하지 않는다."""
    namespace = {'__name__': 'fixed_live_update_guard'}
    try:
        need(hashlib.sha256(guard_source.encode()).hexdigest() == GUARD_SHA256, 'GUARD_HASH_MISMATCH')
        exec(compile(guard_source, '<fixed-live-update-guard>', 'exec'), namespace)
        guard = SimpleNamespace(**namespace)
        from sessionquant.database.repository import Repository
        from sessionquant.live.strategy_config import load_live_strategy_config
        config = load_live_strategy_config('/app/live-config/strategy.yaml')
        guard.off_hours(datetime.now(timezone.utc))
        verify_gate(options['gate_owner'], options['gate_created_at'])
        repo = Repository(config.db_path, backend='mysql', initialize=False, dashboard=True)
        try:
            result = wait_for_snapshot(repo, guard, options)
        finally:
            repo.close()
        print(json.dumps(result))
    except Exception as error:
        code = str(error) if isinstance(error, (ShutdownNotReady, namespace.get('NotReady', ShutdownNotReady))) else 'CHECK_ERROR'
        if not re.fullmatch('[A-Z_]{1,64}', code):
            code = 'CHECK_ERROR'
        print('SQ_CHECK_FAILED=' + code, file=sys.stderr)
        raise SystemExit(1) from None


def probe_source(guard_source, account=1, run_id=None, gate_owner=None, gate_created_at=None):
    options = {'account': account, 'run_id': run_id, 'gate_owner': gate_owner, 'gate_created_at': gate_created_at}
    return Path(__file__).read_text() + '\nprobe_main(' + repr(guard_source) + ', ' + repr(options) + ')\n'
