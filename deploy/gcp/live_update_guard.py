#!/usr/bin/env python3
"""실계좌 교체 전후에 고정된 제어 행만 읽는다. 증권사 요청이나 주문은 실행하지 않는다."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import sys

NAMES = ('trade_control_state', 'live_portfolio_v1', 'fractional_strategy_v1', 'live_adapter_status')
ORDER_LIMIT = 5000
MIN_OPEN_BUFFER_SECONDS = 90 * 60


class NotReady(ValueError):
    """계좌·원문 대신 고정된 검사 코드만 외부에 전달한다."""


def need(condition, code):
    if not condition:
        raise NotReady(code)


def off_hours(now, *, min_open_seconds=MIN_OPEN_BUFFER_SECONDS):
    """휴일·조기 폐장·서머타임을 반영하고 다음 개장 직전에는 교체하지 않는다."""
    from sessionquant.market.bars import calendar, NY
    day = now.astimezone(NY).date()
    for offset in range(9):
        date = day + timedelta(days=offset)
        cal = calendar(date.year)
        if not cal.is_session(str(date)):
            continue
        opened = cal.session_open(str(date)).to_pydatetime()
        closed = cal.session_close(str(date)).to_pydatetime()
        need(not opened <= now < closed, 'MARKET_WINDOW')
        if opened > now:
            need((opened - now).total_seconds() >= min_open_seconds, 'MARKET_OPEN_NEAR')
            return
    raise NotReady('CALENDAR_UNCONFIRMED')


def read_state(repo):
    fields = ('mode', 'account_seq', 'run_id', 'version', 'capital_revision', 'running', 'heartbeat', 'started_at', 'reconciled',
              'observed_at', 'halt_reasons', 'entry_blockers', 'status', 'pending_manual_sells')
    projection = ["'%s',JSON_EXTRACT(payload,'$.%s')" % (key, key) for key in fields]
    projection.extend(("'capital_version',JSON_EXTRACT(payload,'$.capital.version')",
                       "'capital_ledger_revision',JSON_EXTRACT(payload,'$.capital.capital_revision')"))
    for name in ('positions', 'orders', 'exit_intents'):
        projection.extend((f"'{name}_type',JSON_TYPE(JSON_EXTRACT(payload,'$.{name}'))",
                           f"'{name}_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.{name}'))"))
    projection.append("'statuses',IF(JSON_LENGTH(JSON_EXTRACT(payload,'$.orders'))<="
                      + str(ORDER_LIMIT) + ",JSON_EXTRACT(payload,'$.orders.*.status'),NULL)")
    projection.append("'equity',IF(name='live_portfolio_v1',JSON_EXTRACT(payload,'$.equity'),NULL)")
    # 전체 금융 이력을 읽지 않고 같은 실행·계좌의 최근 자금 조정 요청 유무만 확인한다.
    # 배포 인계 표시 이후 앱도 조정을 차단하므로 종료 직전 검사와 함께 경쟁을 막는다.
    projection.append("'pending_capital_commands',IF(name='trade_control_state',EXISTS("
        "SELECT 1 FROM pq_order_intents AS pending FORCE INDEX (ix_namespace_captured) "
        "WHERE pending.namespace=pq_controls.namespace "
        "AND pending.captured_at>=UTC_TIMESTAMP(6)-INTERVAL 60 SECOND "
        "AND pending.payload->>'$.kind'='dashboard_command' "
        "AND pending.payload->>'$.action'='adjust_capital' "
        "AND pending.payload->>'$.status'='pending' "
        "AND JSON_EXTRACT(pending.payload,'$.run_id')=JSON_EXTRACT(pq_controls.payload,'$.run_id') "
        "AND JSON_EXTRACT(pending.payload,'$.account_seq')=JSON_EXTRACT(pq_controls.payload,'$.account_seq') "
        "LIMIT 1),0)")
    rows = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ name,JSON_OBJECT('
        + ','.join(projection) + ') FROM pq_controls WHERE namespace=%s AND name IN (%s,%s,%s,%s)',
        (repo.namespace, *NAMES), fetch='all')
    return {name: json.loads(payload) for name, payload in rows}


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        need(result.tzinfo is not None, 'FRESHNESS')
        return result
    except (TypeError, ValueError):
        raise NotReady('FRESHNESS') from None


def capital_equity(portfolio):
    """자금 변경 뒤 예산 검사는 계좌의 미배정 현금 대신 전략 총자산을 사용한다."""
    try:
        equity = Decimal(str(portfolio.get('equity')))
    except (InvalidOperation, TypeError, ValueError):
        raise NotReady('CAPITAL_EQUITY') from None
    need(equity.is_finite() and equity >= 0, 'CAPITAL_EQUITY')
    return equity


def validate_capital_schema(portfolio):
    """입출금 장부를 읽을 수 없는 이전 이미지로 교체하지 않는다."""
    version = portfolio.get('version')
    def unused_revision(value):
        return value is None or type(value) is int and value == 0
    # 이전 검사 자료의 생략된 형식은 그대로 허용한다. DB 조회에는 실제 버전이 포함된다.
    if version is None:
        need(unused_revision(portfolio.get('capital_revision'))
             and unused_revision(portfolio.get('capital_ledger_revision')), 'CAPITAL_SCHEMA')
        return
    need(type(version) is int and version in {1, 2, 3}, 'CAPITAL_SCHEMA')
    revision = portfolio.get('capital_revision')
    ledger_revision = portfolio.get('capital_ledger_revision')
    if version < 3:
        need(unused_revision(revision) and unused_revision(ledger_revision), 'CAPITAL_SCHEMA')
        return
    need(type(revision) is int and revision > 0 and type(ledger_revision) is int
         and revision == ledger_revision and type(portfolio.get('capital_version')) is int
         and portfolio['capital_version'] == 1, 'CAPITAL_SCHEMA')
    capital_equity(portfolio)
    # 호스트의 최신 검사기를 후보 이미지 안에서 실행해도 구버전 판독기는 통과시키지 않는다.
    from sessionquant.portfolio import broker
    need(version in getattr(broker, 'SUPPORTED_STATE_VERSIONS', {1, 2}), 'CAPITAL_READER_UNSUPPORTED')


def configuration_blockers(config, state, now):
    """배포 사전 검사와 실제 프로그램이 같은 배정 자금으로 최소 금액을 검사한다."""
    portfolio = state.get('live_portfolio_v1') or {}
    validate_capital_schema(portfolio)
    if portfolio.get('version') == 3:
        return config.configuration_blockers(now, allocated_equity=capital_equity(portfolio))
    # 자금 변경 전 버전의 설정 판독기에도 같은 호출 형식을 유지한다.
    return config.configuration_blockers(now)


def validate(state, account, mode, now, *, value=None, config_blockers=()):
    need(type(account) is int and account > 0 and mode in {'running', 'preflight', 'started'}, 'ARGUMENT')
    need(set(state) == set(NAMES), 'MISSING_STATE')
    trade, portfolio, broker, adapter = (state[name] for name in NAMES)
    need(trade.get('mode') == 'live' and trade.get('running') is False
         and type(trade.get('account_seq')) is int and trade['account_seq'] == account, 'TRADE_STATE')
    need(not trade.get('pending_manual_sells'), 'PENDING_SELL')
    pending_capital = trade.get('pending_capital_commands', 0)
    need(type(pending_capital) is int and pending_capital == 0, 'PENDING_CAPITAL_ADJUSTMENT')
    validate_capital_schema(portfolio)
    need(portfolio.get('mode') == 'live' and all(type(row.get('account_seq')) is int
         and row['account_seq'] == account for row in (portfolio, broker)), 'ACCOUNT_MATCH')
    need(adapter.get('mode') == 'live' and adapter.get('reconciled') is True
         and adapter.get('halt_reasons') == [] and adapter.get('entry_blockers') == [], 'RECONCILIATION')
    for row in (portfolio, adapter):
        need(row.get('positions_type') == 'OBJECT' and row.get('positions_count') == 0, 'POSITIONS')
    need(portfolio.get('exit_intents_type') == 'OBJECT' and portfolio.get('exit_intents_count') == 0,
         'EXIT_INTENTS')
    for row, terminal in ((portfolio, {'filled', 'cancelled', 'rejected'}),
                          (broker, {'FILLED', 'CANCELED', 'REJECTED'})):
        count, statuses = row.get('orders_count'), row.get('statuses')
        statuses = [] if statuses is None and count == 0 else statuses
        need(row.get('orders_type') == 'OBJECT' and type(count) is int and 0 <= count <= ORDER_LIMIT
             and isinstance(statuses, list) and len(statuses) == count
             and all(type(status) is str and status in terminal for status in statuses), 'ORDERS')
    stamps = [adapter.get('observed_at')]
    if mode != 'preflight':
        stamps.append(trade.get('heartbeat'))
    for stamp in stamps:
        need(0 <= (now - timestamp(stamp)).total_seconds() <= 90, 'FRESHNESS')
    if mode == 'started':
        need(timestamp(value) <= timestamp(trade.get('started_at')) <= now, 'NEW_SESSION')
        need(trade.get('status') in {'WAITING', 'WARMING'}, 'NEW_SESSION_STATE')
    if mode == 'preflight':
        need(isinstance(value, list) and value == list(config_blockers), 'PREFLIGHT_BLOCKERS')
    return {'account_seq': account, 'buy_blockers': list(config_blockers)}


def main(argv=None):
    from sessionquant.database.repository import Repository
    from sessionquant.live.strategy_config import load_live_strategy_config
    args = sys.argv[1:] if argv is None else argv
    need(len(args) in (2, 3), 'ARGUMENT')
    mode, account = args[0], int(args[1])
    value = args[2] if len(args) == 3 else None
    if mode == 'preflight':
        value = json.loads(value)
    config = load_live_strategy_config('/app/live-config/strategy.yaml')
    # 90분은 중지 전 전체 작업 예산이다. 백업 후에는 남은 시작·검증 예산만 요구한다.
    margin = MIN_OPEN_BUFFER_SECONDS if mode == 'running' else 300
    off_hours(datetime.now(timezone.utc), min_open_seconds=margin)
    repo = Repository(config.db_path, backend='mysql', initialize=False, dashboard=True)
    try:
        state = read_state(repo)
    finally:
        repo.close()
    # 조회 도중 갱신된 heartbeat도 조회 완료 시각을 기준으로 검증한다.
    now = datetime.now(timezone.utc)
    off_hours(now, min_open_seconds=margin)
    print(json.dumps(validate(state, account, mode, now, value=value,
                              config_blockers=configuration_blockers(config, state, now))))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        code = str(error) if isinstance(error, NotReady) else 'CHECK_ERROR'
        print('SQ_CHECK_FAILED=' + code, file=sys.stderr)
        raise SystemExit(1) from None
