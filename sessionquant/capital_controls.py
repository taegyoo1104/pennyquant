"""관리자가 요청한 전략 배정금만 변경한다. 은행 이체·증권사 주문은 하지 않는다."""
from datetime import datetime, timezone
from decimal import InvalidOperation
from uuid import uuid4

from .models import utc
from .portfolio.models import CENT, decimal, serialize
from .trading_controls import KEY, command_is_pending

ACTION = 'adjust_capital'
TABLE = 'capital_flows'
AUTO_SYNC_KEY = 'live_capital_sync_status'


def _require_manual_capital_locked(repo):
    """매매 제어 잠금 뒤 최신 자동 반영 상태를 읽어 두 방식의 중복 반영을 막는다."""
    def check(status):
        if status is None or (isinstance(status, dict) and status.get('enabled') is False):
            return status
        if isinstance(status, dict) and status.get('enabled') is True:
            raise ValueError('입출금 자동 확인이 활성화되어 수동 자금 변경을 받지 않습니다. 자동 반영 상태를 확인하세요.')
        raise ValueError('입출금 자동 확인 설정을 확인하지 못했습니다. 수동 자금 변경을 보류합니다.')

    # MySQL의 일반 조회는 앞선 트랜잭션 스냅샷을 볼 수 있다. 같은 행의 현재
    # 값을 잠금 조회하며 자동 반영과 동일하게 매매 제어 → 자동 상태 순서를 지킨다.
    repo.update_control(AUTO_SYNC_KEY, check, None)


def checked_amount(value):
    """반올림으로 사용자가 입력한 입출금 금액을 바꾸지 않는다."""
    amount = decimal(value, '전략 자금 변경 금액')
    try:
        valid = bool(amount) and len(format(amount, 'f')) <= 30 and amount == amount.quantize(CENT)
    except InvalidOperation:
        valid = False
    if not valid:
        raise ValueError('변경 금액은 0이 아닌 달러 금액을 소수점 두 자리까지 입력하세요.')
    return amount


def _revision(value):
    if type(value) is not int or value < 0:
        raise ValueError('현재 자금 기록을 다시 확인하세요.')
    return value


def _fresh(value, now):
    try:
        return 0 <= (utc(now) - utc(value)).total_seconds() <= 30
    except (ValueError, TypeError, AttributeError):
        return False


def _flat_orders(orders):
    return isinstance(orders, dict) and all(isinstance(row, dict)
        and str(row.get('status')).lower() in {'filled', 'cancelled', 'canceled', 'rejected'}
        for row in orders.values())


def _validate_context(repo, control, now, *, run_id, account_seq):
    """계좌 조회 결과와 주문 대기 상태를 고정된 제어 행에서 다시 검증한다."""
    from .live.cd_gate import maintenance_blocked, MAINTENANCE_MESSAGE
    if maintenance_blocked():
        raise ValueError(MAINTENANCE_MESSAGE)
    if (repo.get_control('runtime_kind') != 'live_strategy'
            or control.get('mode') != 'live' or control.get('run_id') != run_id
            or type(account_seq) is not int or account_seq <= 0
            or control.get('account_seq') != account_seq or control.get('armed') is not True
            or control.get('running') is not False or not _fresh(control.get('heartbeat'), now)
            or control.get('pending_manual_sells')
            or (control.get('draining') and control.get('status') != 'STOPPED')):
        raise ValueError('매매를 중지하고 보유·미체결·청산 처리가 끝난 현재 실행에서 요청하세요.')
    identity = repo.get_control('live_strategy_identity_v1') or {}
    portfolio = repo.get_control('live_portfolio_v1') or {}
    broker = repo.get_control('fractional_strategy_v1') or {}
    adapter = repo.get_control('live_adapter_status') or {}
    execution = repo.get_control('live_execution_status') or {}
    if (identity.get('version') != 1 or identity.get('account_seq') != account_seq
            or any(row.get('account_seq') != account_seq for row in (portfolio, broker))
            or portfolio.get('mode') != 'live' or adapter.get('mode') != 'live'
            or execution.get('execution_mode') != 'live' or execution.get('account_seq') != account_seq
            or execution.get('ready') is not True or execution.get('blockers') != []
            or not _fresh(execution.get('checked_at'), now)
            or adapter.get('reconciled') is not True or not _fresh(adapter.get('observed_at'), now)
            or adapter.get('halt_reasons') != [] or adapter.get('entry_blockers') != []
            or portfolio.get('positions') != {} or adapter.get('positions') != {}
            or broker.get('baseline') != {} or broker.get('halt_reasons') != []
            or portfolio.get('exit_intents') != {} or portfolio.get('cancel_requests') != []
            or not _flat_orders(portfolio.get('orders')) or not _flat_orders(broker.get('orders'))):
        raise ValueError('같은 계좌의 최신 잔고·주문 대사가 끝나고 보유·미체결이 없어야 합니다.')
    return portfolio, adapter


def _pending_other(repo, control, now, command_id):
    return any(row.get('id') != command_id and command_is_pending(row, now)
        and row.get('run_id') == control.get('run_id')
        and row.get('account_seq') == control.get('account_seq')
        for row in repo.pending_dashboard_commands(now))


