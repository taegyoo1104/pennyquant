"""잔고 소진·재시작·재시도에도 입출금으로 투자 성과가 바뀌지 않는지 확인한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from sessionquant.portfolio.broker import PaperBroker
from sessionquant.portfolio.models import OrderIntent, PortfolioSettings


NOW = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)


def broker():
    result = PaperBroker(PortfolioSettings(initial_cash='100'))
    result.roll_session(NOW)
    return result


@pytest.mark.parametrize('later_day', [False, True])
def test_full_withdrawal_restart_and_redeposit_preserve_linked_return(later_day):
    account = broker()
    account.cash = Decimal('120')  # 외부 입출금 전에 발생한 투자 이익을 반영한다.
    account.apply_capital_flow('withdraw-all', '-120.00', NOW + timedelta(seconds=1))
    empty = account.capital_summary()
    assert account.cash == 0
    assert empty['total_return'] == Decimal('.20')
    assert empty['return_index'] == Decimal('1.20')
    assert empty['net_pnl'] == Decimal('20')

    restored = PaperBroker.from_state(account.to_state())
    assert restored.capital_summary() == empty
    when = NOW + (timedelta(days=1) if later_day else timedelta(seconds=2))
    if later_day:
        restored.roll_session(when)
    restored.apply_capital_flow('reinvest', '200.00', when)
    summary = restored.capital_summary()
    assert restored.cash == Decimal('200')
    assert summary['initial_capital'] == Decimal('100')
    assert summary['net_contributions'] == Decimal('180')
    assert summary['net_pnl'] == Decimal('20')
    assert summary['total_return'] == Decimal('.20')
    assert summary['daily_return'] == (Decimal('0') if later_day else Decimal('.20'))


def test_funding_and_empty_interval_cannot_clear_same_day_loss_halt():
    account = broker()
    account.cash = Decimal('97')
    assert account.check_daily_loss(NOW)
    account.apply_capital_flow('withdraw-loss-balance', '-97', NOW + timedelta(seconds=1))
    account.apply_capital_flow('replace-capital', '100', NOW + timedelta(seconds=2))
    assert account.halted
    assert account.check_daily_loss(NOW + timedelta(seconds=2))
    summary = account.capital_summary()
    assert summary['total_return'] == Decimal('-.03')
    assert summary['daily_return'] == Decimal('-.03')
    assert summary['net_pnl'] == Decimal('-3')
    assert summary['daily_pnl'] == Decimal('-3')


def test_deposit_after_loss_does_not_dilute_daily_loss_limit():
    account = broker()
    account.cash = Decimal('99')
    account.apply_capital_flow('extra-capital', '900', NOW + timedelta(seconds=1))
    funded = account.capital_summary()
    assert funded['daily_return'] == Decimal('-.01')
    assert funded['total_return'] == Decimal('-.01')
    assert funded['daily_pnl'] == Decimal('-1')
    account.cash *= Decimal('.989')
    assert account.capital_summary()['daily_return'] == Decimal('-.02089')
    assert account.check_daily_loss(NOW + timedelta(seconds=2))


@pytest.mark.parametrize('equity', ['0', '-0.01'])
def test_loss_depletion_is_not_treated_as_an_intentional_full_withdrawal(equity):
    account = broker()
    account.cash = Decimal(equity)
    previous_cash = account.cash
    with pytest.raises(ValueError):
        account.apply_capital_flow('rescue', '900', NOW + timedelta(seconds=1))
    assert account.cash == previous_cash
    assert account.settings.initial_cash == Decimal('100')


def test_original_event_retry_is_noop_after_later_flows_and_session_rollover():
    account = broker()
    first_at = NOW + timedelta(seconds=1)
    first = account.apply_capital_flow('deposit-1', '900', first_at)
    account.apply_capital_flow('withdraw-2', '-10', NOW + timedelta(seconds=2))
    account.roll_session(NOW + timedelta(days=1))
    account.expire_orders(NOW + timedelta(days=1, seconds=1))
    before = deepcopy(account.to_state())

    retry = account.apply_capital_flow('deposit-1', '900.00', first_at)

    assert retry == first
    assert account.to_state() == before


@pytest.mark.parametrize('amount,when', [
    ('901', NOW + timedelta(seconds=1)),
    ('900', NOW + timedelta(seconds=2)),
])
def test_reusing_event_id_with_different_terms_cannot_mutate_capital(amount, when):
    account = broker()
    account.apply_capital_flow('deposit-1', '900', NOW + timedelta(seconds=1))
    before = deepcopy(account.to_state())
    with pytest.raises(ValueError):
        account.apply_capital_flow('deposit-1', amount, when)
    assert account.to_state() == before


def test_distinct_events_can_share_timestamp_but_cannot_precede_ledger_clock():
    account = broker()
    current = NOW + timedelta(seconds=10)
    account.expire_orders(current)
    before = deepcopy(account.to_state())
    with pytest.raises(ValueError):
        account.apply_capital_flow('backdated', '100', current - timedelta(microseconds=1))
    assert account.to_state() == before
    account.apply_capital_flow('deposit', '100', current)
    account.apply_capital_flow('withdraw', '-50', current)
    assert account.cash == Decimal('150')
    assert account.capital_summary()['net_contributions'] == Decimal('150')
    assert account.capital_summary()['total_return'] == 0


def test_legacy_restore_preserves_existing_profit_and_daily_baseline():
    account = broker()
    account.cash = Decimal('123')
    account.day_start_equity = Decimal('120')
    legacy_keys = {
        'version', 'mode', 'settings', 'cash', 'equity', 'day_start_equity', 'reserved_cash',
        'realized_pnl', 'session_date', 'halted', 'orders', 'positions', 'fills',
        'exit_intents', 'alerts', 'quote_watermarks', 'quote_sequences', 'last_event_at',
    }
    legacy = {key: value for key, value in account.to_state().items() if key in legacy_keys}
    legacy['version'] = 2
    original = deepcopy(legacy)

    restored = PaperBroker.from_state(legacy)
    summary = restored.capital_summary()

    assert legacy == original
    assert restored.cash == Decimal('123')
    assert restored.day_start_equity == Decimal('120')
    assert summary['initial_capital'] == Decimal('100')
    assert summary['net_contributions'] == Decimal('100')
    assert summary['net_pnl'] == Decimal('23')
    assert summary['daily_pnl'] == Decimal('3')
    assert summary['total_return'] == Decimal('.23')
    assert summary['daily_return'] == Decimal('.025')
    restored.apply_capital_flow('after-migration', '900', NOW + timedelta(seconds=1))
    after = restored.capital_summary()
    assert after['net_pnl'] == Decimal('23')
    assert after['daily_pnl'] == Decimal('3')
    assert after['total_return'] == Decimal('.23')
    assert after['daily_return'] == Decimal('.025')


def test_failed_withdrawal_keeps_cash_reservations_and_does_not_consume_event_id():
    account = broker()
    order = account.submit_order(OrderIntent('pending-buy', 'AAPL', 'buy', NOW,
        Decimal('20'), amount=Decimal('20'), stop_price=Decimal('19')), NOW)
    assert order in account.get_open_orders()
    reserved = account.reserved_cash
    available = account.cash - reserved
    before = deepcopy(account.to_state())
    when = NOW + timedelta(seconds=1)
    with pytest.raises(ValueError):
        account.apply_capital_flow('withdraw', -(available + Decimal('.01')), when)
    assert account.to_state() == before

    account.apply_capital_flow('withdraw', -available, when)
    assert account.cash == reserved
    assert account.reserved_cash == reserved
    assert account.capital_summary()['total_return'] == 0


def test_compact_history_restore_requires_verified_new_id_before_session_changes():
    account = broker()
    account.apply_capital_flow('first-deposit', '900', NOW + timedelta(seconds=1))
    account.apply_capital_flow('withdraw', '-10', NOW + timedelta(seconds=2))
    account.capital.use_external_history()
    account.submit_order(OrderIntent('pending-buy', 'AAPL', 'buy',
        NOW + timedelta(seconds=2), Decimal('20'), amount=Decimal('20'),
        stop_price=Decimal('19')), NOW + timedelta(seconds=2))
    account.halted = True
    restored = PaperBroker.from_state(account.to_state())
    before = deepcopy(restored.to_state())
    when = NOW + timedelta(days=1)

    with pytest.raises(ValueError):
        restored.apply_capital_flow('next-deposit', '5', when)

    assert restored.to_state() == before
    assert restored.halted
    assert restored.get_order('pending-buy').status == 'submitted'
    receipt = restored.apply_capital_flow('next-deposit', '5', when,
                                         history_verified=True)
    assert receipt['capital_revision'] == 3
    assert restored.cash == Decimal('995')
    assert restored.capital_summary()['net_contributions'] == Decimal('995')
    assert restored.capital_summary()['total_return'] == 0
    assert restored.capital_summary()['daily_return'] == 0
    assert not restored.halted
    assert restored.get_order('pending-buy').status == 'cancelled'
    again = PaperBroker.from_state(restored.to_state())
    assert again.capital_summary() == restored.capital_summary()


def test_live_compaction_cannot_turn_an_unverified_old_id_into_another_deposit():
    account = broker()
    first_at = NOW + timedelta(seconds=1)
    account.apply_capital_flow('old-deposit', '900', first_at)
    account.apply_capital_flow('last-withdrawal', '-10', first_at)
    account.capital.use_external_history()
    restored = PaperBroker.from_state(account.to_state())
    before = deepcopy(restored.to_state())

    with pytest.raises(ValueError):
        restored.apply_capital_flow('old-deposit', '900', first_at)

    assert restored.to_state() == before
