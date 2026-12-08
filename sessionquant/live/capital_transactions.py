"""토스 거래내역에서 확정된 달러 자금 이동만 구분한다. 주문·송금은 하지 않는다."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re

import httpx

from ..collectors.common import CapabilityUnavailable, DataQualityError
from ..models import utc


TRANSACTION_TYPES = ('DEPOSIT', 'WITHDRAWAL', 'EXCHANGE_IN', 'EXCHANGE_OUT',
                     'DIVIDEND', 'INTEREST', 'FEE', 'SECURITIES_TRANSFER_IN', 'SECURITIES_TRANSFER_OUT')
MAX_PAGES, MAX_ROWS, MAX_SECONDS = 5, 500, 30
_FIELDS = ('transactionType', 'marketCountry', 'currency', 'symbol', 'assetClass', 'isinCode',
           'quantity', 'filledPrice', 'amount', 'commission', 'tax', 'netAmount', 'exchangeRate',
           'settlementDate', 'settled', 'transactionTime', 'isCancellation')
_NUMBERS = ('quantity', 'filledPrice', 'amount', 'commission', 'tax', 'netAmount', 'exchangeRate')
_DIRECTIONS = {'DEPOSIT': 1, 'WITHDRAWAL': -1, 'EXCHANGE_IN': 1, 'EXCHANGE_OUT': -1}


@dataclass(frozen=True)
class CashMovement:
    fingerprint: str
    settlement_date: date
    occurred_at: datetime
    transaction_type: str
    currency: str
    amount: Decimal | None
    classification: str
    reason: str


def _money(value, *, nullable=True):
    if value is None and nullable:
        return None
    if (not isinstance(value, str) or not 1 <= len(value) <= 30
            or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value)):
        raise DataQualityError('거래내역 금액 형식을 확인하지 못했습니다.')
    number = Decimal(value)
    canonical = format(number, 'f')
    return canonical.rstrip('0').rstrip('.') if '.' in canonical else canonical


def parse_cash_movement(row, *, received_at=None):
    """식별자가 없는 공급자 내역은 알려진 필드의 지문으로만 표현한다."""
    if not isinstance(row, dict) or not set(_FIELDS).issubset(row):
        raise DataQualityError('거래내역 필수 항목이 누락됐습니다.')
    normalized = {key: row[key] for key in _FIELDS}
    for key in ('transactionType', 'marketCountry', 'currency'):
        if not isinstance(row[key], str) or not 1 <= len(row[key]) <= 64:
            raise DataQualityError('거래내역 유형·통화 형식을 확인하지 못했습니다.')
    for key in ('symbol', 'assetClass', 'isinCode'):
        if row[key] is not None and (not isinstance(row[key], str) or not 1 <= len(row[key]) <= 128):
            raise DataQualityError('거래내역 상품 형식을 확인하지 못했습니다.')
    if row['settled'] is not True or type(row['isCancellation']) is not bool:
        raise DataQualityError('입출금 거래내역의 결제·취소 상태가 명확하지 않습니다.')
    for key in _NUMBERS:
        normalized[key] = _money(row[key], nullable=key not in {'commission', 'tax'})
    try:
        settlement = date.fromisoformat(row['settlementDate'])
        if row['settlementDate'] != settlement.isoformat():
            raise ValueError('결제일 형식')
        occurred = utc(row['transactionTime'])
        if occurred > utc(received_at or datetime.now(timezone.utc)):
            raise ValueError('미래 처리 시각')
    except (ValueError, TypeError, AttributeError):
        raise DataQualityError('거래내역 결제일·처리 시각을 확인하지 못했습니다.') from None
    normalized['settlementDate'], normalized['transactionTime'] = settlement.isoformat(), occurred.isoformat()
    currency, kind = row['currency'], row['transactionType']
    if currency in {'USD', 'KRW'} and row['marketCountry'] != {'USD': 'US', 'KRW': 'KR'}[currency]:
        raise DataQualityError('거래내역의 시장과 통화가 일치하지 않습니다.')
    fingerprint = sha256(json.dumps(normalized, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    classification, reason, amount = 'review', 'UNKNOWN_TRANSACTION_TYPE', None
    if currency == 'KRW':
        classification, reason = 'ignored', 'KRW_OUTSIDE_STRATEGY'
    elif currency != 'USD':
        reason = 'UNSUPPORTED_CURRENCY'
    elif row['isCancellation']:
        reason = 'CANCELLATION'
    elif kind in {'DIVIDEND', 'INTEREST', 'FEE'}:
        reason = 'INVESTMENT_CASH_FLOW'
    elif kind in {'SECURITIES_TRANSFER_IN', 'SECURITIES_TRANSFER_OUT'}:
        reason = 'SECURITIES_TRANSFER'
    elif kind in _DIRECTIONS:
        if any(row[key] is not None for key in ('assetClass', 'symbol', 'isinCode', 'quantity', 'filledPrice')):
            reason = 'NON_CASH_ASSET'
        elif any(Decimal(normalized[key]) != 0 for key in ('commission', 'tax')):
            reason = 'CASH_FEES_OR_TAX'
        elif normalized['netAmount'] is None or normalized['amount'] is None:
            raise DataQualityError('입출금의 확정 정산 금액이 누락됐습니다.')
        else:
            net = Decimal(normalized['netAmount'])
            if net <= 0 or net.as_tuple().exponent < -2:
                reason = 'NON_CENT_AMOUNT'
            else:
                classification, reason = 'capital', 'USD_CASH_FLOW'
                amount = net if _DIRECTIONS[kind] > 0 else net.copy_negate()
    return CashMovement(fingerprint, settlement, occurred, kind, currency, amount, classification, reason)


def _account(market):
    account = getattr(market, 'account_seq', None)
    if type(account) is not int or account < 1:
        raise CapabilityUnavailable('거래내역을 조회할 실계좌가 확인되지 않았습니다.')
    return account


async def _snapshot_pass(market, from_date, to_date, account):
    cursor, seen, movements = None, set(), []
    for _ in range(MAX_PAGES):
        if _account(market) != account:
            raise DataQualityError('거래내역 조회 중 계좌가 변경됐습니다.')
        page = await market.transactions_page(from_date=from_date, to_date=to_date, cursor=cursor, limit=100)
        if _account(market) != account:
            raise DataQualityError('거래내역 조회 중 계좌가 변경됐습니다.')
        if (not isinstance(page, dict) or not {'transactions', 'hasNext', 'nextCursor'}.issubset(page)
                or not isinstance(page['transactions'], list) or len(page['transactions']) > 100
                or type(page['hasNext']) is not bool):
            raise DataQualityError('거래내역 페이지 형식을 확인하지 못했습니다.')
        if len(movements) + len(page['transactions']) > MAX_ROWS:
            raise CapabilityUnavailable('거래내역 조회 한도를 넘어 전체 내역을 확인하지 못했습니다.')
        received = datetime.now(timezone.utc)
        for row in page['transactions']:
            movement = parse_cash_movement(row, received_at=received)
            if not from_date <= movement.settlement_date <= to_date:
                raise DataQualityError('요청한 결제일 범위 밖의 거래내역입니다.')
            movements.append(movement)
        following = page['nextCursor']
        if not page['hasNext']:
            if following is not None:
                raise DataQualityError('거래내역 다음 페이지 상태가 일치하지 않습니다.')
            # 같은 내용의 별도 거래를 합치지 않는다. 순서만 정규화해 두 번 비교한다.
            return tuple(sorted(movements, key=lambda row: (row.occurred_at, row.settlement_date, row.fingerprint)))
        if not isinstance(following, str) or not following or following in seen:
            raise DataQualityError('거래내역 다음 페이지 커서가 없거나 반복됐습니다.')
        seen.add(following)
        cursor = following
    raise CapabilityUnavailable('거래내역 페이지 한도에 도달해 전체 내역을 확인하지 못했습니다.')


async def fetch_cash_snapshot(market, from_date: date, to_date: date) -> tuple[CashMovement, ...]:
    """계좌별 완전한 두 조회가 일치할 때만 반환한다. 실패한 부분 결과는 사용하지 않는다."""
    if type(from_date) is not date or type(to_date) is not date or from_date > to_date:
        raise DataQualityError('거래내역 조회 기간을 확인하세요.')
    account = _account(market)
    if not callable(getattr(market, 'transactions_page', None)):
        raise CapabilityUnavailable('거래내역 조회를 지원하는 토스 연결이 필요합니다.')
    try:
        async with asyncio.timeout(MAX_SECONDS):
            first = await _snapshot_pass(market, from_date, to_date, account)
            second = await _snapshot_pass(market, from_date, to_date, account)
            if first != second:
                raise DataQualityError('두 번 조회한 거래내역이 달라 자동 자금 반영을 보류합니다.')
            return first
    except (CapabilityUnavailable, DataQualityError):
        raise
    except (httpx.HTTPError, TimeoutError):
        # 응답 본문·헤더·키·계좌 정보는 화면이나 저장 상태에 전달하지 않는다.
        raise CapabilityUnavailable('거래내역 전체 조회를 완료하지 못했습니다. 다음 조회에서 다시 확인합니다.') from None
    except (ValueError, TypeError, KeyError, AttributeError):
        raise DataQualityError('거래내역 응답을 확인하지 못해 자동 자금 반영을 보류합니다.') from None
