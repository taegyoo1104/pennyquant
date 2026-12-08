"""완전한 거래 내역의 중복 수량을 비교해 자동 입출금 반영안을 만든다.

증권사 현금과 장부의 일치 확인, 주문 중지 확인, 실제 반영은 호출자의 책임이다.
반영안의 상태와 모든 자금 원장은 같은 DB 트랜잭션에서 저장해야 한다. 확인 전에는
기존 상태를 유지해야 재시도에서도 같은 거래 ID와 금액이 나온다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .capital_transactions import CashMovement


VERSION = 1
SUPPORTED_STATE_VERSIONS = frozenset({VERSION})
LOOKBACK_DAYS = 7
MAX_WINDOW_DAYS = 31
MAX_MOVEMENTS = 500
KST = ZoneInfo('Asia/Seoul')
_STATE_KEYS = {'version', 'account_seq', 'baseline_at', 'covered_from', 'covered_through',
               'capital_revision', 'entries'}
_ENTRY_KEYS = {'fingerprint', 'count', 'settlement_date', 'occurred_at', 'transaction_type',
               'currency', 'amount', 'classification', 'reason'}


@dataclass(frozen=True)
class ScanWindow:
    from_date: date | None
    to_date: date | None
    status: str
    reason: str


@dataclass(frozen=True)
class CapitalFlow:
    id: str
    amount: Decimal
    source_time: datetime
    source_kind: str


@dataclass(frozen=True)
class SyncPlan:
    state: dict | None
    flows: tuple[CapitalFlow, ...]
    status: str
    reason: str


def _timestamp(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('시간대가 있는 시각이 필요합니다.')
    return value.astimezone(timezone.utc)


def _date(value):
    if not isinstance(value, str):
        raise ValueError('날짜 형식이 올바르지 않습니다.')
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError('날짜 형식이 올바르지 않습니다.')
    return parsed


def _stored_time(value):
    if not isinstance(value, str):
        raise ValueError('시각 형식이 올바르지 않습니다.')
    return _timestamp(datetime.fromisoformat(value))


def _integer(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError('정수 범위가 올바르지 않습니다.')
    return value


def _entry_values(entry):
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise ValueError('거래 항목 구조가 올바르지 않습니다.')
    if not isinstance(entry['fingerprint'], str) or not re.fullmatch('[0-9a-f]{64}', entry['fingerprint']):
        raise ValueError('거래 지문이 올바르지 않습니다.')
    _integer(entry['count'], 1)
    settled = _date(entry['settlement_date'])
    happened = _stored_time(entry['occurred_at'])
    for key in ('transaction_type', 'currency', 'reason'):
        if not isinstance(entry[key], str) or not 1 <= len(entry[key]) <= 64:
            raise ValueError('거래 분류가 올바르지 않습니다.')
    if entry['classification'] not in {'capital', 'ignored', 'review'}:
        raise ValueError('거래 분류가 올바르지 않습니다.')
    amount = entry['amount']
    if entry['classification'] == 'capital':
        if entry['currency'] != 'USD' or not isinstance(amount, str) or len(amount) > 30:
            raise ValueError('자금 변경 금액이 올바르지 않습니다.')
        parsed = Decimal(amount)
        if not parsed.is_finite() or not parsed or parsed != parsed.quantize(Decimal('.01')):
            raise ValueError('자금 변경 금액은 0이 아닌 센트 단위여야 합니다.')
        if format(parsed, '.2f') != amount:
            raise ValueError('자금 변경 금액의 저장 형식이 올바르지 않습니다.')
    elif amount is not None:
        raise ValueError('미확인 또는 제외 거래에는 반영할 금액이 없어야 합니다.')
    return settled, happened


def _validated_state(state, now):
    if not isinstance(state, dict) or set(state) != _STATE_KEYS:
        raise ValueError('저장 상태 구조가 올바르지 않습니다.')
    if type(state['version']) is not int or state['version'] != VERSION:
        raise ValueError('지원하지 않는 저장 상태입니다.')
    _integer(state['account_seq'], 1)
    _integer(state['capital_revision'])
    baseline = _stored_time(state['baseline_at'])
    first, last = _date(state['covered_from']), _date(state['covered_through'])
    today = now.astimezone(KST).date()
    if baseline > now or not baseline.astimezone(KST).date() <= last <= today:
        raise ValueError('저장된 기준 시각과 조회 범위가 맞지 않습니다.')
    if first != last - timedelta(days=LOOKBACK_DAYS - 1):
        raise ValueError('저장된 조회 범위가 올바르지 않습니다.')
    entries = state['entries']
    if not isinstance(entries, list) or len(entries) > MAX_MOVEMENTS:
        raise ValueError('저장된 거래 내역 한도를 초과했습니다.')
    seen, total = set(), 0
    for entry in entries:
        settled, happened = _entry_values(entry)
        if entry['fingerprint'] in seen or not first <= settled <= last or happened > now:
            raise ValueError('저장된 거래 내역이 중복되거나 범위를 벗어났습니다.')
        seen.add(entry['fingerprint'])
        total += entry['count']
    if total > MAX_MOVEMENTS:
        raise ValueError('저장된 거래 내역 한도를 초과했습니다.')
    return baseline, last


def scan_window(state: dict | None, now: datetime) -> ScanWindow:
    """최근 7일과 마지막 확인 뒤의 공백을 포함한 결제일 범위를 돌려준다."""
    try:
        now = _timestamp(now)
        today = now.astimezone(KST).date()
        first = today - timedelta(days=LOOKBACK_DAYS - 1)
        if state is not None:
            _, covered = _validated_state(state, now)
            # 이전 확인 날짜도 다시 읽어 같은 날 뒤늦게 도착한 거래를 확인한다.
            first = min(first, covered)
        if (today - first).days + 1 > MAX_WINDOW_DAYS:
            return ScanWindow(None, None, 'REVIEW', 'COVERAGE_GAP')
        return ScanWindow(first, today, 'READY', 'COMPLETE_RANGE_REQUIRED')
    except (ValueError, TypeError, InvalidOperation, OverflowError):
        return ScanWindow(None, None, 'REVIEW', 'INVALID_STATE_OR_TIME')


def _snapshot(movements, window, now):
    entries, total = {}, 0
    for movement in movements:
        total += 1
        if total > MAX_MOVEMENTS:
            raise ValueError('거래 내역 한도를 초과했습니다.')
        if type(movement.settlement_date) is not date:
            raise ValueError('결제일 형식이 올바르지 않습니다.')
        if movement.amount is not None and not isinstance(movement.amount, Decimal):
            raise ValueError('거래 금액은 Decimal이어야 합니다.')
        entry = {
            'fingerprint': movement.fingerprint, 'count': 1,
            'settlement_date': movement.settlement_date.isoformat(),
            'occurred_at': _timestamp(movement.occurred_at).isoformat(),
            'transaction_type': movement.transaction_type, 'currency': movement.currency,
            'amount': None if movement.amount is None else str(movement.amount),
            'classification': movement.classification, 'reason': movement.reason,
        }
        if movement.amount is not None:
            # 두 자리로 반올림하기 전에 센트 단위인지 검사한다.
            if not movement.amount.is_finite() or movement.amount != movement.amount.quantize(Decimal('.01')):
                raise ValueError('센트 단위를 넘는 거래 금액입니다.')
            entry['amount'] = format(movement.amount, '.2f')
        settled, happened = _entry_values(entry)
        if not window.from_date <= settled <= window.to_date or happened > now:
            raise ValueError('거래가 확인한 시간 범위를 벗어났습니다.')
        previous = entries.get(entry['fingerprint'])
        if previous:
            if {**previous, 'count': 1} != entry:
                raise ValueError('같은 거래 지문의 내용이 다릅니다.')
            previous['count'] += 1
        else:
            entries[entry['fingerprint']] = entry
    return entries


def _flow_id(account_seq, fingerprint, occurrence):
    # 동일 금액·시각의 별도 거래도 수량별 고유 ID를 갖는다.
    identity = json.dumps([account_seq, fingerprint], separators=(',', ':')).encode('ascii')
    return f'toss-cash-{sha256(identity).hexdigest()}-{occurrence}'


def plan(state: dict | None, movements: tuple[CashMovement, ...], *, account_seq: int,
         now: datetime, capital_revision: int) -> SyncPlan:
    """완전한 조회 결과를 비교하되 주문·잔고 확인 전에는 상태를 확정하지 않는다.

    BASELINE은 과거 내역을 소모하며 자금 변경을 만들지 않는다. READY의 반영안은
    실제 반영이 끝나야 저장할 수 있다. REVIEW와 UNCHANGED는 기존 상태를 유지한다.
    """
    def review(reason):
        return SyncPlan(state, (), 'REVIEW', reason)

    try:
        now = _timestamp(now)
        _integer(account_seq, 1)
        _integer(capital_revision)
    except (ValueError, TypeError, OverflowError):
        return review('INVALID_CONTEXT')
    window = scan_window(state, now)
    if window.status != 'READY':
        return review(window.reason)
    if state is not None:
        if state['account_seq'] != account_seq:
            return review('ACCOUNT_CHANGED')
        if state['capital_revision'] != capital_revision:
            return review('CAPITAL_REVISION_CHANGED')
    try:
        entries = _snapshot(movements, window, now)
    except (ValueError, TypeError, AttributeError, InvalidOperation, OverflowError):
        return review('INVALID_SNAPSHOT')

    flows = []
    if state is not None:
        baseline = _stored_time(state['baseline_at'])
        previous = {item['fingerprint']: item for item in state['entries']
                    if window.from_date <= _date(item['settlement_date']) <= window.to_date}
        for fingerprint, old in previous.items():
            current = entries.get(fingerprint)
            if current is None or current['count'] < old['count']:
                return review('ACCEPTED_MOVEMENT_DISAPPEARED')
            if {**current, 'count': old['count']} != old:
                return review('ACCEPTED_MOVEMENT_CHANGED')
        for fingerprint, current in entries.items():
            accepted_count = previous.get(fingerprint, {}).get('count', 0)
            if current['count'] == accepted_count:
                continue
            if _stored_time(current['occurred_at']) < baseline:
                return review('LATE_BASELINE_MOVEMENT')
            if current['classification'] == 'review':
                return review('MOVEMENT_REQUIRES_REVIEW')
            if current['classification'] == 'capital':
                for occurrence in range(accepted_count + 1, current['count'] + 1):
                    flows.append(CapitalFlow(
                        _flow_id(account_seq, fingerprint, occurrence), Decimal(current['amount']),
                        _stored_time(current['occurred_at']), current['transaction_type']))
    else:
        baseline = now

    flows.sort(key=lambda flow: (flow.source_time, flow.id))
    cutoff = window.to_date - timedelta(days=LOOKBACK_DAYS - 1)
    proposed = {
        'version': VERSION, 'account_seq': account_seq, 'baseline_at': baseline.isoformat(),
        'covered_from': cutoff.isoformat(), 'covered_through': window.to_date.isoformat(),
        'capital_revision': capital_revision + len(flows),
        'entries': [entries[key] for key in sorted(entries)
                    if _date(entries[key]['settlement_date']) >= cutoff],
    }
    if state is None:
        return SyncPlan(proposed, (), 'BASELINE', 'HISTORY_BASELINED')
    if proposed == state:
        return SyncPlan(state, (), 'UNCHANGED', 'NO_NEW_MOVEMENTS')
    return SyncPlan(proposed, tuple(flows), 'READY', 'NEW_CAPITAL_MOVEMENTS' if flows else 'COVERAGE_UPDATED')
