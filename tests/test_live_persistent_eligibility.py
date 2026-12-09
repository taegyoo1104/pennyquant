"""날짜 대신 명시적 증권사 제한에 따라 자격 재확인을 요구하는지 검사한다."""
from datetime import timedelta

import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.live.broker import FractionalLiveBroker, FractionalRequest
from sessionquant.live import strategy_session
from test_live_rejection_diagnostics import install_response
from test_live_strategy_execution import live_setup, submit_buy, sell, quote, broker_id
from test_live_strategy_session import session_env


@pytest.mark.parametrize('code,scope', [
    ('stock-restricted', 'AAPL'), ('market-not-supported-for-stock', 'AAPL'),
    ('account-restricted', '*'), ('prerequisite-required', '*'),
])
async def test_explicit_restriction_survives_restart_and_only_blocks_affected_buys(live_setup, code, scope):
    env = live_setup
    proof = (env.clock() - timedelta(days=30)).isoformat()
    env.transport.eligibility_checked_at = proof
    await install_response(env, 422, {'error': {'code': code}})
    await submit_buy(env)
    saved = env.repo.get_control('fractional_strategy_v1')
    assert saved['orders'][broker_id('buy-1')]['rejected_at'] == env.clock().isoformat()
    restored = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True,
                                    clock=env.clock, eligibility_checked_at=proof)
    assert restored.eligibility_reconfirmation() == {scope: code}
    with pytest.raises(CapabilityUnavailable, match='자격 재확인'):
        restored.verify_eligibility('AAPL')
    if scope == '*':
        with pytest.raises(CapabilityUnavailable):
            restored.verify_eligibility('MSFT')
    else:
        assert restored.verify_eligibility('MSFT')
    await env.worker.poll_once()
    with pytest.raises(CapabilityUnavailable, match='자격 재확인'):
        await env.transport.submit_order(FractionalRequest('another', 'AAPL', 'BUY', amount='20'),
                                         buy_cap='100', eligibility_verified=True)
    assert len(env.market.posts) == 1
    assert env.transport.entry_blockers == []
    assert env.repo.get_control('live_adapter_status')['eligibility_reconfirmation'] == {scope: code}


@pytest.mark.parametrize('offset,allowed', [(-1, False), (0, False), (1, True), (3, False)])
async def test_only_valid_confirmation_after_rejection_clears_restriction(live_setup, offset, allowed):
    env = live_setup
    await install_response(env, 422, {'error': {'code': 'stock-restricted'}})
    await submit_buy(env)
    rejected_at = env.clock()
    env.current[0] += timedelta(seconds=2)
    proof = (rejected_at + timedelta(seconds=offset)).isoformat()
    restored = FractionalLiveBroker(env.market, env.repo, multi_strategy=True, clock=env.clock,
                                    eligibility_checked_at=proof)
    assert (not restored.eligibility_reconfirmation()) is allowed


@pytest.mark.parametrize('code', [None, 'expired-token', 'insufficient-buying-power',
    'order-hours-closed', 'rate-limit-exceeded', 'order-type-not-allowed', 'unknown'])
async def test_generic_or_unrelated_rejections_do_not_invalidate_confirmation(live_setup, code):
    env = live_setup
    await install_response(env, 422, {'error': {'code': code}})
    await submit_buy(env)
    assert env.transport.eligibility_reconfirmation() == {}
    assert env.transport.verify_eligibility('AAPL')


async def test_legacy_known_restriction_uses_persisted_observation_not_order_creation(live_setup):
    env = live_setup
    await install_response(env, 422, {'error': {'code': 'stock-restricted'}})
    await submit_buy(env)
    state = env.repo.get_control('fractional_strategy_v1')
    del state['orders'][broker_id('buy-1')]['rejected_at']
    env.repo.set_control('fractional_strategy_v1', state)
    old_proof = (env.clock() + timedelta(seconds=1)).isoformat()
    env.current[0] += timedelta(seconds=2)
    restored = FractionalLiveBroker(env.market, env.repo, multi_strategy=True, clock=env.clock,
                                    eligibility_checked_at=old_proof)
    assert restored.eligibility_reconfirmation() == {'AAPL': 'stock-restricted'}
    await restored.reconcile()
    await restored.close_entry_checks()
    observed = env.clock()
    env.current[0] += timedelta(seconds=2)
    confirmed = FractionalLiveBroker(env.market, env.repo, multi_strategy=True, clock=env.clock,
        eligibility_checked_at=(observed + timedelta(seconds=1)).isoformat())
    assert confirmed.eligibility_reconfirmation() == {}


