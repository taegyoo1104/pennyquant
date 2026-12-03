"""공식 계좌 수수료의 단위·적용 날짜와 조회 실패 시 보류를 검사한다."""
import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.live.commissions import commission_day, commission_estimate, load_commission_estimate


NOW = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)


def record(rate='0.001', *, start=None, end=None, country='US'):
    return {'marketCountry': country, 'commissionRate': rate, 'startDate': start, 'endDate': end}


def test_decimal_ratio_is_not_percent_and_overlapping_rates_are_conservative():
    rows = [record('0.00015', country='KR'), record('0.001'), record('0.0025')]
    assert commission_estimate(rows, NOW) == Decimal('0.0025')
    assert commission_estimate([record('0.00015')], NOW) == Decimal('0.00015')


def test_explicit_zero_is_valid_but_missing_rate_does_not_mean_zero():
    assert commission_estimate([record('0')], NOW) == Decimal(0)
    assert commission_estimate([{'marketCountry': 'US', 'commissionRate': '0.001'}], NOW) == Decimal('0.001')
    with pytest.raises(CapabilityUnavailable):
        commission_estimate([{'marketCountry': 'US', 'startDate': None, 'endDate': None}], NOW)


def test_period_uses_kst_and_includes_both_boundary_dates():
    assert commission_day(NOW) == date(2026, 12, 4)
    assert commission_estimate([record(start='2026-12-04', end='2026-12-04')], NOW) == Decimal('0.001')
    for row in (record(end='2026-12-03'), record(start='2026-12-05')):
        with pytest.raises(CapabilityUnavailable):
            commission_estimate([row], NOW)


@pytest.mark.parametrize('rows', [[], {}, [None], [record(country='KR')],
                                [record(start='2026-12-05', end='2026-12-04')],
                                [record(start='20261204')], [record(end='2026-02-30')]])
def test_absent_or_ambiguous_applicable_period_blocks_entry(rows):
    with pytest.raises(CapabilityUnavailable):
        commission_estimate(rows, NOW)


@pytest.mark.parametrize('rate', [None, True, 0.001, '', 'NaN', 'sNaN', 'Infinity', '-0.1', '1', '100', 'bad'])
def test_invalid_active_rate_is_rejected_even_with_another_valid_rate(rate):
    with pytest.raises(CapabilityUnavailable):
        commission_estimate([record(), record(rate)], NOW)


def test_timezone_missing_is_rejected():
    with pytest.raises(CapabilityUnavailable):
        commission_estimate([record()], NOW.replace(tzinfo=None))


def test_loader_is_account_readonly_and_propagates_unknown_as_blocker():
    class Market:
        calls = []

        async def _get(self, path, **kwargs):
            self.calls.append((path, kwargs))
            return [record('0.0025')]

    market = Market()
    assert asyncio.run(load_commission_estimate(market, NOW)) == Decimal('0.0025')
    assert market.calls == [('/api/v1/commissions', {'account': True})]

    class OfflineMarket:
        async def _get(self, path, **kwargs):
            raise TimeoutError('private response detail')

    with pytest.raises(CapabilityUnavailable, match='신규 매수') as failure:
        asyncio.run(load_commission_estimate(OfflineMarket(), NOW))
    assert 'private response detail' not in str(failure.value)
