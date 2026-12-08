"""입출금 반영안의 초기 기준·중복 수량·취소·조회 공백을 실제 계좌 없이 검사한다."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from sessionquant.live.capital_sync_state import plan, scan_window
from sessionquant.live.capital_transactions import CashMovement


NOW = datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc)


def movement(label='deposit', *, amount='900', now=NOW, settlement=None, kind='DEPOSIT',
             currency='USD', classification='capital', reason='VERIFIED_CASH'):
    return CashMovement(sha256(label.encode()).hexdigest(), settlement or now.date(), now, kind,
                        currency, Decimal(amount) if amount is not None else None, classification, reason)


def accepted(rows=(), *, now=NOW, account=7, revision=0):
    result = plan(None, tuple(rows), account_seq=account, now=now, capital_revision=revision)
    assert result.status == 'BASELINE' and result.flows == ()
    return result.state


def check(state, rows=(), *, now=None, account=7, revision=None):
    return plan(state, tuple(rows), account_seq=account, now=now or NOW + timedelta(minutes=1),
                capital_revision=state['capital_revision'] if revision is None else revision)


def test_first_snapshot_consumes_history_without_allocating_existing_account_money():
    rows = [movement('old', now=NOW-timedelta(days=1)),
            movement('old-income', now=NOW-timedelta(hours=1), amount=None,
                     kind='DIVIDEND', classification='review', reason='INVESTMENT_CASH_FLOW')]
    result = plan(None, tuple(rows), account_seq=7, now=NOW, capital_revision=8)
    assert result.status == 'BASELINE' and not result.flows
    assert result.state['capital_revision'] == 8
    assert result.state['baseline_at'] == NOW.isoformat()
    assert len(result.state['entries']) == 2
    assert json.loads(json.dumps(result.state)) == result.state


def test_unchanged_snapshot_keeps_exact_state_without_a_tick_timestamp_write():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row])
    before = deepcopy(state)
    result = check(state, [row], now=NOW+timedelta(hours=1))
    assert result.status == 'UNCHANGED' and result.state is state and not result.flows
    assert state == before


@pytest.mark.parametrize(('kind', 'amount'), [('DEPOSIT', '900'), ('WITHDRAWAL', '-10.01'),
                                           ('EXCHANGE_IN', '12.34'), ('EXCHANGE_OUT', '-12.34')])
def test_normal_usd_cash_and_fx_use_signed_exact_amount(kind, amount):
    state = accepted()
    row = movement(kind=kind, amount=amount, now=NOW+timedelta(seconds=1))
    result = check(state, [row])
    assert result.status == 'READY' and result.reason == 'NEW_CAPITAL_MOVEMENTS'
    assert len(result.flows) == 1
    flow = result.flows[0]
    assert (flow.amount, flow.source_time, flow.source_kind) == (Decimal(amount), row.occurred_at, kind)
    assert result.state['capital_revision'] == 1
    assert state['capital_revision'] == 0 and state['entries'] == []
    assert len(flow.id) <= 200


def test_identical_transactions_preserve_multiplicity_and_crash_retry_ids():
    state = accepted()
    row = movement(now=NOW+timedelta(seconds=1))
    result = check(state, [row, row])
    retry = check(state, [row, row], now=NOW+timedelta(minutes=2))
    assert len(result.flows) == 2 and sum(x.amount for x in result.flows) == 1800
    assert result.flows == retry.flows
    assert len({flow.id for flow in result.flows}) == 2
    assert result.state['entries'][0]['count'] == 2
    assert result.state['capital_revision'] == 2
    committed = check(result.state, [row, row])
    assert committed.status == 'UNCHANGED' and not committed.flows


def test_another_identical_row_after_acceptance_only_adds_next_occurrence():
    row = movement(now=NOW+timedelta(seconds=1))
    first = check(accepted(), [row])
    second = check(first.state, [row, row])
    assert len(second.flows) == 1
    assert second.flows[0].id.endswith('-2')
    assert second.flows[0].id != first.flows[0].id
    assert second.state['capital_revision'] == 2


def test_same_fingerprint_in_another_account_gets_a_distinct_receipt_id():
    row = movement(now=NOW+timedelta(seconds=1))
    a = check(accepted(account=7), [row], account=7)
    b = check(accepted(account=8), [row], account=8)
    assert a.flows[0].id != b.flows[0].id


def test_history_order_changes_do_not_create_flows_or_state_writes():
    rows = [movement('a', now=NOW-timedelta(hours=1)), movement('b', now=NOW-timedelta(hours=2))]
    state = accepted(rows)
    assert check(state, rows[::-1]).status == 'UNCHANGED'


@pytest.mark.parametrize('remaining', [0, 1])
def test_disappearance_or_decreased_multiplicity_requires_review(remaining):
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row, row])
    result = check(state, [row] * remaining)
    assert result.status == 'REVIEW' and result.reason == 'ACCEPTED_MOVEMENT_DISAPPEARED'
    assert result.state is state and not result.flows


def test_original_removed_by_cancellation_never_becomes_a_new_negative_deposit():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row])
    cancelled = movement('cancelled', now=NOW+timedelta(seconds=1), amount=None,
                         classification='review', reason='CANCELLATION')
    result = check(state, [cancelled])
    assert result.status == 'REVIEW' and result.reason == 'ACCEPTED_MOVEMENT_DISAPPEARED'
    assert result.state is state and not result.flows


@pytest.mark.parametrize('reason', ['CANCELLATION', 'INVESTMENT_CASH_FLOW', 'NON_CASH_ASSET',
                                   'CASH_FEES_OR_TAX', 'UNSUPPORTED_CURRENCY'])
def test_new_ambiguous_movement_blocks_entire_batch_without_advancing_state(reason):
    state = accepted()
    good = movement(now=NOW+timedelta(seconds=1))
    unknown = movement('unknown', now=NOW+timedelta(seconds=2), amount=None,
                       classification='review', reason=reason)
    result = check(state, [good, unknown])
    assert result.status == 'REVIEW' and result.reason == 'MOVEMENT_REQUIRES_REVIEW'
    assert result.state is state and not result.flows


def test_modified_old_fingerprint_or_metadata_requires_review():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row])
    changed = replace(row, amount=Decimal('901'))
    result = check(state, [changed])
    assert result.reason == 'ACCEPTED_MOVEMENT_CHANGED' and result.status == 'REVIEW'
    replacement = replace(changed, fingerprint='b' * 64)
    assert check(state, [replacement]).reason == 'ACCEPTED_MOVEMENT_DISAPPEARED'


def test_conflicting_same_fingerprint_in_one_snapshot_is_rejected():
    row = movement(now=NOW+timedelta(seconds=1))
    result = check(accepted(), [row, replace(row, amount=Decimal('901'))])
    assert result.status == 'REVIEW' and result.reason == 'INVALID_SNAPSHOT'


def test_krw_history_advances_counts_but_never_usd_principal():
    state = accepted()
    row = movement('krw', amount=None, currency='KRW', classification='ignored',
                   reason='KRW_OUTSIDE_STRATEGY', now=NOW+timedelta(seconds=1))
    result = check(state, [row, row])
    assert result.status == 'READY' and not result.flows
    assert result.state['capital_revision'] == 0
    assert result.state['entries'][0]['count'] == 2
    assert check(result.state, [row, row]).status == 'UNCHANGED'


@pytest.mark.parametrize('classification', ['capital', 'ignored'])
def test_late_arrival_older_than_cash_baseline_is_not_silently_added(classification):
    state = accepted()
    row = movement(now=NOW-timedelta(seconds=1), classification=classification,
                   amount='900' if classification == 'capital' else None)
    result = check(state, [row])
    assert result.status == 'REVIEW' and result.reason == 'LATE_BASELINE_MOVEMENT'
    assert result.state is state and not result.flows


def test_new_duplicate_of_historical_baseline_is_ambiguous_and_reviewed():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row])
    assert check(state, [row, row]).reason == 'LATE_BASELINE_MOVEMENT'


def test_settlement_dates_define_kst_window_and_rollover():
    before = datetime(2026, 12, 8, 14, 59, tzinfo=timezone.utc)
    after = before + timedelta(minutes=2)
    state = accepted(now=before)
    window = scan_window(state, after)
    assert (window.from_date, window.to_date) == (date(2026, 12, 3), date(2026, 12, 9))
    # UTC로는 아직 8일이지만 공급자의 KST 결제일은 9일이다.
    row = movement(now=after, settlement=date(2026, 12, 9))
    result = check(state, [row], now=after)
    assert result.status == 'READY' and len(result.flows) == 1
    assert result.state['covered_through'] == '2026-12-09'


def test_date_rollover_trims_only_expired_entries_without_calling_them_disappeared():
    oldest = movement('oldest', now=NOW-timedelta(days=6))
    retained = movement('retained', now=NOW-timedelta(days=5))
    state = accepted([oldest, retained])
    result = check(state, [retained], now=NOW+timedelta(days=1))
    assert result.status == 'READY' and not result.flows
    assert result.state['covered_from'] == '2026-12-03'
    assert [x['fingerprint'] for x in result.state['entries']] == [retained.fingerprint]
    missing = check(state, [], now=NOW+timedelta(days=1))
    assert missing.reason == 'ACCEPTED_MOVEMENT_DISAPPEARED'


def test_gap_fetch_starts_on_last_covered_day_instead_of_discarding_unseen_days():
    state = accepted()
    later = NOW+timedelta(days=20)
    window = scan_window(state, later)
    assert (window.from_date, window.to_date) == (date(2026, 12, 8), date(2026, 12, 28))
    old_in_gap = movement('gap-deposit', now=NOW+timedelta(days=2))
    result = check(state, [old_in_gap], now=later)
    assert result.status == 'READY' and result.flows[0].amount == 900
    assert result.state['covered_from'] == '2026-12-22'
    assert result.state['entries'] == []
    assert check(result.state, [], now=later).status == 'UNCHANGED'


def test_last_covered_day_is_revisited_for_later_same_day_transactions():
    state = accepted()
    later = NOW+timedelta(days=10)
    row = movement(now=NOW+timedelta(seconds=1))
    assert scan_window(state, later).from_date == NOW.date()
    assert len(check(state, [row], now=later).flows) == 1


def test_maximum_31_day_range_is_allowed_but_larger_gap_never_rebaselines():
    state = accepted()
    assert scan_window(state, NOW+timedelta(days=30)).status == 'READY'
    window = scan_window(state, NOW+timedelta(days=31))
    assert window.status == 'REVIEW' and window.reason == 'COVERAGE_GAP'
    assert window.from_date is None and window.to_date is None
    result = check(state, [], now=NOW+timedelta(days=31))
    assert result.status == 'REVIEW' and result.state is state


def test_manual_revision_or_account_change_cannot_rebase_automatically():
    state = accepted()
    assert check(state, revision=1).reason == 'CAPITAL_REVISION_CHANGED'
    assert check(state, account=8).reason == 'ACCOUNT_CHANGED'
    assert check(state, account=True).reason == 'INVALID_CONTEXT'


@pytest.mark.parametrize(('key', 'value'), [
    ('version', 2), ('version', True), ('account_seq', True), ('account_seq', 0),
    ('capital_revision', -1), ('capital_revision', '0'), ('baseline_at', '2026-12-08T00:00:00'),
    ('covered_from', '2026-12-08'), ('covered_through', '2026-12-09'), ('entries', {}),
])
def test_invalid_existing_state_fails_closed(key, value):
    state = accepted()
    state[key] = value
    result = plan(state, (), account_seq=7, now=NOW, capital_revision=0)
    assert result.status == 'REVIEW' and result.reason == 'INVALID_STATE_OR_TIME'
    assert result.state is state and not result.flows


def test_invalid_state_never_falls_back_to_first_baseline():
    for state in ({}, [], 'corrupt'):
        result = plan(state, (), account_seq=7, now=NOW, capital_revision=0)
        assert result.status == 'REVIEW' and result.state is state
    state = accepted()
    assert check(state, now=NOW-timedelta(seconds=1)).status == 'REVIEW'


def test_corrupt_accepted_duplicate_or_count_is_rejected():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row])
    state['entries'].append(deepcopy(state['entries'][0]))
    assert scan_window(state, NOW).status == 'REVIEW'
    state['entries'].pop()
    state['entries'][0]['count'] = True
    assert scan_window(state, NOW).status == 'REVIEW'


@pytest.mark.parametrize('amount', ['0', '1.001', 'NaN', 'Infinity'])
def test_nonfinite_zero_or_fractional_cent_capital_fails_closed(amount):
    row = movement(amount=amount, now=NOW+timedelta(seconds=1))
    assert check(accepted(), [row]).reason == 'INVALID_SNAPSHOT'


def test_bounded_history_counts_duplicates_towards_500_row_limit():
    row = movement(now=NOW-timedelta(hours=1))
    state = accepted([row] * 500)
    assert state['entries'][0]['count'] == 500
    result = plan(None, tuple([row] * 501), account_seq=7, now=NOW, capital_revision=0)
    assert result.status == 'REVIEW' and result.reason == 'INVALID_SNAPSHOT'


def test_movement_outside_requested_dates_or_future_time_is_not_accepted():
    state = accepted()
    too_old = movement(now=NOW-timedelta(days=7))
    future = movement(now=NOW+timedelta(days=1))
    assert check(state, [too_old]).reason == 'INVALID_SNAPSHOT'
    assert check(state, [future]).reason == 'INVALID_SNAPSHOT'


def test_plan_is_independent_of_response_order_and_never_mutates_input():
    state = accepted()
    before = deepcopy(state)
    rows = [movement('a', now=NOW+timedelta(seconds=1)),
            movement('b', amount='-1.23', kind='WITHDRAWAL', now=NOW+timedelta(seconds=2))]
    a, b = check(state, rows), check(state, rows[::-1])
    assert a == b and state == before
