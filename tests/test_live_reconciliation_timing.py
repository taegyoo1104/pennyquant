"""서로 다른 계좌 조회 사이의 정상 체결과 실제 외부 보유를 구분한다."""
from decimal import Decimal

import pytest

from test_live_strategy_execution import live_setup, submit_buy

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize('other_blocker', [None, 'unknown_order', 'external_open_order',
                                         'cancel_confirmation_rejected'])
async def test_later_complete_reconciliation_clears_only_temporary_holdings_mismatch(live_setup, other_blocker):
    env = live_setup
    await submit_buy(env)
    original = env.market.holdings
    first = True

    async def holdings_after_fill():
        nonlocal first
        if first:
            first = False
            # 이번 주문 상세는 아직 0주였지만 보유 조회 직전에 실제 1주 체결됐다.
            env.market.fill('broker-1', qty='1')
        return await original()

    env.market.holdings = holdings_after_fill
    await env.worker.poll_once()
    assert 'holdings_mismatch' in env.transport.state['halt_reasons']
    assert not env.transport.reconciled and not env.portfolio.ready
    assert not env.portfolio.positions
    if other_blocker:
        env.transport._block(other_blocker)
        env.transport._save()
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == Decimal('1')
    assert 'holdings_mismatch' not in env.transport.state['halt_reasons']
    assert env.transport.reconciled is (other_blocker is None)
    assert env.portfolio.ready is (other_blocker is None)
    assert env.transport.state['halt_reasons'] == ([other_blocker] if other_blocker else [])
    assert len(env.market.posts) == 1


async def test_actual_external_holding_stays_blocked_on_later_polls(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.external_positions['MSFT'] = '1'
    for _ in range(3):
        await env.worker.poll_once()
        assert 'holdings_mismatch' in env.transport.state['halt_reasons']
        assert not env.transport.reconciled and not env.portfolio.ready
    assert 'MSFT' not in env.portfolio.positions
    assert len(env.market.posts) == 1
