"""실계좌 전략의 주문 없는 기본 점검과 명시적 실행 진입점."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import os

from ..collectors.toss_market import TossMarketClient
from ..collectors.common import CapabilityUnavailable
from ..database.repository import Repository
from ..locking import exclusive_lock
from ..models import jsonable
from .broker import FractionalLiveBroker
from .commissions import commission_day, load_commission_estimate
from .strategy_config import LiveStrategyConfig, load_live_strategy_config
from .storage import StorageGate


IDENTITY = 'live_strategy_identity_v1'
PREFLIGHT = 'live_strategy_preflight'


@dataclass(frozen=True)
class LiveStrategyActivation:
    config: LiveStrategyConfig
    account_seq: int
    acknowledged: bool = False

    def __post_init__(self):
        if type(self.account_seq) is not int or self.account_seq <= 0 or self.acknowledged is not True:
            raise ValueError('실계좌 실행은 유효한 계좌 순번과 이번 실행의 명시적 확인이 필요합니다.')

    def eligibility_verifier(self, symbol, now, *, allocated_equity=None):
        return self.config.verify_entry(symbol, now, allocated_equity=allocated_equity)


def prepare_environment():
    """환경변수의 장부 강제 지정이 모의 장부나 다른 실계좌를 가리키지 못하게 한다."""
    if os.environ.get('SQ_DB_NAMESPACE') or os.environ.get('PQ_DB_NAMESPACE'):
        raise ValueError('실계좌는 SQ_DB_NAMESPACE·PQ_DB_NAMESPACE 강제 지정을 해제해야 합니다.')
    backend = os.environ.get('SQ_DB_BACKEND', os.environ.get('PQ_DB_BACKEND'))
    if backend and backend.lower() != 'mysql':
        raise ValueError('실계좌 실행은 MySQL 장부만 지원합니다.')
    os.environ['SQ_DB_BACKEND'] = 'mysql'
    os.environ['SQ_ENVIRONMENT'] = 'LIVE_LOCAL'


async def select_account(market, confirm_account_seq=None):
    accounts = await market.accounts()
    eligible = [row for row in accounts if row.get('accountType') == 'BROKERAGE'
                and type(row.get('accountSeq')) is int and row['accountSeq'] > 0]
    selected = market.account_seq
    if selected is None:
        if len(eligible) != 1:
            raise ValueError('종합매매 계좌가 여러 개이거나 없습니다. TOSS_ACCOUNT_SEQ로 본인 계좌를 선택하세요.')
        selected = eligible[0]['accountSeq']
    if type(selected) is not int or not any(row['accountSeq'] == selected for row in eligible):
        raise ValueError('선택한 종합매매 계좌를 확인하지 못했습니다.')
    if confirm_account_seq is not None and selected != confirm_account_seq:
        raise ValueError('실주문 확인 계좌와 선택된 계좌가 다릅니다.')
    market.account_seq = selected
    return selected


@contextmanager
def account_lease(repo, account_seq):
    """동일 MySQL 서버에서는 계좌별 활성 엔진을 하나로 제한한다."""
    name = 'sessionquant-account:' + sha256(str(account_seq).encode()).hexdigest()[:40]
    locked = repo._execute('SELECT GET_LOCK(%s,0)', (name,), fetch='one')
    if not locked or locked[0] != 1:
        raise RuntimeError('다른 실계좌 엔진이 같은 계좌를 사용 중입니다.')
    try:
        yield
    finally:
        repo._execute('SELECT RELEASE_LOCK(%s)', (name,), fetch='one')


def bind_live_identity(repo, config, account_seq):
    state = repo.load_state()
    runtime = repo.get_control('sq_runtime')
    if ((state is not None and state.get('environment') != 'LIVE_LOCAL')
            or (runtime is not None and runtime.get('environment') != 'LIVE_LOCAL')
            or repo.get_control('fractional_live_v1') is not None):
        raise ValueError('모의 장부·기존 단일 주문 시험 장부를 실계좌 전략 장부로 재사용할 수 없습니다.')
    identity = {'version': 1, 'account_seq': account_seq, 'strategy': config.strategy,
                'paper_data_policy': config.paper_data_policy,
                'portfolio': jsonable(asdict(config.settings))}
    previous = repo.get_control(IDENTITY)
    if previous is not None and previous != identity:
        raise ValueError('저장된 실계좌 또는 위험 한도가 다릅니다. 기존 주문·잔고를 먼저 확인하세요.')
    if previous is None:
        if (state is not None or repo.get_control('fractional_strategy_v1') is not None
                or any(repo.recent(kind, limit=1) for kind in ('orders', 'executions', 'positions'))):
            raise ValueError('계좌 확인 기록 없는 기존 실거래 장부를 자동으로 연결하지 않습니다.')
    repo.set_control(IDENTITY, identity)


async def preflight(config: LiveStrategyConfig):
    """증권사에는 조회만 하고, 별도 장부에 점검 결과를 남긴다."""
    market = TossMarketClient()
    broker = None
    try:
        account_seq = await select_account(market)
        with ExitStack() as stack:
            stack.enter_context(exclusive_lock(str(config.db_path) + '.engine.lock',
                message='다른 엔진이 실계좌 장부를 사용 중입니다.'))
            repo = Repository(config.db_path, backend='mysql')
            stack.callback(repo.close)
            stack.enter_context(repo.engine_lease())
            stack.enter_context(account_lease(repo, account_seq))
            bind_live_identity(repo, config, account_seq)
            broker = FractionalLiveBroker(market, repo, armed=False, multi_strategy=True,
                                         max_positions=config.settings.max_positions,
                                         eligibility_checked_at=config.eligibility_checked_at)
            reconciled = await broker.reconcile()
            await broker.refresh_entry_constraints(wait=True)
            now = datetime.now(timezone.utc)
            from .portfolio import LivePortfolioBroker
            portfolio = LivePortfolioBroker(config.settings, repo, account_seq)
            blockers = config.configuration_blockers(now, allocated_equity=(
                portfolio.allocation_limit if portfolio.capital.capital_revision else None))
            blockers.extend(broker.entry_blockers)
            storage = StorageGate()
            storage_ready = storage.permits(now)
            if not storage_ready:
                blockers.append(storage.reason)
            commission_rate = None
            commission_error = None
            try:
                commission_rate = await load_commission_estimate(market, now)
            except CapabilityUnavailable as exc:
                commission_error = str(exc)
                blockers.append(commission_error)
            if not reconciled:
                blockers.append('실제 주문·잔고 대사 실패')
            if broker.state.get('baseline'):
                blockers.append('전략 장부에 속하지 않은 기존 보유 주식이 있음')
            # 새 전략은 명시된 배정 자금을 확보한 계좌에서 시작한다. 재실행의 보유분은 따로 표시한다.
            if not broker.orders and broker.cash < portfolio.allocation_limit:
                blockers.append('초기 배정 자금보다 달러 매수 가능 금액이 적음')
            report = {'mode': 'live_strategy_preflight', 'environment': config.environment,
                      'checked_at': now.isoformat(), 'live_orders_enabled': False,
                      'actual_order_permissions_verified': False,
                      'commission_verified': commission_rate is not None,
                      'commission_rate_estimate': str(commission_rate) if commission_rate is not None else None,
                      'commission_checked_day': commission_day(now).isoformat() if commission_rate is not None else None,
                      'commission_error': commission_error,
                      'account_seq': account_seq, 'account_verified': True,
                      'reconciled': reconciled, 'cash_buying_power': str(broker.cash),
                      'allocated_cash': str(portfolio.allocation_limit),
                      'capital': jsonable(portfolio.capital_summary()),
                      'allowed_symbols': list(config.allowed_symbols),
                      'eligibility_reconfirmation': broker.eligibility_reconfirmation(now),
                      'symbol_configuration_status': 'CONFIGURED' if config.allowed_symbols else 'UNCONFIGURED',
                      'storage_supervised': storage.supervised,
                      'storage_ready': storage_ready if storage.supervised else None,
                      'managed_positions': {symbol: str(qty) for symbol, qty in broker.owned_quantities().items()},
                      'buy_blockers': blockers, 'order_poll_seconds': config.order_poll_seconds}
            repo.set_control(PREFLIGHT, report)
            return report
    finally:
        if broker is not None:
            await broker.close_entry_checks()
        await market.aclose()


async def live_strategy(config_path, *, execute=False, acknowledge=False, confirm_account_seq=None,
                        no_dashboard=False, port=8503, max_cycles=None):
    config = load_live_strategy_config(config_path)
    if type(execute) is not bool or type(acknowledge) is not bool:
        raise ValueError('실계좌 실행 확인 값은 불리언이어야 합니다.')
    if confirm_account_seq is not None and (type(confirm_account_seq) is not int or confirm_account_seq <= 0):
        raise ValueError('계좌 순번은 양의 정수여야 합니다.')
    if execute and (not acknowledge or confirm_account_seq is None):
        raise ValueError('실주문은 --execute --acknowledge-live-orders --confirm-account-seq가 모두 필요합니다.')
    if not execute and (acknowledge or confirm_account_seq is not None):
        raise ValueError('주문 없는 점검에는 실주문 확인 옵션을 사용하지 않습니다.')
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError('대시보드 포트는 1024~65535여야 합니다.')
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        raise ValueError('max_cycles는 양의 정수여야 합니다.')
    prepare_environment()
    if not execute:
        return await preflight(config)
    market = TossMarketClient()
    try:
        account_seq = await select_account(market, confirm_account_seq)
    finally:
        await market.aclose()
    activation = LiveStrategyActivation(config, account_seq, acknowledge)
    # 자격 확인은 새 매수에서 검사한다. 이미 남아 있는 주문·보유 관리의 재시작을 막지 않는다.
    from ..session_runtime import run_session
    return await run_session(config, no_dashboard=no_dashboard, port=port, max_cycles=max_cycles,
                             desktop_notifications=False, live_context=activation)