def request_capital_adjustment(repo, *, amount, expected_revision, run_id,
                               environment, now=None, command_id=None):
    """인증된 화면은 요청만 남기며 실행 엔진이 다시 검사한 뒤 원자적으로 반영한다."""
    from .dashboard_mode import require_writable_dashboard
    from .dashboard.access import protected
    require_writable_dashboard()
    if environment != 'LIVE_LOCAL':
        raise ValueError('운영 자금 변경은 실계좌 전략 관리 화면에서 요청하세요.')
    amount, expected_revision = checked_amount(amount), _revision(expected_revision)
    now = utc(now or datetime.now(timezone.utc))
    cid = command_id or 'capital-' + uuid4().hex
    if not isinstance(cid, str) or not 1 <= len(cid) <= 128:
        raise ValueError('자금 변경 요청 식별자가 올바르지 않습니다.')
    result = []

    def locked(control):
        _require_manual_capital_locked(repo)
        account = control.get('account_seq')
        previous = repo.get_record('order_intents', cid)
        if previous is not None:
            if any(previous.get(key) != value for key, value in {
                    'action': ACTION, 'run_id': run_id, 'account_seq': account,
                    'amount': str(amount), 'expected_revision': expected_revision}.items()):
                raise ValueError('같은 요청 식별자로 다른 금액을 변경할 수 없습니다.')
            result.append(previous)
            return control
        portfolio, adapter = _validate_context(repo, control, now, run_id=run_id, account_seq=account)
        revision = (portfolio.get('capital') or {}).get('capital_revision', 0)
        if _revision(revision) != expected_revision:
            raise ValueError('자금 기록이 변경됐습니다. 화면을 새로고침하고 다시 확인하세요.')
        if _pending_other(repo, control, now, cid):
            raise ValueError('다른 매매·자금 요청을 처리 중입니다. 완료 후 다시 확인하세요.')
        after = decimal(portfolio['cash']) + amount
        if after < 0 or after > decimal(adapter['cash_buying_power'], nonnegative=True):
            raise ValueError('변경 후 전략 현금이 실제 계좌의 달러 매수 가능 금액 범위여야 합니다.')
        request = {'id': cid, 'kind': 'dashboard_command', 'action': ACTION, 'symbol': None,
            'run_id': run_id, 'account_seq': account, 'requested_at': now.isoformat(), 'status': 'pending',
            'amount': str(amount), 'expected_revision': expected_revision,
            'requested_by': 'dashboard_admin' if protected() else 'local_operator'}
        repo.record('order_intents', request)
        result.append(request)
        return control

    repo.update_control(KEY, locked, {})
    return result[0]


def apply_capital_command(repo, broker, control, request, now):
    """동시 화면 조작도 같은 제어 행의 잠금으로 직렬화한다."""
    if not getattr(repo, '_in_transaction', False):
        raise RuntimeError('자금 변경은 엔진 트랜잭션 안에서만 처리할 수 있습니다.')
    result = []

    def locked(current):
        _require_manual_capital_locked(repo)
        if any(current.get(key) != control.get(key) for key in ('mode', 'account_seq', 'run_id')):
            raise ValueError('자금 변경 중 실행 식별자가 바뀌었습니다.')
        if any(current.get(key) != control.get(key) for key in ('running', 'draining')):
            raise ValueError('매매 실행 상태가 변경됐습니다. 자금 변경을 다시 확인하세요.')
        result.append(_apply_capital_command_locked(repo, broker, control, request, now))
        return current

    repo.update_control(KEY, locked, {})
    return result[0]


def _apply_capital_command_locked(repo, broker, control, request, now):
    """엔진 트랜잭션 안에서 요청·영수증·장부를 함께 커밋한다."""
    from .trading_controls import acknowledge
    now = utc(now)
    if not getattr(repo, '_in_transaction', False):
        raise RuntimeError('자금 변경은 엔진 트랜잭션 안에서만 처리할 수 있습니다.')
    if (getattr(broker, 'execution_mode', None) != 'live'
            or request.get('action') != ACTION
            or request.get('requested_by') not in {'dashboard_admin', 'local_operator'}
            or request.get('run_id') != control.get('run_id')
            or request.get('account_seq') != broker.account_seq
            or not command_is_pending(request, now)):
        raise ValueError('자금 변경 요청의 실행·계좌·유효시간을 확인하지 못했습니다.')
    amount = checked_amount(request.get('amount'))
    existing = repo.get_record(TABLE, request['id'])
    if existing is not None:
        if (existing.get('account_seq') != broker.account_seq
                or decimal(existing['amount']) != amount):
            raise ValueError('기록된 자금 변경 요청 내용이 다릅니다.')
        acknowledge(repo, request, message='이미 반영한 전략 자금 변경입니다.')
        return existing
    _, adapter = _validate_context(repo, control, now,
        run_id=control.get('run_id'), account_seq=broker.account_seq)
    if (_revision(request.get('expected_revision')) != broker.capital.capital_revision
            or _pending_other(repo, control, now, request['id'])):
        raise ValueError('자금 기록 또는 대기 요청이 변경됐습니다. 새로 확인하세요.')
    if (broker.failed or not broker.ready or broker.positions or broker.get_open_orders() or broker.exit_intents
            or broker.cancel_requests or broker.cash + amount < 0
            or broker.cash + amount > decimal(adapter['cash_buying_power'], nonnegative=True)):
        raise ValueError('현재 전략 현금·보유·주문 상태에서 자금을 변경할 수 없습니다.')
    receipt = broker.apply_capital_flow(request['id'], amount, now, capital_change_verified=True)
    acknowledge(repo, request, message='전략 배정금을 반영했습니다. 계좌 이체·매매 시작은 실행하지 않았습니다.')
    return serialize(receipt)
