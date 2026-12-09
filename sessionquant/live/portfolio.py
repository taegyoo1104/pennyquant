"""전략 장부와 실제 소수점 주문을 연결한다. 호가로 체결을 만들지 않는다."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256

from ..collectors.common import CapabilityUnavailable, DataQualityError
from ..portfolio.broker import OPEN_STATUSES, PaperBroker
from ..portfolio.models import (
    CENT, ZERO, FractionalFill, FractionalPosition, PortfolioSettings, aware, decimal, serialize,
)
from .broker import FractionalRequest, MINIMUM_BUY_AMOUNT, TERMINAL
from .order_errors import sanitize_rejection_details


CONTROL = 'live_portfolio_v1'
STATUS = {'SUBMITTING': 'submitted', 'PENDING': 'accepted', 'PARTIAL_FILLED': 'partial',
          'PENDING_CANCEL': 'cancel_pending', 'FILLED': 'filled', 'CANCELED': 'cancelled',
          'REJECTED': 'rejected', 'UNKNOWN': 'unknown'}


def broker_id(client_id):
    """전략 ID를 증권사의 36자 제한 안에서 안정적으로 대응시킨다."""
    return 'sql_' + sha256(client_id.encode()).hexdigest()[:32]


class _StateCodec(PaperBroker):
    """공통 데이터 모델 복원만 재사용하며 모의 체결 형식 검사는 분리한다."""
    def reconcile(self):
        return {'ok': True}


class LivePortfolioBroker(PaperBroker):
    """동기 전략 인터페이스. 네트워크 주문은 LiveOrderWorker만 수행한다."""
    mode = 'live'
    execution_mode = 'live'
    environment = 'LIVE_LOCAL'

    def __init__(self, settings: PortfolioSettings, repository, account_seq, *, clock=None):
        if type(account_seq) is not int or account_seq < 1:
            raise ValueError('실계좌 순번이 필요합니다.')
        super().__init__(settings)
        self.repo, self.account_seq = repository, account_seq
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.ready = False
        self.armed = False
        self.failed = False
        self.account_cash = ZERO
        self.cancel_requests = set()
        self.lots = {}
        self.lot_sales = {}
        self.quotes = {}
        self.blockers = []
        self.wake_event = asyncio.Event()
        self._saved_rows = {}
        self._saved_positions = None
        self._saved_state = None
        stored = self.repo.get_control(CONTROL)
        if stored is not None:
            self._restore(stored)
            self._restore_clock()

    def _restore_clock(self):
        status = self.repo.get_control('live_execution_status')
        if status is None:
            return
        if not isinstance(status, dict):
            raise ValueError('실거래 장부의 마지막 확인 시각을 복구할 수 없습니다.')
        # 이전 버전은 전체 장부에만 시각을 보관했다. 준비·활성화 상태는 복구하지 않는다.
        if 'last_event_at' not in status:
            return
        if (status.get('execution_mode') != 'live' or type(status.get('account_seq')) is not int
                or status['account_seq'] != self.account_seq):
            raise ValueError('실거래 확인 시각의 실행 모드 또는 계좌가 다릅니다.')
        if status['last_event_at'] is not None:
            stamp = aware(status['last_event_at'])
            self.last_event_at = max(stamp, self.last_event_at or stamp)

    def _restore(self, state):
        self._saved_rows = {}
        self._saved_positions = None
        self._saved_state = None
        if state.get('mode') != 'live' or state.get('account_seq') != self.account_seq:
            raise ValueError('실거래 장부의 실행 모드 또는 계좌가 다릅니다.')
        codec = deepcopy(state)
        codec['mode'] = 'paper'
        expected = serialize(self.settings)
        permitted = {'commission_rate', 'commission_free_notional'}
        if {k: v for k, v in codec['settings'].items() if k not in permitted} != {
                k: v for k, v in expected.items() if k not in permitted}:
            raise ValueError('실거래 위험·예산 설정이 저장된 장부와 다릅니다.')
        # 계좌에서 확인한 현재 수수료는 재조회할 수 있지만 위험 한도는 바꾸지 않는다.
        codec['settings'] = expected
        recovered = _StateCodec.from_state(codec, self.settings)
        for name in ('cash', 'day_start_equity', 'capital', 'realized_pnl', 'session_date', 'halted',
                     'orders', 'positions', 'fills', 'exit_intents', 'alerts',
                     'quote_watermarks', 'quote_sequences', 'last_event_at'):
            setattr(self, name, getattr(recovered, name))
        if self.capital.capital_revision:
            # 현재 기준과 마지막 영수증을 작은 고유 ID 조회로 대사한다.
            # 입출금 이력이 빠진 불완전 백업을 조용히 복구하지 않는다.
            last = next(reversed(self.capital.events.values()))
            receipt = self.repo.get_record('capital_flows', last['event_id'])
            if (not isinstance(receipt, dict) or receipt.get('account_seq') != self.account_seq
                    or receipt.get('mode') != 'live'
                    or any(receipt.get(key) != value for key, value in serialize(last).items())):
                raise ValueError('마지막 자금 변경 원장과 전략 장부가 일치하지 않습니다.')
        self.cancel_requests = set(state.get('cancel_requests', []))
        self.lots = {cid: {key: decimal(value, nonnegative=True) for key, value in row.items()}
                     for cid, row in state.get('lots', {}).items()}
        self.lot_sales = {cid: {fid: {key: decimal(value, nonnegative=True) for key, value in row.items()}
                               for fid, row in sales.items()}
                          for cid, sales in state.get('lot_sales', {}).items()}
        if not self.reconcile()['ok']:
            raise ValueError('저장된 실거래 장부의 수량·체결 형식이 잘못되었습니다.')

    @classmethod
    def from_state(cls, state, settings=None, repository=None, account_seq=None, *, clock=None):
        if repository is None or account_seq is None:
            raise ValueError('실거래 복원에는 저장소와 확인한 계좌가 필요합니다.')
        if state.get('mode') != 'live' or state.get('account_seq') != account_seq:
            raise ValueError('모의 장부를 실거래 장부로 복원할 수 없습니다.')
        result = cls(settings or PortfolioSettings(**state['settings']), repository, account_seq, clock=clock)
        # 체결 작업이 엔진 스냅샷보다 먼저 끝날 수 있으므로 별도 영속 장부가 우선이다.
        if repository.get_control(CONTROL) is None:
            result._restore(state)
            result._restore_clock()
        return result

    def to_state(self):
        return {**super().to_state(), 'mode': 'live', 'account_seq': self.account_seq,
                'cancel_requests': sorted(self.cancel_requests), 'lots': serialize(self.lots),
                'lot_sales': serialize(self.lot_sales)}

    def get_available_cash(self):
        # 증권사의 매수 가능 금액에는 미체결 예약이 이미 반영될 수 있다.
        return max(ZERO, min(self.cash - self.reserved_cash, self.account_cash))

    @property
    def allocation_limit(self):
        # 최초 설정은 이력·신원 검증용으로 유지한다. 명시적 자금 변경 뒤에만
        # 현재 전략 자산을 사용하며 계좌의 미배정 현금을 자동으로 사용하지 않는다.
        return max(ZERO, self.equity if self.capital.capital_revision else self.settings.initial_cash)

    def apply_capital_flow(self, event_id, amount, occurred_at, *, capital_change_verified=False):
        from ..capital_controls import TABLE
        if (capital_change_verified is not True or self.failed
                or not getattr(self.repo, '_in_transaction', False)):
            raise ValueError('확인된 자금 변경 요청을 엔진 트랜잭션에서 처리해야 합니다.')
        previous = self.repo.get_record(TABLE, event_id)
        if previous is not None:
            if (previous.get('account_seq') != self.account_seq
                    or decimal(previous['amount']) != decimal(amount)
                    or aware(previous['occurred_at']) != aware(occurred_at)):
                raise ValueError('기록된 자금 변경의 계좌·금액·시각이 다릅니다.')
            return previous
        try:
            receipt = super().apply_capital_flow(event_id, amount, occurred_at, history_verified=True)
            self.capital.prune_receipts(keep=1)
            self.repo.record(TABLE, {**serialize(receipt), 'id': event_id,
                'timestamp': aware(occurred_at).isoformat(), 'account_seq': self.account_seq,
                'mode': 'live', 'kind': 'strategy_capital_flow'})
            self._save()
            return receipt
        except BaseException:
            # 내부 상태와 커밋 결과가 달라질 수 있으므로 자동 재시도하지 않는다.
            self.failed, self.ready, self.armed = True, False, False
            raise

    def _save(self):
        if self.failed:
            raise RuntimeError('실거래 저장 실패 후에는 재시작과 계좌 대사가 필요합니다.')
        try:
            state = self.to_state()
            # 빈 엔진 tick도 시각을 전진시킨다. 같은 트랜잭션의 작은 상태 행에
            # 복구용 시각을 보관하여 주문·체결 전체를 다시 쓰지 않는다.
            durable_state = {key: value for key, value in state.items() if key != 'last_event_at'}
            positions = serialize(self.positions)
            changed = {}
            for order in self.orders.values():
                row = {**serialize(order), **serialize(order.intent),
                       'execution_mode': 'live', 'broker_client_id': broker_id(order.client_id),
                       'broker_rejection': sanitize_rejection_details(order._order_audit().get('broker_rejection'))}
                if self._saved_rows.get(('orders', order.client_id)) != row:
                    changed[('orders', order.client_id)] = row
            for fill in self.fills:
                row = serialize(fill)
                order = self.orders[fill.client_id]
                audit = order._order_audit()
                # API는 주문 누적 수수료만 제공한다. 체결별 비용으로 오인해 합산하지 않는다.
                row.update(fees_final=audit.get('fees_final') is True,
                    commission=serialize(order.fee_breakdown.get('commission')),
                    tax=serialize(order.fee_breakdown.get('tax')),
                    fee_components_scope='broker_order_cumulative',
                    broker_order_id=audit.get('broker_order_id'))
                if self._saved_rows.get(('executions', fill.id)) != row:
                    changed[('executions', fill.id)] = row
            with self.repo.transaction():
                if self._saved_state != durable_state:
                    self.repo.set_control(CONTROL, state)
                self.repo.set_control('live_execution_status', {
                    'ready': self.ready, 'account_seq': self.account_seq, 'blockers': self.blockers,
                    'checked_at': self.clock().isoformat(), 'execution_mode': 'live',
                    'last_event_at': state['last_event_at']})
                for (kind, _), row in changed.items():
                    self.repo.record(kind, row)
                if self._saved_positions != positions:
                    self.repo.replace_positions(self.positions)
            self._saved_state, self._saved_positions = durable_state, positions
            self._saved_rows.update(changed)
        except BaseException:
            self.failed = True
            self.ready = False
            self.armed = False
            raise

    def _transition(self, order, status, now, *, force=False, event=None):
        changed = order.status != status
        order.status = status
        if changed or force:
            order.lifecycle.append({'status': status, 'event': event or status,
                'observed_at': aware(now).isoformat(), 'source': 'live_order_ledger',
                'fill_model_version': 'toss_actual_v1'})

    def submit_order(self, intent, now=None):
        if self.failed:
            raise RuntimeError('실거래 장부 저장 실패로 주문을 차단했습니다.')
        if intent.client_id in self.orders:
            if serialize(self.orders[intent.client_id].intent) != serialize(intent):
                raise ValueError('같은 주문 ID의 의도가 다릅니다.')
            return self.orders[intent.client_id]
        order = super().submit_order(intent, now)
        order.fill_model_version = 'toss_actual_v1'
        order.assumed_latency = None
        order.accepted_at = None
        reason = None
        if not self.armed or (intent.side == 'buy' and not self.ready):
            reason = 'live_account_not_ready'
        elif order.status != 'rejected' and intent.side == 'buy':
            # 설정의 최소 금액이나 모의 체결 방식과 무관하게 실계좌 전송 조건을 적용한다.
            if intent.amount < MINIMUM_BUY_AMOUNT:
                reason = 'below_minimum_order'
            elif intent.amount != intent.amount.quantize(CENT):
                reason = 'amount_step_unsupported'
        if reason:
            order.rejection_reason = reason
            order.unfilled_reason = reason
            self._transition(order, 'rejected', aware(now or intent.created_at))
        elif order.status != 'rejected':
            order.unfilled_reason = 'awaiting_broker_submission'
        self._save()
        if order.status == 'submitted':
            self.wake_event.set()
        return order

    def _submit_with_quote(self, intent, quote, now, **kwargs):
        if quote.symbol != intent.symbol:
            raise ValueError('주문과 호가 종목이 다릅니다.')
        self.quotes[quote.symbol] = quote
        return self.submit_order(intent, now)

    def process_quote(self, quote, now=None, **kwargs):
        stamp = aware(now or self.clock())
        self.last_event_at = max(stamp, self.last_event_at or stamp)
        self.quotes[quote.symbol] = quote
        if self.quote_is_fresh(quote, stamp) and quote.symbol in self.positions:
            self.positions[quote.symbol].mark_price = decimal(quote.bid, positive=True)
        self.check_daily_loss(stamp)
        return []

    def cancel_order(self, client_id, now=None, *, reason='cancelled'):
        order = self.orders.get(client_id)
        if order is None or order.status not in OPEN_STATUSES:
            return order
        if client_id in self.cancel_requests:
            return order
        stamp = aware(now or self.clock())
        self.cancel_requests.add(client_id)
        order.cancel_requested_at = order.cancel_requested_at or stamp
        order.cancel_reason = reason
        order.unfilled_reason = 'awaiting_broker_cancel_confirmation'
        # 전송 중일 수 있으므로 로컬에서 취소 완료나 예약 해제를 하지 않는다.
        if order.status != 'unknown':
            self._transition(order, 'cancel_pending', stamp)
        self._save()
        self.wake_event.set()
        return order

    def expire_orders(self, now):
        stamp = aware(now)
        self.last_event_at = max(stamp, self.last_event_at or stamp)
        for order in list(self.get_open_orders()):
            if (order.status not in {'unknown', 'cancel_pending'}
                    and (stamp - (order.submitted_at or order.intent.created_at)).total_seconds()
                    >= self.settings.order_ttl_seconds):
                self.cancel_order(order.client_id, stamp, reason='order_timeout')

    def reconcile(self):
        issues = []
        if self.cash < 0:
            issues.append('negative_strategy_cash')
        if len({fill.id for fill in self.fills}) != len(self.fills):
            issues.append('duplicate_fill_id')
        if any(fill.execution_mode != 'live' or fill.fill_model_version != 'toss_actual_v1' for fill in self.fills):
            issues.append('non_broker_fill')
        for order in self.orders.values():
            if (order.fill_model_version != 'toss_actual_v1'
                    or order.status not in OPEN_STATUSES | {'filled', 'rejected', 'cancelled'}
                    or min(order.filled_qty, order.filled_notional, order.fee) < 0
                    or (order.intent.qty is not None and order.filled_qty > order.intent.qty)
                    or (order.intent.amount is not None and order.filled_notional > order.intent.amount)):
                issues.append('invalid_order_totals')
        for symbol, position in self.positions.items():
            if position.qty <= 0 or position.avg_price <= 0 or position.entry_fee < 0:
                issues.append('invalid_position')
            if sum((order.remaining_qty for order in self.get_open_orders(symbol)
                    if order.intent.side == 'sell'), ZERO) > position.qty:
                issues.append('oversold_reservation')
        return {'ok': not issues, 'mode': 'live', 'issues': issues,
                'account': serialize(self.get_account())}

    def apply_confirmed(self, adapter, now):
        """이미 조회한 증권사 누적 체결의 증가분만 반영한다. 네트워크 호출은 없다."""
        previous = self.to_state()
        try:
            self._apply_confirmed(adapter, now)
        except BaseException:
            # _save()는 아래 바깥 트랜잭션에 참여하므로 실제 COMMIT은 반환 후
            # 실패할 수 있다. 결과가 불명확한 장부를 같은 작업에서 다시 쓰지 않는다.
            self.failed = True
            self.armed = False
            self.ready = False
            self._restore(previous)
            raise

    def _apply_confirmed(self, adapter, now):
        with self.repo.transaction():
            for cid, order in self.orders.items():
                item = adapter.orders.get(broker_id(cid))
                if item is None:
                    continue
                qty = decimal(item.get('filled_quantity', '0'), nonnegative=True)
                amount = decimal(item.get('filled_amount', '0'), nonnegative=True)
                dq, da = qty - order.filled_qty, amount - order.filled_notional
                if dq < 0 or da < 0 or (dq == 0 and da != 0):
                    raise DataQualityError('실제 누적 체결이 이전 장부보다 줄었습니다.')
                if dq:
                    self._book_quantity(order, dq, da, aware(item['filled_at']))
                fee_known = item.get('commission') is not None and item.get('tax') is not None
                total_fee = (decimal(item['commission'], nonnegative=True) + decimal(item['tax'], nonnegative=True)
                             if fee_known else order.fee)
                # 새 수량은 기존 매도분의 비용 배분을 바꿀 수 있지만, 수량·비용이
                # 그대로인 과거 주문은 전체 체결 이력을 다시 순회할 필요가 없다.
                if dq or total_fee != order.fee:
                    self._book_fee(order, total_fee - order.fee)
                order.fee = total_fee
                order.fee_breakdown = {'commission': item.get('commission'), 'tax': item.get('tax')}
                order._order_audit(create=True)['fees_final'] = fee_known
                rejection = sanitize_rejection_details(item.get('rejection'))
                if item['status'] == 'REJECTED' and rejection is not None:
                    # 기존 상태 복원 형식은 유지하고 수명주기 주석에 제한된 진단만 추가한다.
                    order._order_audit(create=True)['broker_rejection'] = rejection
                order.filled_qty, order.filled_notional = qty, amount
                if item.get('order_id'):
                    order.accepted_at = order.accepted_at or aware(now)
                    order._order_audit(create=True)['broker_order_id'] = item['order_id']
                self._transition(order, STATUS[item['status']], now)
                order.unfilled_reason = '' if order.status == 'filled' else 'broker_' + item['status'].lower()
                if item['status'] in TERMINAL:
                    self.cancel_requests.discard(cid)
                    if item['status'] == 'CANCELED':
                        order.cancel_effective_at = order.cancel_effective_at or aware(now)
            self._save()

    def _book_quantity(self, order, qty, amount, timestamp):
        if qty <= 0 or amount <= 0:
            raise DataQualityError('증권사 체결 수량·금액이 양수가 아닙니다.')
        intent = order.intent
        pnl = ZERO
        position = self.positions.get(intent.symbol)
        if intent.side == 'buy':
            self.cash -= amount
            lot = self.lots.setdefault(order.client_id, {'total': ZERO, 'remaining': ZERO, 'fee': ZERO})
            lot['total'] += qty
            lot['remaining'] += qty
            if position is None:
                position = FractionalPosition(intent.symbol, qty, amount / qty, ZERO,
                    intent.stop_price, timestamp, strategy=intent.strategy,
                    initial_amount=amount, mark_price=amount / qty)
                self.positions[intent.symbol] = position
            else:
                position.avg_price = (position.qty * position.avg_price + amount) / (position.qty + qty)
                position.qty += qty
                position.stop_price = max(position.stop_price, intent.stop_price)
                if intent.is_add:
                    position.add_amount += amount
                    position.adds = max(position.adds, 1)
                else:
                    position.initial_amount += amount
        else:
            if position is None or qty > position.qty:
                raise DataQualityError('실제 매도 체결이 전략 보유 수량을 초과했습니다.')
            ratio = qty / position.qty
            entry_fee = position.entry_fee * ratio
            pnl = amount - qty * position.avg_price - entry_fee
            self.cash += amount
            self.realized_pnl += pnl
            sell_fill_id = 'live:' + broker_id(order.client_id) + ':' + str((order.filled_qty + qty).normalize())
            for cid, lot in self.lots.items():
                if self.orders[cid].intent.symbol == intent.symbol and lot['remaining'] > 0:
                    sale = self.lot_sales.setdefault(cid, {}).setdefault(sell_fill_id, {'qty': ZERO, 'fee': ZERO})
                    sale['qty'] += lot['remaining'] * ratio
                    sale['fee'] += lot.get('fee', ZERO) * ratio
                    lot['fee'] = lot.get('fee', ZERO) * (1 - ratio)
                    lot['remaining'] *= 1 - ratio
            position.entry_fee -= entry_fee
            position.qty -= qty
            if position.qty == 0:
                del self.positions[intent.symbol]
                self.exit_intents.pop(intent.symbol, None)
        cumulative = order.filled_qty + qty
        fill = FractionalFill('live:' + broker_id(order.client_id) + ':' + str(cumulative.normalize()),
            order.client_id, intent.symbol, intent.side, qty, amount / qty, ZERO, timestamp, pnl,
            'toss_actual_v1', expected_price=order.expected_price, execution_mode='live', reason=intent.reason)
        self.fills.append(fill)

    def _book_fee(self, order, delta):
        self.cash -= delta
        if order.intent.side == 'buy':
            lot = self.lots.get(order.client_id)
            if lot and lot['total']:
                total_fee = order.fee + delta
                remaining = total_fee * lot['remaining'] / lot['total']
                position = self.positions.get(order.intent.symbol)
                if position is not None:
                    position.entry_fee += remaining - lot.get('fee', ZERO)
                lot['fee'] = remaining
                for fid, sale in self.lot_sales.get(order.client_id, {}).items():
                    target = total_fee * sale['qty'] / lot['total']
                    difference = target - sale['fee']
                    sale['fee'] = target
                    self.realized_pnl -= difference
                    for i, fill in enumerate(self.fills):
                        if fill.id == fid:
                            self.fills[i] = replace(fill, realized_pnl=fill.realized_pnl - difference)
                            break
        else:
            self.realized_pnl -= delta
        indices = [i for i, fill in enumerate(self.fills) if fill.client_id == order.client_id]
        if indices and delta:
            i = indices[-1]
            self.fills[i] = replace(self.fills[i], fee=self.fills[i].fee + delta,
                realized_pnl=self.fills[i].realized_pnl - (delta if order.intent.side == 'sell' else ZERO))


class LiveOrderWorker:
    """같은 이벤트 루프에서 분봉 수집과 별도로 주문 접수·체결·취소를 확인한다."""
    def __init__(self, portfolio, broker, *, eligibility_verifier=None, submission_guard=None,
                 persist_callback=None, before_poll=None, after_reconcile=None,
                 close_callback=None, poll_seconds=2, clock=None):
        if not broker.multi_strategy or broker.market.account_seq != portfolio.account_seq:
            raise ValueError('동일 계좌의 전략 전용 실주문 어댑터가 필요합니다.')
        if not 1 <= poll_seconds <= 60:
            raise ValueError('실제 주문 조회 주기는 1~60초여야 합니다.')
        self.portfolio, self.broker = portfolio, broker
        self.eligibility_verifier = eligibility_verifier or (lambda symbol, now: False)
        self.submission_guard = submission_guard
        self.persist_callback = persist_callback
        self.before_poll = before_poll
        self.after_reconcile = after_reconcile
        self.close_callback = close_callback
        self.poll_seconds = poll_seconds
        self.clock = clock or portfolio.clock
        self.lock = asyncio.Lock()

    def _guard(self, order):
        p, now = self.portfolio, aware(self.clock())
        if p.failed or not self.broker.armed or order.client_id in p.cancel_requests:
            raise CapabilityUnavailable('실주문 비활성화 또는 취소 요청 상태입니다.')
        if (now - (order.submitted_at or order.intent.created_at)).total_seconds() >= p.settings.order_ttl_seconds:
            raise CapabilityUnavailable('대기 주문의 전송 유효 시간이 지났습니다.')
        if order.intent.side == 'buy':
            from .cd_gate import maintenance_blocked, MAINTENANCE_MESSAGE
            if maintenance_blocked():
                raise CapabilityUnavailable(MAINTENANCE_MESSAGE)
            # 확정된 실계좌 수량 매도는 호가 수집 장애 때문에 막지 않는다.
            # 매도 가능 수량·계좌·접수 시각은 실제 주문 어댑터가 다시 확인한다.
            if not p.quote_is_fresh(p.quotes.get(order.intent.symbol), now):
                raise CapabilityUnavailable('전송 직전의 최신 호가를 확인하지 못했습니다.')
            control = p.repo.get_control('trade_control_state') or {}
            if (not p.ready or p.halted or control.get('running') is not True or control.get('draining')
                    or control.get('mode') != 'live' or control.get('account_seq') != p.account_seq
                    or control.get('armed') is not True):
                raise CapabilityUnavailable('계좌·매매 시작 상태가 신규 매수를 허용하지 않습니다.')
            self.broker.verify_eligibility(order.intent.symbol, now)
            if not self.eligibility_verifier(order.intent.symbol, now):
                raise CapabilityUnavailable('실계좌 소수점 거래 자격을 확인하지 못했습니다.')
            if order.remaining_amount + p.settings.fees('buy', order.intent.amount) > self.broker.cash:
                raise CapabilityUnavailable('실계좌의 매수 가능 금액이 부족합니다.')
        if self.submission_guard is not None:
            self.submission_guard(order.intent, now)

    async def poll_once(self):
        async with self.lock:
            p, b = self.portfolio, self.broker
            if p.failed or b.failed:
                p.ready = False
                raise RuntimeError('실거래 저장 실패로 주문 작업을 중단했습니다.')
            try:
                if self.before_poll is not None:
                    await self.before_poll(aware(self.clock()))
                reconciled = await b.reconcile()
                now = aware(self.clock())
                p.apply_confirmed(b, now)
                p.account_cash = b.cash
                p.armed = b.armed
                p.blockers = list(b.state['halt_reasons'])
                p.blockers.extend(b.entry_blockers)
                if b.state.get('baseline'):
                    p.blockers.append('existing_account_holdings')
                if b.owned_quantities() != {s: pos.qty for s, pos in p.positions.items()}:
                    p.blockers.append('strategy_holdings_mismatch')
                if set(b.orders) - {broker_id(cid) for cid in p.orders}:
                    p.blockers.append('unknown_strategy_order')
                if any(decimal(i.get('filled_quantity', '0')) > 0 and
                       (i.get('commission') is None or i.get('tax') is None) for i in b.orders.values()):
                    p.blockers.append('actual_fees_pending')
                p.blockers.extend(p.reconcile()['issues'])
                p.ready = reconciled and not p.blockers
                p.check_daily_loss(now)
                p._save()
                if self.after_reconcile is not None:
                    self.after_reconcile(now)
                if self.persist_callback is not None:
                    self.persist_callback(now)
                if not reconciled or not b.armed:
                    return False
                if set(p.blockers) - {'actual_fees_pending', 'negative_strategy_cash',
                                      'external_conditional_order', 'conditional_orders_unverified'}:
                    return False
                for cid in sorted(p.cancel_requests):
                    order = p.orders[cid]
                    bid = broker_id(cid)
                    if bid not in b.orders:
                        p._transition(order, 'cancelled', now, event='cancelled_before_send')
                        order.cancel_effective_at = now
                        p.cancel_requests.discard(cid)
                        p._save()
                    elif b.orders[bid]['status'] not in TERMINAL and not b.orders[bid].get('cancel_requested'):
                        await b.cancel_order(bid)
                        p.apply_confirmed(b, aware(self.clock()))
                        return True
                for order in p.get_open_orders():
                    bid = broker_id(order.client_id)
                    if bid in b.orders or order.status != 'submitted':
                        continue
                    if order.intent.side == 'sell' and any(o.intent.symbol == order.intent.symbol
                            and o.intent.side == 'buy' for o in p.get_open_orders()):
                        continue
                    try:
                        self._guard(order)
                    except CapabilityUnavailable:
                        continue
                    request = FractionalRequest(bid, order.intent.symbol, order.intent.side.upper(),
                        amount=order.intent.amount if order.intent.side == 'buy' else None,
                        quantity=order.intent.qty if order.intent.side == 'sell' else None)
                    await b.submit_order(request, buy_cap=p.allocation_limit,
                        eligibility_verified=order.intent.side != 'buy' or self.eligibility_verifier(order.intent.symbol, now),
                        before_submit=lambda: self._guard(order))
                    p.apply_confirmed(b, aware(self.clock()))
                    return True
                return p.ready
            except asyncio.CancelledError:
                p.ready = False
                raise
            except Exception as exc:
                p.ready = False
                p.blockers = ['order_worker_error:' + type(exc).__name__]
                if not p.failed:
                    # 전송 결과가 불명확해도 예약을 유지하고 같은 주문을 다시 보내지 않는다.
                    p.apply_confirmed(b, aware(self.clock()))
                    p._save()
                raise

    async def aclose(self):
        try:
            if self.close_callback is not None:
                await self.close_callback()
        finally:
            await self.broker.close_entry_checks()

    async def run(self, stop_event):
        try:
            await self._run(stop_event)
        finally:
            await self.aclose()

    async def _run(self, stop_event):
        while not stop_event.is_set():
            self.portfolio.wake_event.clear()
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                if self.portfolio.failed or self.broker.failed:
                    raise
            waits = [asyncio.create_task(stop_event.wait()),
                     asyncio.create_task(self.portfolio.wake_event.wait())]
            try:
                await asyncio.wait(waits, timeout=self.poll_seconds, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in waits:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

    async def shutdown_buys(self, timeout_seconds=10):
        """종료 시 신규 주문 없이 매수 취소만 확인한다. 미확인 잔량은 보존한다."""
        if not 0 < timeout_seconds <= 60:
            raise ValueError('종료 확인 시간은 0초 초과 60초 이하여야 합니다.')
        p, b = self.portfolio, self.broker
        p.ready = False
        p.armed = False

        async def cancel_and_confirm():
            async with self.lock:
                if p.failed or b.failed:
                    return False
                reconciled = await b.reconcile()
                p.apply_confirmed(b, aware(self.clock()))
                for order in list(p.get_open_orders()):
                    if order.intent.side != 'buy':
                        continue
                    p.cancel_order(order.client_id, self.clock(), reason='runtime_shutdown')
                    bid = broker_id(order.client_id)
                    if bid not in b.orders:
                        p._transition(order, 'cancelled', self.clock(), event='cancelled_before_send')
                        order.cancel_effective_at = aware(self.clock())
                        p.cancel_requests.discard(order.client_id)
                        p._save()
                    elif reconciled and b.armed and not b.orders[bid].get('cancel_requested'):
                        await b.cancel_order(bid)
                        # 실제 취소 뒤에는 다음 쓰기 전에 계좌를 다시 확인한다.
                        reconciled = await b.reconcile()
                        p.apply_confirmed(b, aware(self.clock()))
                while reconciled and any(o.intent.side == 'buy' for o in p.get_open_orders()):
                    await asyncio.sleep(0.25)
                    reconciled = await b.reconcile()
                    p.apply_confirmed(b, aware(self.clock()))
                p.blockers = list(b.state['halt_reasons'])
                p._save()
                return reconciled and not p.positions and not p.get_open_orders()

        try:
            return await asyncio.wait_for(cancel_and_confirm(), timeout=timeout_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            p.blockers = ['shutdown_confirmation_timeout' if isinstance(exc, asyncio.TimeoutError)
                          else 'shutdown_confirmation_failed:' + type(exc).__name__]
            if not p.failed:
                try:
                    p.apply_confirmed(b, aware(self.clock()))
                    p._save()
                except Exception:
                    p.failed = True
            return False
        finally:
            p.ready = False
            p.armed = False
            b.armed = False
            await self.aclose()
