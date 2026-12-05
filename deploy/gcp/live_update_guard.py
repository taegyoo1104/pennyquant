#!/usr/bin/env python3
"""실계좌 교체 전후에 고정된 제어 행만 읽는다. 증권사 요청이나 주문은 실행하지 않는다."""
from datetime import datetime, timedelta, timezone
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
    fields = ('mode', 'account_seq', 'running', 'heartbeat', 'started_at', 'reconciled',
              'observed_at', 'halt_reasons', 'entry_blockers', 'status', 'pending_manual_sells')
    projection = ["'%s',JSON_EXTRACT(payload,'$.%s')" % (key, key) for key in fields]
    for name in ('positions', 'orders', 'exit_intents'):
        projection.extend((f"'{name}_type',JSON_TYPE(JSON_EXTRACT(payload,'$.{name}'))",
                           f"'{name}_count',JSON_LENGTH(JSON_EXTRACT(payload,'$.{name}'))"))
    projection.append("'statuses',IF(JSON_LENGTH(JSON_EXTRACT(payload,'$.orders'))<="
                      + str(ORDER_LIMIT) + ",JSON_EXTRACT(payload,'$.orders.*.status'),NULL)")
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


def validate(state, account, mode, now, *, value=None, config_blockers=()):
    need(type(account) is int and account > 0 and mode in {'running', 'preflight', 'started'}, 'ARGUMENT')
    need(set(state) == set(NAMES), 'MISSING_STATE')
    trade, portfolio, broker, adapter = (state[name] for name in NAMES)
    need(trade.get('mode') == 'live' and trade.get('running') is False
         and type(trade.get('account_seq')) is int and trade['account_seq'] == account, 'TRADE_STATE')
    need(not trade.get('pending_manual_sells'), 'PENDING_SELL')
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
                              config_blockers=config.configuration_blockers(now))))


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        code = str(error) if isinstance(error, NotReady) else 'CHECK_ERROR'
        print('SQ_CHECK_FAILED=' + code, file=sys.stderr)
        raise SystemExit(1) from None
