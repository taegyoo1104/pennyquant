"""계좌별 미국 주식 수수료율을 신규 주문의 비용 추정에만 사용한다."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import re

from ..collectors.common import CapabilityUnavailable
from ..models import utc


KST = timezone(timedelta(hours=9))


def commission_day(now: datetime) -> date:
    """공식 수수료 적용 기간은 한국 날짜를 기준으로 판정한다."""
    try:
        return utc(now).astimezone(KST).date()
    except (TypeError, ValueError) as exc:
        raise CapabilityUnavailable('수수료 확인 시각의 시간대가 필요합니다.') from exc


def _day(value, field: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise CapabilityUnavailable('계좌 수수료의 ' + field + ' 날짜 형식이 올바르지 않습니다.')
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CapabilityUnavailable('계좌 수수료의 적용 날짜가 올바르지 않습니다.') from exc


def commission_estimate(rows, now: datetime) -> Decimal:
    """현재 적용되는 미국 요율 중 큰 값을 사용하며 면제 구간은 가정하지 않는다.

    commissionRate는 백분율이 아닌 소수 비율이다. 예를 들어 0.001은
    0.1%이다. 실제 비용은 주문 조회의 누적 commission과 tax로 확정한다.
    """
    today = commission_day(now)
    if not isinstance(rows, list):
        raise CapabilityUnavailable('계좌 수수료 응답이 목록이 아닙니다.')
    current = []
    for row in rows:
        if not isinstance(row, dict):
            raise CapabilityUnavailable('계좌 수수료 항목 형식이 올바르지 않습니다.')
        if row.get('marketCountry') != 'US':
            continue
        if 'commissionRate' not in row:
            raise CapabilityUnavailable('계좌 수수료율이 누락되었습니다.')
        start = _day(row.get('startDate'), '시작')
        end = _day(row.get('endDate'), '종료')
        if start is not None and end is not None and start > end:
            raise CapabilityUnavailable('계좌 수수료의 적용 기간이 뒤바뀌었습니다.')
        if (start is not None and today < start) or (end is not None and today > end):
            continue
        raw = row['commissionRate']
        if not isinstance(raw, str):
            raise CapabilityUnavailable('계좌 수수료율은 소수 비율 문자열이어야 합니다.')
        try:
            rate = Decimal(raw)
        except InvalidOperation as exc:
            raise CapabilityUnavailable('계좌 수수료율을 확인할 수 없습니다.') from exc
        if not rate.is_finite() or not Decimal(0) <= rate < Decimal(1):
            raise CapabilityUnavailable('계좌 수수료율은 0 이상 1 미만이어야 합니다.')
        current.append(rate)
    if not current:
        raise CapabilityUnavailable('현재 적용되는 미국 주식 계좌 수수료율이 없습니다. 신규 매수를 보류합니다.')
    return max(current)


async def load_commission_estimate(market, now: datetime) -> Decimal:
    """계좌 조회 실패를 0원 수수료로 바꾸지 않고 신규 진입을 보류한다."""
    try:
        rows = await market._get('/api/v1/commissions', account=True)
        return commission_estimate(rows, now)
    except CapabilityUnavailable:
        raise
    except Exception as exc:
        raise CapabilityUnavailable('계좌 수수료 조회에 실패했습니다. 신규 매수를 보류합니다.') from exc