async def test_restricted_symbol_does_not_stop_worker_or_another_symbol(live_setup):
    env = live_setup
    await install_response(env, 422, {'error': {'code': 'stock-restricted'}})
    await submit_buy(env)
    blocked = await submit_buy(env, cid='blocked', symbol='AAPL')
    assert blocked.status == 'submitted' and len(env.market.posts) == 1
    assert env.portfolio.ready
    await submit_buy(env, cid='other', symbol='MSFT')
    assert len(env.market.posts) == 2
    assert env.market.posts[-1][1]['symbol'] == 'MSFT'


async def test_account_restriction_does_not_prevent_selling_existing_position(live_setup):
    env = live_setup
    await submit_buy(env)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    await install_response(env, 422, {'error': {'code': 'account-restricted'}})
    await submit_buy(env, cid='restricted', symbol='MSFT')
    await env.worker.poll_once()
    order = env.portfolio.submit_sell_with_quote(sell(now=env.clock()), quote(env.clock()), env.clock())
    await env.worker.poll_once()
    assert order.status == 'rejected'
    assert env.market.posts[-1][1]['side'] == 'SELL'


async def test_strategy_evaluation_checks_restriction_before_creating_order(session_env):
    env = session_env
    worker = await strategy_session.prepare_execution(env.engine, env.market, env.activation)
    try:
        item = {'status': 'REJECTED', 'request': {'symbol': 'AAPL', 'side': 'BUY'},
                'rejected_at': env.clock().isoformat(),
                'rejection': {'stage': 'submission', 'code': 'stock-restricted', 'http_status': 422}}
        worker.broker._remember_eligibility_rejection(item)
        with pytest.raises(CapabilityUnavailable, match='자격 재확인'):
            env.engine.live_entry_check('AAPL', env.clock())
        assert env.engine.live_entry_check('MSFT', env.clock())
        assert not env.market.posts
    finally:
        await worker.aclose()


async def test_confirmation_checks_use_cached_ledger_without_database_reads(live_setup, monkeypatch):
    env = live_setup
    await install_response(env, 422, {'error': {'code': 'stock-restricted'}})
    await submit_buy(env)
    monkeypatch.setattr(env.repo, 'get_control', lambda *args, **kwargs: pytest.fail('추가 DB 조회'))
    for _ in range(50):
        assert env.transport.verify_eligibility('MSFT')
        assert env.transport.eligibility_reconfirmation() == {'AAPL': 'stock-restricted'}


@pytest.mark.parametrize('reverse', [False, True])
async def test_latest_restriction_wins_independently_of_ledger_order(live_setup, reverse):
    env = live_setup
    records = [
        ('stock-restricted', env.clock() - timedelta(seconds=2)),
        ('market-not-supported-for-stock', env.clock()),
        ('account-restricted', env.clock() - timedelta(seconds=3)),
    ]
    env.transport.eligibility_checked_at = (env.clock() - timedelta(seconds=1)).isoformat()
    for code, when in reversed(records) if reverse else records:
        env.transport._remember_eligibility_rejection({
            'status': 'REJECTED', 'request': {'symbol': 'AAPL', 'side': 'BUY'},
            'rejected_at': when.isoformat(), 'rejection': {'stage': 'submission', 'code': code},
        })
    assert env.transport.eligibility_reconfirmation() == {'AAPL': 'market-not-supported-for-stock'}
    assert env.transport.verify_eligibility('MSFT')
