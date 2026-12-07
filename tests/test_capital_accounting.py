"""명시적 입출금의 수익률·원금·복원·영구 확인 기록 계약을 검증한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from sessionquant.models import Quote
from sessionquant.portfolio.broker import PaperBroker
from sessionquant.portfolio.capital import CapitalLedger, capital_summary_from_state
from sessionquant.portfolio.models import OrderIntent, serialize


D = Decimal
NOW = datetime(2026, 12, 7, 16, tzinfo=timezone.utc)


def test_explicit_deposit_preserves_performance_and_expands_available_capital():
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('110')
    receipt = broker.apply_capital_flow('deposit-900', '900.00', NOW)
    assert receipt['equity_before'] == 110 and receipt['equity_after'] == 1010
    assert broker.get_available_cash() == 1010
    assert broker.capital_summary() == {
        'initial_capital': D('100'), 'net_contributions': D('1000'), 'net_pnl': D('10'),
        'total_return': D('.10'), 'daily_return': D('.10'), 'daily_pnl': D('10'),
        'return_index': D('1.10'), 'capital_revision': 1,
    }
    broker.cash = D('1111')
    summary = broker.capital_summary()
    assert summary['total_return'] == D('.21')
    assert summary['net_pnl'] == D('111')
    assert summary['daily_pnl'] == D('111')
    assert serialize(broker.get_account())['total_return'] == str(summary['total_return'])


def test_market_fills_fees_and_marks_remain_part_of_return_after_deposit():
    broker = PaperBroker()
    broker.apply_capital_flow('deposit', '900', NOW)
    order = broker.submit_order(OrderIntent('buy', 'AAPL', 'buy', NOW, D('100'),
                                           amount=D('20'), stop_price=D('95')))
    stamp = NOW + timedelta(seconds=1)
    fills = broker.process_quote(Quote('AAPL', stamp, stamp, 99.9, 100, 100, 100))
    assert fills and order.fee > 0
    state = broker.to_state()
    summary = broker.capital_summary()
    assert summary['net_pnl'] == broker.equity - D('1000')
    assert summary['total_return'] == broker.equity / D('1000') - 1
    assert summary['net_pnl'] < 0
    assert PaperBroker.from_state(state).capital_summary() == summary


def test_withdrawn_profit_can_make_net_contributions_negative_without_resetting_return():
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('200')
    broker.apply_capital_flow('profit-withdrawal', '-150', NOW)
    assert broker.cash == 50
    assert broker.capital_summary()['net_contributions'] == -50
    assert broker.capital_summary()['net_pnl'] == 100
    assert broker.capital_summary()['total_return'] == 1
    broker.cash = D('55')
    assert broker.capital_summary()['total_return'] == D('1.2')
    assert PaperBroker.from_state(broker.to_state()).capital_summary()['net_pnl'] == 105


def test_cash_flow_history_changes_snapshot_version_and_cannot_be_silently_dropped():
    broker = PaperBroker()
    assert broker.to_state()['version'] == 2
    broker.apply_capital_flow('deposit', '1', NOW)
    state = broker.to_state()
    assert state['version'] == 3
    assert capital_summary_from_state(state) == broker.capital_summary()
    missing = deepcopy(state)
    del missing['capital']
    with pytest.raises(ValueError, match='누락'):
        PaperBroker.from_state(missing)
    with pytest.raises(ValueError, match='누락'):
        capital_summary_from_state(missing)
    missing['version'] = 2
    with pytest.raises(ValueError, match='누락'):
        capital_summary_from_state(missing)
    with pytest.raises(ValueError, match='누락'):
        PaperBroker.from_state(missing)
    downgraded = deepcopy(state)
    downgraded['version'] = 2
    with pytest.raises(ValueError, match='버전 3'):
        PaperBroker.from_state(downgraded)


def test_legacy_summary_uses_original_principal_and_saved_daily_equity():
    state = {'settings': {'initial_cash': '100'}, 'equity': '121', 'day_start_equity': '110'}
    summary = capital_summary_from_state(state)
    assert summary['net_pnl'] == 21
    assert summary['total_return'] == D('.21')
    assert summary['daily_return'] == D('.1')
    assert summary['daily_pnl'] == 11
    assert summary['capital_revision'] == 0


def test_compact_external_receipts_stay_constant_size_and_restore_all_aggregates():
    ledger = CapitalLedger('100')
    ledger.prune_receipts(keep=1)
    receipts = {}
    for number in range(600):
        receipt = ledger.apply(f'flow-{number}', '1', NOW + timedelta(seconds=number),
                               equity=D(100 + number), history_verified=True)
        receipts[receipt['event_id']] = receipt
    state = ledger.to_state()
    assert len(state['events']) == 1
    assert len(json.dumps(state)) < 1500
    assert state['capital_revision'] == 600
    assert state['net_contributions'] == '700'
    restored = CapitalLedger.from_state(state, initial_capital='100', day_start_equity='100')
    assert restored.to_state() == state
    assert restored.summary('700', '100')['net_pnl'] == 0
    assert restored.receipt('flow-0') is None
    assert receipts['flow-0']['capital_revision'] == 1
    with pytest.raises(ValueError, match='영구'):
        restored.apply('unverified', '1', NOW + timedelta(seconds=601), equity='700')


@pytest.mark.parametrize('field,value', [
    ('net_contributions', '999'), ('reference_equity', '999'), ('linked_index', '2'),
    ('deposits', '999'), ('withdrawals', '-1'), ('capital_revision', True),
])
@pytest.mark.parametrize('external', [False, True])
def test_restore_rejects_corrupt_receipt_aggregates(field, value, external):
    ledger = CapitalLedger('100')
    ledger.apply('deposit', '900', NOW, equity='110')
    if external:
        ledger.prune_receipts(keep=1)
    state = ledger.to_state()
    state[field] = value
    with pytest.raises(ValueError):
        CapitalLedger.from_state(state, initial_capital='100', day_start_equity='100')


def test_paper_receipt_bound_fails_without_losing_old_ids(monkeypatch):
    monkeypatch.setattr('sessionquant.portfolio.capital.MAX_CAPITAL_FLOWS', 2)
    ledger = CapitalLedger('100')
    original = ledger.apply('one', '1', NOW, equity='100')
    ledger.apply('two', '1', NOW, equity='101')
    state = ledger.to_state()
    with pytest.raises(ValueError, match='한도'):
        ledger.apply('three', '1', NOW, equity='102')
    assert ledger.to_state() == state
    assert ledger.apply('one', '1', NOW, equity='102') == original


@pytest.mark.parametrize('amount', ['0', '0.001', 'NaN', 'Infinity', True, '999999999999999999999999999.99'])
def test_invalid_flow_does_not_change_cash_state_or_daily_risk(amount):
    broker = PaperBroker()
    broker.roll_session(NOW)
    state = broker.to_state()
    with pytest.raises(ValueError):
        broker.apply_capital_flow('invalid', amount, NOW + timedelta(days=1))
    assert broker.to_state() == state


def test_new_session_resets_only_daily_return_and_preserves_lifetime_performance():
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('110')
    broker.apply_capital_flow('deposit', '900', NOW)
    broker.roll_session(NOW + timedelta(days=1))
    assert broker.capital_summary()['daily_return'] == 0
    assert broker.capital_summary()['daily_pnl'] == 0
    assert broker.capital_summary()['total_return'] == D('.1')
    broker.cash = D('999.9')
    assert broker.capital_summary()['daily_return'] == D('-.01')
    assert broker.capital_summary()['daily_pnl'] == D('-10.1')


@pytest.mark.parametrize('flows', [1, 1000])
def test_exact_daily_loss_limit_survives_linked_decimal_rounding(flows):
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('101')
    for number in range(flows):
        broker.apply_capital_flow(f'deposit-{number}', '1', NOW)
    broker.cash = D('111')
    broker.roll_session(NOW + timedelta(days=1))
    broker.cash = D('108.7800000001')
    assert not broker.check_daily_loss(NOW + timedelta(days=1))
    broker.cash = D('108.78')
    assert broker.check_daily_loss(NOW + timedelta(days=1))


def test_conflicting_flat_capital_revision_is_rejected_on_restore():
    broker = PaperBroker()
    broker.apply_capital_flow('deposit', '1', NOW)
    state = broker.to_state()
    state['capital_revision'] = 2
    with pytest.raises(ValueError, match='순번'):
        PaperBroker.from_state(state)
    with pytest.raises(ValueError, match='순번'):
        capital_summary_from_state(state)


def test_compact_initial_state_cannot_claim_unrecorded_capital_movements():
    ledger = CapitalLedger('100')
    ledger.prune_receipts()
    state = ledger.to_state()
    state['deposits'] = '1'
    state['withdrawals'] = '1'
    with pytest.raises(ValueError, match='최초'):
        CapitalLedger.from_state(state, initial_capital='100', day_start_equity='100')
