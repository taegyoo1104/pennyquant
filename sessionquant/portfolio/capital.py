"""명시적 입출금과 Decimal 시간가중 수익률을 계산한다.

증권사 잔고 변화로 입출금을 추정하지 않는다. 입출금 직전의 수익률 지수를
보존하고 변경 후 자산을 다음 구간의 기준으로 삼는다. 전액 출금한 계좌도
재입금할 때까지 이전 수익률 지수를 유지한다.
"""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation, localcontext

from .models import CENT, ZERO, aware, decimal, serialize


ONE = Decimal('1')
MAX_CAPITAL_FLOWS = 4096


def _flow_values(event_id, amount, occurred_at):
    if not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 200:
        raise ValueError('입출금에는 1~200자의 고유 ID가 필요합니다.')
    amount = decimal(amount, 'capital_flow')
    try:
        valid_amount = amount and len(format(amount, 'f')) <= 30 and amount == amount.quantize(CENT)
    except InvalidOperation:
        valid_amount = False
    if not valid_amount:
        raise ValueError('입출금 금액은 0이 아닌 센트 단위 달러 금액이어야 합니다.')
    return event_id, amount, aware(occurred_at)


class CapitalLedger:
    """최초 원금, 입출금 확인 기록과 구간별 수익률 기준을 보관한다.

    내부 기록은 한도 도달 시 새 요청을 거절하며 임의 삭제하지 않는다.
    실계좌는 영구 원장에 확인 기록을 저장하고 작은 요약만 남긴다.
    """

    def __init__(self, initial_capital):
        self.initial_capital = decimal(initial_capital, 'initial_capital', positive=True)
        self.net_contributions = self.initial_capital
        self.reference_equity = self.initial_capital
        self.linked_index = ONE
        self.day_start_index = ONE
        self.day_start_contributions = self.initial_capital
        self.events = {}
        self.capital_revision = 0
        self.external_receipts = False
        self.deposits = ZERO
        self.withdrawals = ZERO

    def return_index(self, equity):
        equity = decimal(equity, 'equity')
        if self.reference_equity == 0:
            if equity != 0:
                raise ValueError('전액 출금한 장부의 자산은 명시적 재입금 전까지 0이어야 합니다.')
            return self.linked_index
        # 수천 번의 명시적 입출금을 이어도 일반 금액 계산의 반올림을 누적하지 않는다.
        with localcontext() as context:
            context.prec = 50
            return self.linked_index * (equity / self.reference_equity)

    def start_day(self, equity):
        self.day_start_index = self.return_index(equity)
        self.day_start_contributions = self.net_contributions

    def summary(self, equity, day_start_equity):
        equity = decimal(equity, 'equity')
        index = self.return_index(equity)
        return {
            'initial_capital': self.initial_capital,
            'net_contributions': self.net_contributions,
            'net_pnl': equity - self.net_contributions,
            'total_return': index - ONE,
            'daily_return': index / self.day_start_index - ONE if self.day_start_index > 0 else None,
            'daily_pnl': (equity - decimal(day_start_equity, 'day_start_equity')
                          - (self.net_contributions - self.day_start_contributions)),
            'return_index': index,
            'capital_revision': self.capital_revision,
        }

    def receipt(self, event_id):
        return deepcopy(self.events.get(event_id))

    def prune_receipts(self, keep=1):
        """같은 트랜잭션에서 영구 입출금 원장을 함께 저장할 때만 사용한다.

        이후 새 요청마다 영구 원장의 ID 중복 검사를 호출자가 수행해야 한다.
        여기서 제거한 확인 기록도 영구 원장에서는 삭제하지 않는다.
        """
        if type(keep) is not int or not 1 <= keep <= MAX_CAPITAL_FLOWS:
            raise ValueError('보관할 입출금 확인 기록 수가 올바르지 않습니다.')
        self.external_receipts = True
        self.events = dict(list(self.events.items())[-keep:])

    def use_external_history(self):
        self.prune_receipts(keep=1)

    def existing(self, event_id, amount, occurred_at):
        event_id, amount, occurred_at = _flow_values(event_id, amount, occurred_at)
        previous = self.events.get(event_id)
        if previous is not None:
            if previous['amount'] != amount or previous['occurred_at'] != occurred_at:
                raise ValueError('같은 입출금 ID를 다른 금액·시각으로 재사용할 수 없습니다.')
            return deepcopy(previous)
        return None

    def apply(self, event_id, amount, occurred_at, *, equity, history_verified=False):
        event_id, amount, occurred_at = _flow_values(event_id, amount, occurred_at)
        previous = self.existing(event_id, amount, occurred_at)
        if previous is not None:
            return previous
        if self.external_receipts and history_verified is not True:
            raise ValueError('영구 입출금 원장에서 고유 ID 중복 여부를 먼저 확인해야 합니다.')
        if len(self.events) >= MAX_CAPITAL_FLOWS:
            raise ValueError('입출금 기록 한도에 도달했습니다. 기록을 보존하는 이전 절차가 필요합니다.')
        if self.events and occurred_at < next(reversed(self.events.values()))['occurred_at']:
            raise ValueError('입출금은 시간 순서대로 반영해야 합니다.')
        equity = decimal(equity, 'equity')
        if equity <= 0 and not (equity == 0 and self.reference_equity == 0 and amount > 0):
            raise ValueError('자산이 0 이하인 손실 장부의 원금을 입출금으로 재설정할 수 없습니다.')
        after = equity + amount
        if after < 0:
            raise ValueError('현재 전략 자산보다 많이 출금할 수 없습니다.')
        index = self.return_index(equity)
        if index <= 0:
            raise ValueError('양수인 수익률 기준을 확인할 수 없습니다.')
        receipt = {'event_id': event_id, 'amount': amount, 'occurred_at': occurred_at,
                   'equity_before': equity, 'equity_after': after, 'return_index': index,
                   'net_contributions': self.net_contributions + amount,
                   'capital_revision': self.capital_revision + 1}
        self.reference_equity = after
        self.linked_index = index
        self.net_contributions += amount
        self.deposits += max(ZERO, amount)
        self.withdrawals += max(ZERO, -amount)
        self.capital_revision += 1
        self.events[event_id] = receipt
        if self.external_receipts:
            self.prune_receipts(keep=1)
        return deepcopy(receipt)

    def to_state(self):
        return serialize({'version': 1, 'initial_capital': self.initial_capital,
                          'net_contributions': self.net_contributions,
                          'reference_equity': self.reference_equity, 'linked_index': self.linked_index,
                          'day_start_index': self.day_start_index,
                          'day_start_contributions': self.day_start_contributions,
                          'capital_revision': self.capital_revision,
                          'external_receipts': self.external_receipts,
                          'deposits': self.deposits, 'withdrawals': self.withdrawals,
                          'events': list(self.events.values())})

    @classmethod
    def from_state(cls, state, *, initial_capital, day_start_equity):
        result = cls(initial_capital)
        if state is None:
            # 이전 장부의 원금은 현재 현금이 아니라 최초 설정 금액이다.
            result.day_start_index = decimal(day_start_equity) / result.initial_capital
            return result
        expected = {'version', 'initial_capital', 'net_contributions', 'reference_equity',
                    'linked_index', 'day_start_index', 'day_start_contributions', 'events',
                    'capital_revision', 'external_receipts', 'deposits', 'withdrawals'}
        if (not isinstance(state, dict) or set(state) != expected
                or type(state['version']) is not int or state['version'] != 1):
            raise ValueError('지원하지 않는 입출금 장부 형식입니다.')
        if decimal(state['initial_capital'], positive=True) != result.initial_capital:
            raise ValueError('저장된 최초 원금이 설정과 다릅니다.')
        events = state['events']
        if not isinstance(events, list) or len(events) > MAX_CAPITAL_FLOWS:
            raise ValueError('저장된 입출금 기록이 올바르지 않습니다.')
        revision = state['capital_revision']
        external = state['external_receipts']
        if (type(revision) is not int or revision < 0 or type(external) is not bool
                or revision < len(events) or (not external and revision != len(events))
                or (revision > 0 and not events)):
            raise ValueError('입출금 이력 버전이 올바르지 않습니다.')
        keys = {'event_id', 'amount', 'occurred_at', 'equity_before', 'equity_after',
                'return_index', 'net_contributions', 'capital_revision'}
        if external:
            for name in ('net_contributions', 'reference_equity', 'linked_index', 'deposits', 'withdrawals'):
                setattr(result, name, decimal(state[name], nonnegative=name in {'reference_equity', 'deposits', 'withdrawals'}))
            if (result.linked_index <= 0 or result.net_contributions !=
                    result.initial_capital + result.deposits - result.withdrawals):
                raise ValueError('저장된 원금과 입출금 합계가 일치하지 않습니다.')
            if revision == 0 and (result.reference_equity != result.initial_capital
                    or result.linked_index != ONE or result.deposits or result.withdrawals):
                raise ValueError('입출금 없는 최초 장부의 기준이 올바르지 않습니다.')
        for row in events:
            if not isinstance(row, dict) or set(row) != keys or row['event_id'] in result.events:
                raise ValueError('저장된 입출금 기록이 중복되거나 잘못되었습니다.')
            if external:
                event_id, amount, stamp = _flow_values(row['event_id'], row['amount'], row['occurred_at'])
                receipt = {**row, 'amount': amount, 'occurred_at': stamp}
                for name in ('equity_before', 'equity_after', 'return_index', 'net_contributions'):
                    receipt[name] = decimal(row[name])
                if (type(row['capital_revision']) is not int or not 1 <= row['capital_revision'] <= revision
                        or receipt['equity_before'] < 0 or receipt['equity_after'] < 0
                        or receipt['equity_before'] + amount != receipt['equity_after']
                        or receipt['return_index'] <= 0):
                    raise ValueError('저장된 입출금 확인 기록이 올바르지 않습니다.')
                if result.events:
                    prior = next(reversed(result.events.values()))
                    if stamp < prior['occurred_at'] or row['capital_revision'] != prior['capital_revision'] + 1:
                        raise ValueError('저장된 입출금 확인 기록 순서가 올바르지 않습니다.')
                result.events[event_id] = receipt
            else:
                receipt = result.apply(row['event_id'], row['amount'], row['occurred_at'],
                                       equity=row['equity_before'])
                for name in ('equity_after', 'return_index', 'net_contributions', 'capital_revision'):
                    if decimal(row[name]) != receipt[name]:
                        raise ValueError('저장된 입출금 금액·수익률 대사가 일치하지 않습니다.')
        if external and events:
            last = next(reversed(result.events.values()))
            if (last['capital_revision'] != revision or last['equity_after'] != result.reference_equity
                    or last['return_index'] != result.linked_index
                    or last['net_contributions'] != result.net_contributions):
                raise ValueError('마지막 입출금 기록과 현재 기준이 일치하지 않습니다.')
        result.capital_revision = revision
        result.external_receipts = external
        for name in ('net_contributions', 'reference_equity', 'linked_index', 'deposits', 'withdrawals'):
            if decimal(state[name]) != getattr(result, name):
                raise ValueError('입출금 기록과 원금·수익률 기준이 일치하지 않습니다.')
        result.day_start_index = decimal(state['day_start_index'])
        result.day_start_contributions = decimal(state['day_start_contributions'])
        return result


def capital_summary_from_state(state):
    """계좌 스냅샷을 읽으며 입출금 기록이 없는 이전 형식만 호환 처리한다."""
    if not isinstance(state, dict):
        raise ValueError('계좌 스냅샷이 필요합니다.')
    if ((state.get('version') == 3 or state.get('capital_revision', 0) != 0)
            and not isinstance(state.get('capital'), dict)):
        raise ValueError('입출금 장부가 누락되었습니다.')
    initial = state.get('settings', {}).get('initial_cash', state.get('initial_capital'))
    ledger = CapitalLedger.from_state(state.get('capital'), initial_capital=initial,
                                      day_start_equity=state['day_start_equity'])
    if ('capital_revision' in state and (type(state['capital_revision']) is not int
            or state['capital_revision'] != ledger.capital_revision)):
        raise ValueError('계좌와 입출금 장부의 변경 순번이 다릅니다.')
    return ledger.summary(state['equity'], state['day_start_equity'])
