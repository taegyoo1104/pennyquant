"""조회한 입출금을 최신 계좌 대사와 맞춘 뒤 전략 배정금에 한 번 반영한다."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

from ..models import utc
from ..portfolio.models import decimal
from ..trading_controls import KEY, command_is_pending
from .capital_sync_state import plan, scan_window
from .capital_transactions import fetch_cash_snapshot
from .cd_gate import maintenance_blocked

STATE = 'live_capital_sync_v1'
CASH = 'live_capital_sync_cash_v1'
STATUS = 'live_capital_sync_status'


class CapitalSyncGate:
    """HTTP는 별도 작업으로 처리하고 대사 이후 DB 트랜잭션에는 넣지 않는다."""

    def __init__(self, engine, market):
        self.engine, self.market, self.repo = engine, market, engine.repo
        self.task = self.attempted_at = self.checked_at = self.snapshot = None
        self.status = 'BASELINING'
        self.reason = 'FIRST_SCAN_REQUIRED'
        self.last_applied_at = self.last_applied_amount = None
        self._capital_mutating = False
        with self.repo.transaction():
            def initialize(control):
                previous = self.repo.get_control(STATUS)
                if isinstance(previous, dict):
                    self.last_applied_at = previous.get('last_applied_at')
                    self.last_applied_amount = previous.get('last_applied_amount')
                self._publish('BASELINING', 'FIRST_SCAN_REQUIRED', utc(engine.broker.clock()))
                return control
            self.repo.update_control(KEY, initialize, {})

    def permits(self, now):
        return (self.status in {'CURRENT', 'APPLIED'} and self.checked_at is not None
                and timedelta(0) <= utc(now) - self.checked_at < timedelta(seconds=180))

    def _publish(self, status, reason, now, *, flows=(), baseline_at=None):
        self.status, self.reason = status, reason
        row = {'enabled': True, 'status': status, 'reason': reason,
               'checked_at': utc(now).isoformat(), 'pending_count': len(flows),
               'pending_amount': str(sum((flow.amount for flow in flows), Decimal(0)))}
        if baseline_at:
            row['baseline_at'] = baseline_at
        if self.last_applied_at:
            row.update(last_applied_at=self.last_applied_at, last_applied_amount=self.last_applied_amount)
        if self.repo.get_control(STATUS) != row:
            self.repo.set_control(STATUS, row)

    async def poll(self, now):
        """조회가 느려도 이미 접수된 주문의 체결·매도 확인을 기다리게 하지 않는다."""
        now = utc(now)
        if self.task is not None and self.task.done():
            task, self.task = self.task, None
            self.snapshot = task.result()
        if self.task is None and (self.attempted_at is None
                or now - self.attempted_at >= timedelta(seconds=60)):
            self.attempted_at = now
            state = self.repo.get_control(STATE)
            window = scan_window(state, now)
            self.task = asyncio.create_task(self._fetch(state, window))
            await asyncio.sleep(0)
            if self.task.done():
                task, self.task = self.task, None
                self.snapshot = task.result()

    async def _fetch(self, state, window):
        if window.status != 'READY':
            return (state, window, (), utc(self.engine.broker.clock()), 'REVIEW', window.reason)
        try:
            rows = await fetch_cash_snapshot(self.market, window.from_date, window.to_date)
        except Exception:
            # 원문 HTTP 응답·계좌번호는 상태 기록이나 공개 화면에 넣지 않는다.
            return (state, window, (), utc(self.engine.broker.clock()), 'UNAVAILABLE', 'TRANSACTIONS_UNAVAILABLE')
        return (state, window, rows, utc(self.engine.broker.clock()), None, None)

    def after_reconcile(self, now):
        """before_poll에서 회수한 조회 결과만 방금 끝난 계좌 대사와 함께 사용한다."""
        now = utc(now)
        if self.snapshot is None:
            return
        changed_capital = False
        self._capital_mutating = False
        try:
            with self.repo.transaction():
                def locked(control):
                    nonlocal changed_capital
                    changed_capital = self._apply_locked(control, now)
                    return control
                self.repo.update_control(KEY, locked, {})
        except BaseException:
            self.checked_at = self.snapshot = self.attempted_at = None
            self.status, self.reason = 'UNAVAILABLE', 'DATABASE_UNAVAILABLE'
            if self._capital_mutating:
                # 원금 변경 뒤 커밋이 불명확하면 메모리 장부를 다시 저장하지 않는다.
                self.engine.failed = True
                self.engine.broker.failed = True
                self.engine.broker.ready = self.engine.broker.armed = False
            # 원금을 건드리기 전 조회 장애는 기존 작업의 재시도로 복구한다.
            raise
        if changed_capital:
            self.engine.broker.wake_event.set()

    def _apply_locked(self, control, now):
        p = self.engine.broker
        previous, window, rows, observed, error_status, error_reason = self.snapshot
        state = self.repo.get_control(STATE)
        if state != previous:
            self.snapshot = None
            self.attempted_at = None
            self._publish('REVIEW', 'CHECKPOINT_CHANGED', now)
            return False
        if error_status:
            self._publish(error_status, error_reason, observed)
            self.snapshot = None
            return False
        expected_window = scan_window(state, now)
        if expected_window != window or not timedelta(0) <= now-observed < timedelta(seconds=180):
            self.snapshot = None
            self.attempted_at = None
            self._publish('WAITING_ACCOUNT', 'SNAPSHOT_REFRESH_REQUIRED', now)
            return False
        proposal = plan(state, rows, account_seq=p.account_seq, now=now,
                        capital_revision=p.capital.capital_revision)
        if proposal.status == 'REVIEW':
            self._publish('REVIEW', proposal.reason, observed)
            self.snapshot = None
            return False
        stamp = (proposal.state or {}).get('baseline_at')
        flows = proposal.flows
        def waiting(reason):
            self._publish('PENDING' if flows else 'WAITING_ACCOUNT', reason,
                          observed, flows=flows, baseline_at=stamp)
            return False
        if (maintenance_blocked() or p.failed or self.engine.failed or not p.ready or not p.armed
                or type(self.market.account_seq) is not int or self.market.account_seq != p.account_seq
                or control.get('mode') != 'live' or control.get('account_seq') != p.account_seq
                or control.get('run_id') != (self.engine.control_state or {}).get('run_id')
                or control.get('armed') is not True):
            return waiting('ACCOUNT_NOT_READY')
        if control.get('pending_manual_sells') or any(command_is_pending(row, now)
                for row in self.repo.pending_dashboard_commands(now)):
            return waiting('COMMAND_PENDING')
        adapter = self.repo.get_control('live_adapter_status') or {}
        try:
            age = now - utc(adapter.get('observed_at'))
            actual_cash = decimal(adapter['cash_buying_power'], nonnegative=True)
            fresh = (adapter.get('mode') == 'live' and adapter.get('reconciled') is True
                     and timedelta(0) <= age <= timedelta(seconds=30)
                     and adapter.get('halt_reasons') == [] and adapter.get('entry_blockers') == []
                     and actual_cash == p.account_cash)
        except (ValueError, TypeError, KeyError, AttributeError):
            fresh = False
        if not fresh:
            return waiting('ACCOUNT_NOT_READY')
        flat = not (p.positions or p.get_open_orders() or p.exit_intents or p.cancel_requests
                    or adapter.get('positions'))
        if not flat:
            if flows or state is None:
                return waiting('POSITIONS_OR_ORDERS_PENDING')
            # 보유 중에는 예약·수수료로 현금이 달라질 수 있어 기준을 전진시키지 않는다.
            self.checked_at = observed
            self._publish('CURRENT', 'CASH_CHECK_AFTER_FLAT', observed, baseline_at=stamp)
            self.snapshot = None
            return False
        cash_state = self.repo.get_control(CASH)
        try:
            if state is None:
                if cash_state is not None or actual_cash < p.cash:
                    raise ValueError('최초 현금 기준 불일치')
                reserve = actual_cash-p.cash
                cash_state = {'version': 1, 'account_seq': p.account_seq,
                              'baseline_at': stamp, 'reserve': str(reserve)}
            else:
                if (not isinstance(cash_state, dict)
                        or set(cash_state) != {'version', 'account_seq', 'baseline_at', 'reserve'}
                        or type(cash_state.get('version')) is not int or cash_state['version'] != 1
                        or type(cash_state.get('account_seq')) is not int or cash_state['account_seq'] != p.account_seq
                        or cash_state.get('baseline_at') != state.get('baseline_at')):
                    raise ValueError('현금 기준 불일치')
                reserve = decimal(cash_state['reserve'], nonnegative=True)
            delta = sum((flow.amount for flow in flows), Decimal(0))
            if actual_cash != p.cash + reserve + delta:
                raise ValueError('계좌 잔고와 입출금 내역 불일치')
            cash = p.cash
            for flow in flows:
                cash += flow.amount
                if cash < 0 or self.repo.get_record('capital_flows', flow.id) is not None:
                    raise ValueError('자금 변경 순서 또는 영수증 불일치')
        except (ValueError, TypeError, KeyError):
            self._publish('REVIEW', 'CASH_OR_RECEIPT_MISMATCH', observed, flows=flows, baseline_at=stamp)
            self.snapshot = None
            return False
        for flow in flows:
            self._capital_mutating = True
            p.apply_capital_flow(flow.id, flow.amount, now, capital_change_verified=True)
            receipt = self.repo.get_record('capital_flows', flow.id)
            receipt.update(source='toss_transactions', source_time=flow.source_time.isoformat(),
                           source_kind=flow.source_kind)
            self.repo.record('capital_flows', receipt)
        if flows:
            # 장부와 입력 기준도 같은 커밋에 보관한다. 다음 tick이 화면 요약을 갱신한다.
            engine_state = self.repo.load_state()
            if engine_state is not None:
                engine_state['broker'] = p.to_state()
                self.repo.save_state(engine_state)
            self.last_applied_at, self.last_applied_amount = now.isoformat(), str(delta)
        if state != proposal.state:
            self.repo.set_control(STATE, proposal.state)
        if self.repo.get_control(CASH) != cash_state:
            self.repo.set_control(CASH, cash_state)
        self.checked_at = observed
        self._publish('APPLIED' if flows else 'CURRENT', 'MATCHED', observed, baseline_at=stamp)
        self.snapshot = None
        return bool(flows)

    async def aclose(self):
        task, self.task = self.task, None
        self.checked_at = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
