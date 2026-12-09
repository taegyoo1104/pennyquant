"""실계좌 주문 확인을 분봉 수집과 독립된 작업으로 연결한다."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from ..collectors.common import CapabilityUnavailable
from ..models import utc
from ..portfolio.session import SessionExitManager
from .broker import FractionalLiveBroker
from .commissions import commission_day, load_commission_estimate
from .capital_sync import CapitalSyncGate
from .portfolio import LiveOrderWorker
from .strategy_runtime import select_account
from .storage import StorageGate


class CommissionGate:
    """수수료 추정은 계좌에서 갱신하며 실패해도 체결 조회·매도는 계속한다."""
    def __init__(self, engine, market):
        self.engine, self.market = engine, market
        self.checked_at = self.attempted_at = None
        self.available = False
        self._refresh_task = None

    async def poll(self, now):
        """수수료 HTTP 대기와 체결 대사를 분리하고 오류는 다음 확인 때 회수한다."""
        if self._refresh_task is not None and self._refresh_task.done():
            task, self._refresh_task = self._refresh_task, None
            await task
        if self._refresh_task is None:
            self._refresh_task = asyncio.create_task(self.refresh(now))
            # 즉시 끝난 캐시·모의 응답은 이번 순회에서 반영하되 네트워크는 기다리지 않는다.
            await asyncio.sleep(0)
            if self._refresh_task.done():
                task, self._refresh_task = self._refresh_task, None
                await task

    async def aclose(self):
        task, self._refresh_task = self._refresh_task, None
        self.available = False
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def permits(self, now):
        return (self.available and self.checked_at is not None
                and commission_day(now) == commission_day(self.checked_at)
                and 0 <= (utc(now) - self.checked_at).total_seconds() < 300)

    async def refresh(self, now):
        now = utc(now)
        interval = 300 if self.available else 60
        if (self.attempted_at is not None
                and commission_day(now) == commission_day(self.attempted_at)
                and 0 <= (now - self.attempted_at).total_seconds() < interval):
            return
        self.attempted_at = now
        try:
            rate = await asyncio.wait_for(load_commission_estimate(self.market, now), timeout=10)
        except (CapabilityUnavailable, asyncio.TimeoutError):
            self.available = False
            self.engine.repo.set_control('live_commission_check', {
                'status': 'UNAVAILABLE', 'checked_at': now.isoformat(),
                'new_buys_allowed': False,
            })
            return
        settings = replace(self.engine.broker.settings,
                           commission_rate=rate, commission_free_notional=Decimal(0))
        self.engine.broker.settings = settings
        self.engine.manager.settings = settings
        self.engine.exit_manager.manager.settings = settings
        self.engine.repo.set_control('live_commission_check', {
            'status': 'CONFIRMED_ESTIMATE', 'checked_at': now.isoformat(),
            'commission_rate': str(rate), 'commission_free_notional': '0',
            'new_buys_allowed': True,
        })
        self.checked_at, self.available = now, True


def submission_guard(engine, config, commissions, storage=None, capital=None):
    """실제 전송 직전 검사다. 이미 접수된 주문의 체결 확인에는 적용하지 않는다."""
    def check(intent, now):
        now = utc(now)
        if engine.failed or engine.broker.failed:
            raise CapabilityUnavailable('장부 저장 상태를 확인하지 못해 주문을 차단합니다.')
        if intent.side == 'sell':
            position = engine.broker.positions.get(intent.symbol)
            if position is None or intent.qty is None or intent.qty > position.qty:
                raise CapabilityUnavailable('실제 관리 잔량을 초과하는 매도입니다.')
            return True
        if storage is not None and not storage.permits(now):
            raise CapabilityUnavailable(storage.reason)
        if capital is not None and not capital.permits(now):
            raise CapabilityUnavailable('계좌 입출금과 전략 배정금 확인 후 신규 매수를 재개합니다.')
        config.verify_entry(intent.symbol, now, amount=intent.amount,
                            **({'allocated_equity': engine.broker.allocation_limit}
                               if engine.broker.capital.capital_revision else {}))
        if not commissions.permits(now):
            raise CapabilityUnavailable('현재 계좌 수수료를 확인하지 못해 신규 매수를 보류합니다.')
        if (not engine.broker.orders and not engine.broker.positions
                and engine.broker.account_cash < engine.broker.allocation_limit):
            raise CapabilityUnavailable('처음 운용할 전략 예산보다 실계좌 매수 가능 금액이 부족합니다.')
        control = engine.repo.get_control('trade_control_state', {}) or {}
        if (control.get('mode') != 'live' or control.get('account_seq') != engine.broker.account_seq
                or control.get('run_id') != (engine.control_state or {}).get('run_id')
                or control.get('armed') is not True or control.get('running') is not True
                or control.get('draining') or control.get('data_ready') is False
                or engine.repo.get_control('manual_halt', False) is True):
            raise CapabilityUnavailable('현재 실행에서 실계좌 신규 매수가 허용되지 않습니다.')
        if not SessionExitManager(engine.broker).permits_entry(now):
            raise CapabilityUnavailable('실계좌 신규 진입 시간이 아닙니다.')
        if not 0 <= (now - utc(intent.created_at)).total_seconds() < engine.broker.settings.order_ttl_seconds:
            raise CapabilityUnavailable('전송 전 주문 판단이 만료됐습니다.')
        quote = engine.market.quotes.get(intent.symbol)
        if (quote is None or not engine.broker.quote_is_fresh(quote, now)
                or engine.market.quote_is_conflicted(quote)
                or not engine._quote_entry_allowed(intent.symbol, now)):
            raise CapabilityUnavailable('전송 시점의 최신 호가를 확인하지 못했습니다.')
        return True
    return check


async def prepare_execution(engine, market, activation):
    """계좌 잠금은 호출자가 유지한다. 조회 성공 전에는 신규 주문을 만들지 않는다."""
    market.account_seq = activation.account_seq
    selected = await select_account(market, confirm_account_seq=activation.account_seq)
    if selected != activation.account_seq:
        raise CapabilityUnavailable('선택한 실계좌가 실행 계좌와 다릅니다.')
    transport = FractionalLiveBroker(market, engine.repo, armed=True, multi_strategy=True,
                                    max_positions=engine.broker.settings.max_positions,
                                    eligibility_checked_at=activation.config.eligibility_checked_at)
    transport.min_entry_to_exit_minutes = engine.broker.settings.min_entry_to_exit_minutes
    commissions = CommissionGate(engine, market)
    storage = StorageGate()
    capital = CapitalSyncGate(engine, market)

    def entry_check(symbol, now):
        transport.verify_eligibility(symbol, now)
        if not storage.permits(now):
            return False
        if not commissions.permits(now):
            return False
        if not capital.permits(now):
            return False
        if (not engine.broker.orders and not engine.broker.positions
                and engine.broker.account_cash < engine.broker.allocation_limit):
            return False
        if engine.broker.capital.capital_revision:
            return activation.eligibility_verifier(symbol, now, allocated_equity=engine.broker.allocation_limit)
        return activation.eligibility_verifier(symbol, now)

    engine.live_entry_check = entry_check

    def persist(now):
        # 네트워크 await 이후 같은 이벤트 루프에서 짧게 발행한다. 엔진 트랜잭션
        # 중에는 네트워크 요청을 보내지 않으며 매도 의도도 동일 장부에서 유지한다.
        engine.tick(now)

    async def before_poll(now):
        await commissions.poll(now)
        await capital.poll(now)

    async def close():
        await capital.aclose()
        await commissions.aclose()

    worker = LiveOrderWorker(engine.broker, transport,
        persist_callback=persist, poll_seconds=activation.config.order_poll_seconds,
        before_poll=before_poll, after_reconcile=capital.after_reconcile,
        close_callback=close, eligibility_verifier=entry_check,
        submission_guard=submission_guard(engine, activation.config, commissions, storage, capital))
    try:
        await worker.poll_once()
    except BaseException:
        await worker.aclose()
        raise
    engine.repo.set_control('live_strategy_started_at', datetime.now(timezone.utc).isoformat())
    return worker
