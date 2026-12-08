"""자동 입출금의 계좌 대사·예산·영구 원장·커밋 장애를 실제 주문 없이 검증한다."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from sessionquant.database.repository import Repository
from sessionquant.live import capital_sync
from sessionquant.live.capital_sync import CASH, STATE, STATUS, CapitalSyncGate
from sessionquant.live.capital_sync_state import plan, scan_window
from sessionquant.live.capital_transactions import CashMovement
from sessionquant.live.portfolio import LivePortfolioBroker
from sessionquant.portfolio.models import FractionalPosition
from sessionquant.trading_controls import KEY
from test_live_capital_flows import prepare
from test_mysql_integration import mysql_repositories  # noqa: F401


NOW = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)


def cash_row(label='deposit', *, amount='900', at=NOW+timedelta(seconds=1),
             classification='capital', kind='DEPOSIT', reason='VERIFIED_CASH'):
    return CashMovement(sha256(label.encode()).hexdigest(), at.date(), at, kind, 'USD',
                        Decimal(amount) if amount is not None else None, classification, reason)


def make_env(repo, *, cash='100', now=NOW):
    portfolio, control = prepare(repo, buying_power=cash, now=now)
    current = [now]
    portfolio.clock = lambda: current[0]
    engine = SimpleNamespace(repo=repo, broker=portfolio, control_state=control, failed=False)
    market = SimpleNamespace(account_seq=7)
    gate = CapitalSyncGate(engine, market)
    return SimpleNamespace(repo=repo, portfolio=portfolio, control=control, current=current,
                           engine=engine, market=market, gate=gate)


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    monkeypatch.setattr(capital_sync, 'maintenance_blocked', lambda: False)
    repo = Repository(tmp_path/'auto-capital.db', backend='sqlite')
    env = make_env(repo)
    yield env
    repo.close()


def snapshot(env, rows=(), *, cash=None, now=None, fetch_at=None, observed=None, apply=True):
    now = now or env.current[0]
    env.current[0] = now
    if cash is not None:
        env.portfolio.account_cash = Decimal(cash)
    adapter = env.repo.get_control('live_adapter_status')
    adapter.update(observed_at=now.isoformat(), cash_buying_power=str(env.portfolio.account_cash))
    env.repo.set_control('live_adapter_status', adapter)
    state = env.repo.get_control(STATE)
    env.gate.snapshot = (state, scan_window(state, fetch_at or now), tuple(rows), observed or now, None, None)
    if apply:
        env.gate.after_reconcile(now)
    return env.repo.get_control(STATUS)


def baseline(env, *, cash='100', rows=(), now=None):
    status = snapshot(env, rows, cash=cash, now=now)
    assert status['status'] == 'CURRENT'
    assert env.portfolio.capital.capital_revision == 0
    assert env.repo.all('capital_flows') == []
    return env.repo.get_control(STATE)


def test_first_baseline_then_900_dollar_deposit_changes_budget_without_profit(sync_env):
    env = sync_env
    baseline(env)
    result = snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert result['status'] == 'APPLIED' and result['last_applied_amount'] == '900.00'
    assert env.portfolio.cash == 1000 and env.portfolio.allocation_limit == 1000
    assert env.portfolio.get_available_cash() == 1000
    summary = env.portfolio.capital_summary()
    assert summary['net_contributions'] == 1000
    assert summary['net_pnl'] == summary['daily_pnl'] == 0
    assert summary['total_return'] == summary['daily_return'] == 0
    assert env.repo.get_control(STATE)['capital_revision'] == 1
    assert env.repo.get_control('live_portfolio_v1')['cash'] == '1000.00'
    assert env.repo.load_state()['broker']['cash'] == '1000.00'
    assert env.repo.get_control(KEY)['running'] is False
    assert env.repo.all('orders') == env.repo.all('executions') == []
    receipt, = env.repo.all('capital_flows')
    assert receipt['source'] == 'toss_transactions'
    assert receipt['source_time'] == cash_row().occurred_at.isoformat()
    assert receipt['occurred_at'] == (NOW+timedelta(seconds=2)).isoformat()


def test_existing_unallocated_cash_and_historical_deposits_are_not_swept_into_budget(sync_env):
    env = sync_env
    old = cash_row('historical', at=NOW-timedelta(days=1))
    baseline(env, cash='1000', rows=[old])
    assert env.portfolio.cash == 100
    assert env.repo.get_control(CASH)['reserve'] == '900'
    new = cash_row('new', amount='20')
    snapshot(env, [old, new], cash='1020', now=NOW+timedelta(seconds=2))
    assert env.portfolio.cash == 120 and env.portfolio.allocation_limit == 120
    assert env.repo.get_control(CASH)['reserve'] == '900'
    assert env.portfolio.capital_summary()['total_return'] == 0


def test_initial_baseline_waits_for_flat_account_before_accepting_history(sync_env):
    env = sync_env
    adapter = env.repo.get_control('live_adapter_status')
    adapter['positions'] = {'AAPL': '1'}
    env.repo.set_control('live_adapter_status', adapter)
    result = snapshot(env)
    assert result['status'] == 'WAITING_ACCOUNT' and result['reason'] == 'POSITIONS_OR_ORDERS_PENDING'
    assert env.repo.get_control(STATE) is None and env.repo.get_control(CASH) is None
    assert not env.gate.permits(NOW)
    adapter['positions'] = {}
    env.repo.set_control('live_adapter_status', adapter)
    baseline(env, now=NOW+timedelta(seconds=1))


def test_unchanged_accepted_history_only_refreshes_small_status(sync_env, monkeypatch):
    env = sync_env
    baseline(env)
    writes = []
    original = env.repo.set_control
    def tracked(name, row):
        writes.append(name)
        return original(name, row)
    monkeypatch.setattr(env.repo, 'set_control', tracked)
    snapshot(env, now=NOW+timedelta(seconds=60))
    assert STATE not in writes and CASH not in writes and 'live_portfolio_v1' not in writes
    assert STATUS in writes
    assert env.repo.get_control(STATUS)['status'] == 'CURRENT'


def test_identical_two_deposits_apply_twice_then_retry_and_restart_apply_neither(sync_env):
    env = sync_env
    baseline(env)
    row = cash_row()
    snapshot(env, [row, row], cash='1900', now=NOW+timedelta(seconds=2))
    assert env.portfolio.cash == 1900 and env.portfolio.capital.capital_revision == 2
    receipts = env.repo.all('capital_flows')
    assert len(receipts) == len({item['id'] for item in receipts}) == 2
    snapshot(env, [row, row], cash='1900', now=NOW+timedelta(seconds=3))
    assert env.portfolio.cash == 1900 and len(env.repo.all('capital_flows')) == 2
    restored = LivePortfolioBroker(env.portfolio.settings, env.repo, 7, clock=lambda: env.current[0])
    restored.account_cash, restored.ready, restored.armed = Decimal(1900), True, True
    env.portfolio = env.engine.broker = restored
    env.gate = CapitalSyncGate(env.engine, env.market)
    snapshot(env, [row, row], now=NOW+timedelta(seconds=4))
    assert restored.cash == 1900 and restored.capital.capital_revision == 2
    assert len(env.repo.all('capital_flows')) == 2
    assert env.repo.get_control(STATUS)['status'] == 'CURRENT'


@pytest.mark.parametrize('occupied', ['portfolio', 'broker', 'open_order', 'cancel'])
def test_new_money_waits_for_holdings_or_orders_to_clear_without_advancing_checkpoint(sync_env, occupied, monkeypatch):
    env = sync_env
    accepted = baseline(env)
    if occupied == 'portfolio':
        env.portfolio.positions['AAPL'] = FractionalPosition(
            'AAPL', Decimal('1'), Decimal('20'), Decimal(0), Decimal('19'), NOW)
    elif occupied == 'broker':
        adapter = env.repo.get_control('live_adapter_status')
        adapter['positions'] = {'AAPL': '1'}
        env.repo.set_control('live_adapter_status', adapter)
    elif occupied == 'open_order':
        monkeypatch.setattr(env.portfolio, 'get_open_orders', lambda: [SimpleNamespace()])
    else:
        env.portfolio.cancel_requests.add('cancel-pending')
    result = snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert result['status'] == 'PENDING' and result['reason'] == 'POSITIONS_OR_ORDERS_PENDING'
    assert result['pending_count'] == 1 and env.portfolio.cash == 100
    assert env.repo.get_control(STATE) == accepted and env.repo.all('capital_flows') == []
    assert not env.gate.permits(env.current[0])
    env.portfolio.positions.clear()
    env.portfolio.cancel_requests.clear()
    monkeypatch.setattr(env.portfolio, 'get_open_orders', lambda: [])
    adapter = env.repo.get_control('live_adapter_status')
    adapter['positions'] = {}
    env.repo.set_control('live_adapter_status', adapter)
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=3))
    assert env.portfolio.cash == 1000 and env.repo.get_control(STATUS)['status'] == 'APPLIED'


def test_without_new_movements_holding_cash_differences_wait_for_later_flat_comparison(sync_env):
    env = sync_env
    accepted = baseline(env)
    adapter = env.repo.get_control('live_adapter_status')
    adapter['positions'] = {'AAPL': '1'}
    env.repo.set_control('live_adapter_status', adapter)
    result = snapshot(env, cash='80', now=NOW+timedelta(seconds=2))
    assert result['status'] == 'CURRENT' and result['reason'] == 'CASH_CHECK_AFTER_FLAT'
    assert env.repo.get_control(STATE) == accepted
    assert env.portfolio.cash == 100 and env.repo.all('capital_flows') == []


@pytest.mark.parametrize(('rows', 'cash'), [((), '101'), ((cash_row(),), '999.99'),
                                         ((cash_row(),), '1000.001')])
def test_unexplained_cash_or_net_amount_mismatch_never_becomes_principal(sync_env, rows, cash):
    env = sync_env
    accepted = baseline(env)
    result = snapshot(env, rows, cash=cash, now=NOW+timedelta(seconds=2))
    assert result['status'] == 'REVIEW' and result['reason'] == 'CASH_OR_RECEIPT_MISMATCH'
    assert env.portfolio.cash == 100 and env.repo.all('capital_flows') == []
    assert env.repo.get_control(STATE) == accepted


@pytest.mark.parametrize(('kind', 'reason'), [('DIVIDEND', 'INVESTMENT_CASH_FLOW'),
                                            ('DEPOSIT', 'CANCELLATION'), ('FEE', 'INVESTMENT_CASH_FLOW')])
def test_income_cancellation_and_fees_require_review_instead_of_treating_them_as_deposits(sync_env, kind, reason):
    env = sync_env
    accepted = baseline(env)
    row = cash_row(kind=kind, amount=None, classification='review', reason=reason)
    result = snapshot(env, [row], cash='1000', now=NOW+timedelta(seconds=2))
    assert result['status'] == 'REVIEW' and result['reason'] == 'MOVEMENT_REQUIRES_REVIEW'
    assert env.repo.get_control(STATE) == accepted and env.portfolio.cash == 100


def test_full_withdrawal_and_later_deposit_preserve_return_index(sync_env):
    env = sync_env
    baseline(env)
    withdrawal = cash_row('withdraw-all', amount='-100', kind='WITHDRAWAL')
    snapshot(env, [withdrawal], cash='0', now=NOW+timedelta(seconds=2))
    assert env.portfolio.cash == env.portfolio.allocation_limit == 0
    assert env.portfolio.capital_summary()['total_return'] == 0
    deposit = cash_row('refund', amount='1000', at=NOW+timedelta(seconds=3))
    snapshot(env, [withdrawal, deposit], cash='1000', now=NOW+timedelta(seconds=4))
    assert env.portfolio.cash == 1000 and env.portfolio.capital_summary()['total_return'] == 0
    assert env.portfolio.capital_summary()['net_pnl'] == 0


def test_negative_intermediate_strategy_balance_is_reviewed_even_with_zero_net_flow(sync_env):
    env = sync_env
    accepted = baseline(env)
    withdrawal = cash_row('too-large-first', amount='-150', kind='WITHDRAWAL')
    deposit = cash_row('later-deposit', amount='150', at=NOW+timedelta(seconds=2))
    result = snapshot(env, [deposit, withdrawal], cash='100', now=NOW+timedelta(seconds=3))
    assert result['status'] == 'REVIEW' and result['reason'] == 'CASH_OR_RECEIPT_MISMATCH'
    assert env.portfolio.cash == 100 and env.repo.all('capital_flows') == []
    assert env.repo.get_control(STATE) == accepted


def test_preexisting_receipt_with_unadvanced_checkpoint_requires_review(sync_env):
    env = sync_env
    accepted = baseline(env)
    proposed = plan(accepted, (cash_row(),), account_seq=7, now=NOW+timedelta(seconds=2), capital_revision=0)
    env.repo.record('capital_flows', {'id': proposed.flows[0].id, 'timestamp': NOW.isoformat(),
                                     'account_seq': 7, 'mode': 'live', 'amount': '900'})
    result = snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert result['status'] == 'REVIEW' and result['reason'] == 'CASH_OR_RECEIPT_MISMATCH'
    assert env.portfolio.cash == 100 and env.repo.get_control(STATE) == accepted


@pytest.mark.parametrize('failed_write', ['receipt', 'checkpoint'])
def test_write_failure_rolls_back_all_state_and_blocks_later_phantom_memory_save(sync_env, monkeypatch, failed_write):
    env = sync_env
    accepted = baseline(env)
    original_record, original_control = env.repo.record, env.repo.set_control
    def broken_record(kind, row):
        if failed_write == 'receipt' and kind == 'capital_flows':
            raise RuntimeError('입출금 원장 저장 실패')
        return original_record(kind, row)
    def broken_control(name, row):
        if failed_write == 'checkpoint' and name == STATE:
            raise RuntimeError('입출금 기준 저장 실패')
        return original_control(name, row)
    monkeypatch.setattr(env.repo, 'record', broken_record)
    monkeypatch.setattr(env.repo, 'set_control', broken_control)
    with pytest.raises(RuntimeError, match='저장 실패'):
        snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert env.engine.failed and env.portfolio.failed
    assert not env.portfolio.ready and not env.portfolio.armed
    assert env.repo.get_control(STATE) == accepted and env.repo.all('capital_flows') == []
    with pytest.raises(RuntimeError):
        env.portfolio._save()
    restored = LivePortfolioBroker(env.portfolio.settings, env.repo, 7)
    assert restored.cash == 100 and restored.capital.capital_revision == 0
    assert env.repo.load_state()['broker']['cash'] == '100'


def test_read_timeout_before_capital_mutation_can_retry_without_disabling_risk_exits(sync_env, monkeypatch):
    env = sync_env
    accepted = baseline(env)
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2), apply=False)
    original = env.repo.get_control
    def timeout(name, *args):
        if name == CASH:
            raise RuntimeError('3024')
        return original(name, *args)
    monkeypatch.setattr(env.repo, 'get_control', timeout)
    with pytest.raises(RuntimeError, match='3024'):
        env.gate.after_reconcile(env.current[0])
    assert not env.engine.failed and not env.portfolio.failed
    assert not env.gate.permits(env.current[0])
    assert env.gate.snapshot is None and env.gate.attempted_at is None
    assert env.portfolio.cash == 100 and env.repo.all('capital_flows') == []
    assert env.repo.get_control(STATE) == accepted
    # 조회가 복구되면 영속 기준을 다시 읽어 한 번만 반영할 수 있다.
    monkeypatch.setattr(env.repo, 'get_control', original)
    env.portfolio._save()
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=3))
    assert env.portfolio.cash == 1000 and len(env.repo.all('capital_flows')) == 1


class FailCapitalCommit:
    """자금 변경 트랜잭션을 커밋하기 전후의 응답 유실을 한 번 재현한다."""
    def __init__(self, connection, *, committed):
        self.connection, self.committed, self.fired = connection, committed, False

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def commit(self):
        row = self.connection.execute('SELECT payload FROM controls WHERE name=?', (STATE,)).fetchone()
        state = json.loads(row[0]) if row else {}
        if not self.fired and state.get('capital_revision') == 1:
            self.fired = True
            if self.committed:
                self.connection.commit()
            raise sqlite3.OperationalError('입출금 바깥 커밋 결과 불명')
        return self.connection.commit()


@pytest.mark.parametrize('committed', [False, True])
def test_uncertain_outer_commit_stops_runtime_and_recovery_reads_only_durable_result(sync_env, committed):
    env = sync_env
    baseline(env)
    env.repo.db = FailCapitalCommit(env.repo.db, committed=committed)
    with pytest.raises(sqlite3.OperationalError, match='커밋 결과 불명'):
        snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert env.engine.failed and env.portfolio.failed and not env.portfolio.armed
    with pytest.raises(RuntimeError):
        env.portfolio._save()
    restored = LivePortfolioBroker(env.portfolio.settings, env.repo, 7)
    assert restored.cash == (1000 if committed else 100)
    assert len(env.repo.all('capital_flows')) == (1 if committed else 0)
    assert env.repo.get_control(STATE)['capital_revision'] == (1 if committed else 0)
    assert not restored.ready and not restored.armed


def test_midnight_passed_during_empty_fetch_does_not_claim_unqueried_day(sync_env):
    env = sync_env
    before = datetime(2026, 12, 8, 14, 59, 59, tzinfo=timezone.utc)
    baseline(env, now=before)
    accepted = env.repo.get_control(STATE)
    after = before+timedelta(seconds=2)
    result = snapshot(env, now=after, fetch_at=before, observed=after)
    assert result['status'] == 'WAITING_ACCOUNT' and result['reason'] == 'SNAPSHOT_REFRESH_REQUIRED'
    assert env.repo.get_control(STATE) == accepted
    assert env.gate.snapshot is None and env.gate.attempted_at is None


def test_snapshot_too_old_is_refetched_without_allocation(sync_env):
    env = sync_env
    accepted = baseline(env)
    result = snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=181), observed=NOW)
    assert result['reason'] == 'SNAPSHOT_REFRESH_REQUIRED'
    assert env.portfolio.cash == 100 and env.repo.get_control(STATE) == accepted


def test_checkpoint_change_after_fetch_is_reviewed_without_overwriting_it(sync_env):
    env = sync_env
    accepted = baseline(env)
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2), apply=False)
    changed = {**accepted, 'capital_revision': 1}
    env.repo.set_control(STATE, changed)
    env.gate.after_reconcile(env.current[0])
    assert env.repo.get_control(STATUS)['reason'] == 'CHECKPOINT_CHANGED'
    assert env.repo.get_control(STATE) == changed and env.portfolio.cash == 100


@pytest.mark.parametrize('blocked', ['maintenance', 'command', 'not_ready', 'stale_account', 'account_changed'])
def test_operating_gates_hold_money_until_safe_reconciliation(sync_env, monkeypatch, blocked):
    env = sync_env
    accepted = baseline(env)
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2), apply=False)
    if blocked == 'maintenance':
        monkeypatch.setattr(capital_sync, 'maintenance_blocked', lambda: True)
    elif blocked == 'command':
        control = env.repo.get_control(KEY)
        control['pending_manual_sells'] = ['AAPL']
        env.repo.set_control(KEY, control)
    elif blocked == 'not_ready':
        env.portfolio.ready = False
    elif blocked == 'account_changed':
        env.market.account_seq = 8
    else:
        adapter = env.repo.get_control('live_adapter_status')
        adapter['observed_at'] = (NOW-timedelta(minutes=1)).isoformat()
        env.repo.set_control('live_adapter_status', adapter)
    env.gate.after_reconcile(env.current[0])
    assert env.repo.get_control(STATUS)['status'] == 'PENDING'
    assert env.repo.get_control(STATE) == accepted and env.portfolio.cash == 100
    assert env.repo.all('capital_flows') == []


@pytest.mark.asyncio
async def test_transaction_fetch_runs_in_background_and_close_cancels_it(sync_env, monkeypatch):
    env = sync_env
    started, finish, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def slow(*args):
        started.set()
        try:
            await finish.wait()
            return ()
        finally:
            cancelled.set()
    monkeypatch.setattr(capital_sync, 'fetch_cash_snapshot', slow)
    await asyncio.wait_for(env.gate.poll(NOW), timeout=.5)
    await asyncio.wait_for(started.wait(), timeout=.5)
    assert env.gate.task is not None and not env.gate.task.done()
    # 조회 작업이 끝나지 않아도 다른 비동기 작업과 대사 콜백이 진행된다.
    env.gate.after_reconcile(NOW)
    await asyncio.wait_for(asyncio.sleep(0), timeout=.5)
    assert env.repo.get_control(STATE) is None
    await env.gate.aclose()
    assert cancelled.is_set() and env.gate.task is None and not env.gate.permits(NOW)


@pytest.mark.asyncio
async def test_fetch_failure_is_sanitized_and_does_not_advance_baseline(sync_env, monkeypatch):
    env = sync_env
    async def failing(*args):
        raise RuntimeError('PRIVATE_KEY_PRIVATE_ACCOUNT')
    monkeypatch.setattr(capital_sync, 'fetch_cash_snapshot', failing)
    await env.gate.poll(NOW)
    env.gate.after_reconcile(NOW)
    result = env.repo.get_control(STATUS)
    assert result['status'] == 'UNAVAILABLE' and result['reason'] == 'TRANSACTIONS_UNAVAILABLE'
    assert 'PRIVATE' not in json.dumps(result)
    assert env.repo.get_control(STATE) is None and env.repo.all('capital_flows') == []
    assert not env.gate.permits(NOW)


@pytest.mark.asyncio
async def test_background_fetch_uses_shared_market_and_does_not_repeat_within_interval(sync_env, monkeypatch):
    env = sync_env
    calls = []
    async def loaded(market, first, last):
        calls.append((market, first, last))
        return ()
    monkeypatch.setattr(capital_sync, 'fetch_cash_snapshot', loaded)
    await env.gate.poll(NOW)
    env.gate.after_reconcile(NOW)
    assert calls[0][0] is env.market
    assert env.gate.permits(NOW)
    for seconds in (1, 10, 59):
        await env.gate.poll(NOW+timedelta(seconds=seconds))
    assert len(calls) == 1
    assert not env.gate.permits(NOW+timedelta(seconds=180))
    assert not env.gate.permits(NOW-timedelta(seconds=1))
    await env.gate.aclose()


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires opt-in real MySQL 8')
def test_mysql_atomic_automatic_deposit_reopen_and_namespace_isolation(mysql_repositories, monkeypatch):
    monkeypatch.setattr(capital_sync, 'maintenance_blocked', lambda: False)
    repo = mysql_repositories(environment='LIVE_LOCAL')
    env = make_env(repo)
    baseline(env)
    snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    reopened = mysql_repositories(repo.config.namespace, environment='LIVE_LOCAL')
    restored = LivePortfolioBroker(env.portfolio.settings, reopened, 7)
    assert restored.cash == 1000 and restored.capital.capital_revision == 1
    assert len(reopened.all('capital_flows')) == 1
    assert reopened.get_control(STATE)['capital_revision'] == 1
    isolated = mysql_repositories(environment='LIVE_LOCAL')
    assert isolated.get_control(STATE) is None and isolated.all('capital_flows') == []


@pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires opt-in real MySQL 8')
def test_mysql_checkpoint_failure_rolls_back_receipt_and_budget(mysql_repositories, monkeypatch):
    monkeypatch.setattr(capital_sync, 'maintenance_blocked', lambda: False)
    repo = mysql_repositories(environment='LIVE_LOCAL')
    env = make_env(repo)
    accepted = baseline(env)
    original = repo.set_control
    def fail(name, value):
        if name == STATE:
            raise RuntimeError('자동 입출금 기준 저장 실패')
        return original(name, value)
    monkeypatch.setattr(repo, 'set_control', fail)
    with pytest.raises(RuntimeError, match='기준 저장 실패'):
        snapshot(env, [cash_row()], cash='1000', now=NOW+timedelta(seconds=2))
    assert env.engine.failed and env.portfolio.failed
    assert repo.get_control(STATE) == accepted and repo.all('capital_flows') == []
    restored = LivePortfolioBroker(env.portfolio.settings, repo, 7)
    assert restored.cash == 100 and restored.capital.capital_revision == 0
