"""공개 차트도 검증 가능한 전 거래일 종가와 같은 가격의 등락률을 사용한다."""
from datetime import timedelta

import pytest

from test_live_public_data import public_db, NOW
from sessionquant.database.repository import Repository
from sessionquant.dashboard import live_public_data as public


@pytest.mark.parametrize('days,previous,expected', [(1, '600', 600.0), (2, '600', None),
                                                    (-1, '600', None), (1, '0', None)])
def test_public_benchmark_previous_close_requires_the_previous_trading_day(public_db, days, previous, expected):
    repo = Repository(public_db, backend='sqlite', initialize=False)
    repo.set_control('market_reference_view_v1', {'items': {'SPY': {
        'previous_close': previous, 'previous_close_at': (NOW-timedelta(days=days)).isoformat(),
        'raw': 'PRIVATE_REFERENCE_RAW'}}})
    repo.close()
    data = public.load_public_data(public_db)
    assert data['status'] == 'READY'
    spy = data['benchmarks'][0]
    assert spy['reference'] == expected
    assert spy['change_pct'] == (pytest.approx((601.25/600-1)*100) if expected else None)
    assert 'PRIVATE_REFERENCE_RAW' not in str(data)
