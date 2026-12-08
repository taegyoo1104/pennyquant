"""거래내역의 중복·취소·페이지 변경을 원금으로 잘못 반영하지 않는지 검증한다."""
import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from sessionquant.collectors.common import CapabilityUnavailable, DataQualityError
from sessionquant.collectors.toss_market import TossMarketClient
from sessionquant.live import capital_transactions as capital


DAY = date(2026, 12, 4)
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)


def transaction(**changes):
    row = dict(transactionType='DEPOSIT', marketCountry='US', currency='USD', symbol=None,
               assetClass=None, isinCode=None, quantity=None, filledPrice=None, amount='900.00',
               commission='0', tax='0', netAmount='900.00', exchangeRate=None,
               settlementDate='2026-12-04', settled=True,
               transactionTime='2026-12-04T18:00:00+09:00', isCancellation=False)
    row.update(changes)
    return row


def page(rows=(), *, cursor=None, more=False):
    return {'transactions': list(rows), 'nextCursor': cursor, 'hasNext': more}


class Pages:
    account_seq = 7

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    async def transactions_page(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


@pytest.mark.parametrize('kind,expected', [('DEPOSIT', '899.99'), ('WITHDRAWAL', '-899.99'),
                                         ('EXCHANGE_IN', '899.99'), ('EXCHANGE_OUT', '-899.99')])
def test_cash_direction_uses_settled_net_amount(kind, expected):
    movement = capital.parse_cash_movement(transaction(transactionType=kind, netAmount='899.99'), received_at=NOW)
    assert movement.classification == 'capital'
    assert movement.amount == Decimal(expected)
    assert movement.settlement_date == DAY
    assert movement.occurred_at == datetime(2026, 12, 4, 9, tzinfo=timezone.utc)
    assert len(movement.fingerprint) == 64


def test_fx_krw_leg_is_not_converted_or_added_to_usd_principal():
    usd = capital.parse_cash_movement(transaction(transactionType='EXCHANGE_IN', exchangeRate='1450.00'))
    krw = capital.parse_cash_movement(transaction(transactionType='EXCHANGE_OUT', currency='KRW',
                                                 marketCountry='KR', netAmount='1305000', amount='1305000'))
    assert usd.amount == Decimal('900')
    assert krw.classification == 'ignored' and krw.amount is None


@pytest.mark.parametrize('changes,reason', [
    ({'isCancellation': True}, 'CANCELLATION'),
    ({'transactionType': 'DIVIDEND'}, 'INVESTMENT_CASH_FLOW'),
    ({'transactionType': 'INTEREST'}, 'INVESTMENT_CASH_FLOW'),
    ({'transactionType': 'FEE'}, 'INVESTMENT_CASH_FLOW'),
    ({'transactionType': 'SECURITIES_TRANSFER_IN'}, 'SECURITIES_TRANSFER'),
    ({'transactionType': 'SECURITIES_TRANSFER_OUT'}, 'SECURITIES_TRANSFER'),
    ({'transactionType': 'FUTURE_NEW_TYPE'}, 'UNKNOWN_TRANSACTION_TYPE'),
    ({'assetClass': 'BOND'}, 'NON_CASH_ASSET'),
    ({'transactionType': 'WITHDRAWAL', 'isinCode': 'US_TEST_BOND'}, 'NON_CASH_ASSET'),
    ({'symbol': 'AAPL'}, 'NON_CASH_ASSET'),
    ({'quantity': '0'}, 'NON_CASH_ASSET'),
    ({'filledPrice': '0'}, 'NON_CASH_ASSET'),
    ({'commission': '0.01'}, 'CASH_FEES_OR_TAX'),
    ({'tax': '0.01'}, 'CASH_FEES_OR_TAX'),
    ({'netAmount': '0'}, 'NON_CENT_AMOUNT'),
    ({'netAmount': '900.001'}, 'NON_CENT_AMOUNT'),
    ({'currency': 'EUR', 'marketCountry': 'DE'}, 'UNSUPPORTED_CURRENCY'),
])
def test_nonprincipal_or_ambiguous_rows_require_review(changes, reason):
    movement = capital.parse_cash_movement(transaction(**changes), received_at=NOW)
    assert (movement.classification, movement.reason, movement.amount) == ('review', reason, None)


@pytest.mark.parametrize('changes', [
    {'commission': None}, {'tax': True}, {'netAmount': 900}, {'netAmount': 900.0},
    {'netAmount': 'NaN'}, {'netAmount': 'Infinity'}, {'netAmount': '-1'}, {'netAmount': '1e2'},
    {'netAmount': None}, {'amount': None}, {'netAmount': '1' * 31},
    {'settled': False}, {'settled': 1}, {'isCancellation': 0},
    {'transactionTime': None}, {'transactionTime': '2026-12-04T09:00:00'},
    {'transactionTime': '2026-12-06T09:00:00+09:00'},
    {'settlementDate': '20261204'}, {'settlementDate': None},
    {'marketCountry': 'KR'}, {'symbol': ''}, {'assetClass': []}, {'transactionType': ''},
])
def test_malformed_rows_are_never_partially_used(changes):
    with pytest.raises(DataQualityError):
        capital.parse_cash_movement(transaction(**changes), received_at=NOW)


@pytest.mark.parametrize('field', list(transaction()))
def test_every_required_contract_field_is_checked(field):
    row = transaction()
    del row[field]
    with pytest.raises(DataQualityError):
        capital.parse_cash_movement(row, received_at=NOW)


def test_fingerprint_normalizes_numeric_and_timezone_representations():
    first = capital.parse_cash_movement(transaction(), received_at=NOW)
    equivalent = capital.parse_cash_movement(transaction(amount='0900.0', netAmount='900.000',
        commission='0.00', tax='00', transactionTime='2026-12-04T09:00:00Z'), received_at=NOW)
    changed = capital.parse_cash_movement(transaction(exchangeRate='1450'), received_at=NOW)
    assert first == equivalent
    assert first.fingerprint != changed.fingerprint


def test_decimal_contract_precision_does_not_round_large_withdrawal():
    amount = '123456789012345678901234567.12'
    movement = capital.parse_cash_movement(transaction(transactionType='WITHDRAWAL', amount=amount,
                                                        netAmount=amount), received_at=NOW)
    assert str(movement.amount) == '-' + amount


async def test_two_complete_snapshots_keep_identical_duplicate_transactions():
    rows = [transaction(), transaction(), transaction(transactionType='WITHDRAWAL', netAmount='1.01')]
    market = Pages(page(rows), page(list(reversed(rows))))
    movements = await capital.fetch_cash_snapshot(market, DAY, DAY)
    assert len(movements) == 3
    assert sorted(str(r.amount) for r in movements) == ['-1.01', '900', '900']
    assert len(market.calls) == 2
    assert all(c == {'from_date': DAY, 'to_date': DAY, 'cursor': None, 'limit': 100} for c in market.calls)


async def test_empty_hasnext_page_and_opaque_cursor_are_followed():
    opaque = 'opaque+/=& cursor'
    market = Pages(page(cursor=opaque, more=True), page([transaction()]),
                   page(cursor=opaque, more=True), page([transaction()]))
    assert len(await capital.fetch_cash_snapshot(market, DAY, DAY)) == 1
    assert [c['cursor'] for c in market.calls] == [None, opaque, None, opaque]


async def test_full_bounded_500_row_snapshot_can_complete():
    pages = [page([transaction()] * 100, cursor=f'c{i}' if i < 4 else None, more=i < 4) for i in range(5)]
    market = Pages(*pages, *deepcopy(pages))
    assert len(await capital.fetch_cash_snapshot(market, DAY, DAY)) == 500
    assert len(market.calls) == 10


async def test_incomplete_fifth_page_never_returns_partial_result():
    market = Pages(*(page([transaction()], cursor=f'c{i}', more=True) for i in range(5)))
    with pytest.raises(CapabilityUnavailable):
        await capital.fetch_cash_snapshot(market, DAY, DAY)
    assert len(market.calls) == 5


@pytest.mark.parametrize('bad', [None, {}, {'transactions': []}, page([transaction()] * 101),
    {'transactions': (), 'hasNext': False, 'nextCursor': None},
    {'transactions': [], 'hasNext': 'false', 'nextCursor': None},
    page(more=True), page(cursor='', more=True), page(cursor='stale', more=False)])
async def test_bad_page_contract_blocks_snapshot(bad):
    with pytest.raises(DataQualityError):
        await capital.fetch_cash_snapshot(Pages(bad), DAY, DAY)


async def test_cursor_loop_is_not_retried_or_interpreted():
    market = Pages(page(cursor='a', more=True), page(cursor='b', more=True), page(cursor='a', more=True))
    with pytest.raises(DataQualityError):
        await capital.fetch_cash_snapshot(market, DAY, DAY)
    assert len(market.calls) == 3


@pytest.mark.parametrize('second', [[], [transaction(), transaction()], [transaction(netAmount='900.01')]])
async def test_changed_snapshot_including_duplicate_multiplicity_is_rejected(second):
    with pytest.raises(DataQualityError):
        await capital.fetch_cash_snapshot(Pages(page([transaction()]), page(second)), DAY, DAY)


async def test_account_identity_must_remain_fixed_through_requests():
    class Changed(Pages):
        async def transactions_page(self, **kwargs):
            self.account_seq = 8
            return page()
    with pytest.raises(DataQualityError):
        await capital.fetch_cash_snapshot(Changed(), DAY, DAY)
    missing = Pages()
    missing.account_seq = None
    with pytest.raises(CapabilityUnavailable):
        await capital.fetch_cash_snapshot(missing, DAY, DAY)


async def test_result_must_match_inclusive_settlement_date_range():
    market = Pages(page([transaction(settlementDate='2026-12-03')]))
    with pytest.raises(DataQualityError):
        await capital.fetch_cash_snapshot(market, DAY, DAY)


async def test_snapshot_timeout_is_bounded_without_partial_results(monkeypatch):
    class Slow(Pages):
        async def transactions_page(self, **kwargs):
            await asyncio.sleep(1)
    monkeypatch.setattr(capital, 'MAX_SECONDS', .01)
    with pytest.raises(CapabilityUnavailable):
        await capital.fetch_cash_snapshot(Slow(), DAY, DAY)


async def test_transactions_use_existing_auth_account_and_get_only():
    requests = []
    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'result': page([transaction()])})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        market = TossMarketClient(account_seq=7, client=http)
        market._token = 'fixture-secret'
        market._token_deadline = float('inf')
        market.transaction_limiter.interval = 0
        await market.transactions_page(from_date=DAY, to_date=DAY, cursor='opaque+/=& cursor')
        assert market.read_observations == {}
    request, = requests
    assert request.method == 'GET'
    assert request.url.path == '/api/v1/transactions'
    assert request.url.params == httpx.QueryParams({'transactionTypes': ','.join(capital.TRANSACTION_TYPES),
        'from': '2026-12-04', 'to': '2026-12-04', 'limit': 100, 'cursor': 'opaque+/=& cursor'})
    assert request.headers['authorization'] == 'Bearer fixture-secret'
    assert request.headers['x-tossinvest-account'] == '7'


async def test_http400_cursor_error_is_not_advanced_and_details_are_redacted():
    requests = []
    async def handler(request):
        requests.append(request)
        return httpx.Response(400, json={'error': 'SECRET_ACCOUNT_AND_TOKEN'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        market = TossMarketClient(account_seq=7, client=http)
        market._token = 'fixture-secret'
        market._token_deadline = float('inf')
        market.transaction_limiter.interval = 0
        with pytest.raises(CapabilityUnavailable) as failure:
            await capital.fetch_cash_snapshot(market, DAY, DAY)
    assert len(requests) == 1
    assert 'SECRET' not in str(failure.value) and 'fixture' not in str(failure.value)


@pytest.mark.parametrize('changes', [{'from_date': NOW}, {'from_date': date(2026, 12, 5)},
                                   {'limit': True}, {'limit': 101}, {'cursor': ''}])
async def test_invalid_request_does_not_reach_broker(changes):
    async def handler(request):
        pytest.fail('잘못된 조회가 공급자에게 전송됐습니다.')
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        market = TossMarketClient(account_seq=7, client=http)
        arguments = {'from_date': DAY, 'to_date': DAY}
        arguments.update(changes)
        with pytest.raises(ValueError):
            await market.transactions_page(**arguments)
