"""오프라인 재생의 명시적 입출금 일정과 입출금 중립 성과를 검증한다."""
from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re

from ..portfolio.models import aware, decimal, serialize

MAX_SCHEDULE_FLOWS = 4096
MAX_SCHEDULE_BYTES = 2 * 1024 * 1024


class CapitalScheduleInfeasible(ValueError):
    """일정은 유효하지만 해당 독립 장부의 현금으로 적용할 수 없다."""
    def __init__(self, event_id, message):
        super().__init__(message)
        self.event_id = event_id


def normalize_flows(flows, *, starts_at=None, ends_at=None) -> list[dict]:
    """입출금은 시장 자료와 별도로 지정하며, 기간 밖 일정을 버리지 않는다."""
    if flows is None:
        return []
    if not isinstance(flows, (list, tuple)) or len(flows) > MAX_SCHEDULE_FLOWS:
        raise ValueError('입출금 일정은 최대 4096건의 목록이어야 합니다.')
    first = aware(starts_at) if starts_at is not None else None
    last = aware(ends_at) if ends_at is not None else None
    result, seen, previous = [], set(), None
    for raw in flows:
        if not isinstance(raw, dict) or set(raw) != {'event_id', 'amount', 'occurred_at'}:
            raise ValueError('입출금 일정에는 event_id, amount, occurred_at만 필요합니다.')
        event_id = raw['event_id']
        if not isinstance(event_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', event_id):
            raise ValueError('입출금 식별자는 영문·숫자·마침표·밑줄·콜론·하이픈 1~128자여야 합니다.')
        if event_id in seen:
            raise ValueError('입출금 식별자를 일정 안에서 중복 사용할 수 없습니다.')
        amount = decimal(raw['amount'], '입출금 금액')
        if amount == 0 or abs(amount) > Decimal('1000000000') or amount != amount.quantize(Decimal('.01')):
            raise ValueError('입출금은 0이 아닌 센트 단위 금액이며 절댓값 10억 달러 이하여야 합니다.')
        stamp = aware(raw['occurred_at'])
        if previous is not None and stamp < previous:
            raise ValueError('입출금 일정은 시각 순서로 정렬되어야 합니다.')
        if (first is not None and stamp < first) or (last is not None and stamp > last):
            raise ValueError('입출금 시각이 재생 자료의 시작·종료 범위를 벗어났습니다.')
        result.append({'event_id': event_id, 'amount': amount, 'occurred_at': stamp})
        seen.add(event_id)
        previous = stamp
    return result


def load_flows(path: str | Path | None) -> list[dict]:
    if path is None:
        return []
    path = Path(path)
    with path.open('rb') as stream:
        data = stream.read(MAX_SCHEDULE_BYTES + 1)
    if len(data) > MAX_SCHEDULE_BYTES:
        raise ValueError('입출금 일정 파일은 2 MiB 이하여야 합니다.')
    return normalize_flows(json.loads(data.decode('utf-8-sig'), parse_float=Decimal))


def flow_document(flows) -> list[dict]:
    """설정 식별과 보고서에는 금융 숫자를 문자열로 고정한다."""
    return serialize(normalize_flows(flows))


def maximum_drawdown(curve, initial_capital, *, has_flows=False, final_index=None) -> Decimal:
    """입출금이 있으면 자산 금액 대신 연결 수익 지수의 최대 낙폭을 계산한다."""
    initial = decimal(initial_capital, '초기 자금', positive=True)
    peak, drawdown = Decimal(1), Decimal(0)
    for point in curve:
        value = point.get('return_index')
        if value is None:
            if has_flows:
                raise ValueError('입출금이 있는 성과 곡선에 수익 지수가 없습니다.')
            value = decimal(point['equity']) / initial
        else:
            value = decimal(value)
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    if final_index is not None:
        value = decimal(final_index)
        peak = max(peak, value)
        drawdown = max(drawdown, (peak - value) / peak)
    return drawdown
