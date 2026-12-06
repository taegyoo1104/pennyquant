"""실계좌 매수의 최소 금액·센트 단위와 실제 전송 직전의 차단을 검증한다."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from sessionquant.live.broker import FractionalRequest
from sessionquant.live.runtime import load_live_config
from sessionquant.portfolio.manager import PortfolioManager

from test_live_strategy_execution import live_setup, quote, sell, submit_buy


@pytest.mark.parametrize('amount', ['0.01', '0.99', '1.001', '19.999', '0', '-1', 'NaN', 'Infinity', True])
async def test_invalid_direct_buy_never_reaches_transport(live_setup, amount):
    env = live_setup
    await env.worker.poll_once()
    with pytest.raises(ValueError):
        await env.transport.submit_order(
            FractionalRequest('invalid-buy', 'AAPL', 'BUY', amount=amount),
            buy_cap='100', eligibility_verified=True,
        )
    assert env.market.posts == []
    assert env.transport.orders == {}


@pytest.mark.parametrize('amount,wire_amount', [
    ('1', '1.00'), ('1.01', '1.01'), ('1.23', '1.23'), ('19.99', '19.99'),
    ('20.00', '20.00'), ('20.37', '20.37'), ('1.000', '1.00'), ('2E+1', '20.00'),
])
async def test_strategy_buy_sends_exact_cent_amount(live_setup, amount, wire_amount):
    env = live_setup
    order = await submit_buy(env, amount=amount)
    assert len(env.market.posts) == 1
    path, payload = env.market.posts[0]
    assert path == '/api/v1/orders'
    assert payload['side'] == 'BUY'
    assert payload['orderAmount'] == wire_amount
    assert 'quantity' not in payload
    assert order.status == 'accepted'
    assert env.portfolio.fills == []


@pytest.mark.parametrize('fill_model', ['market_v2', 'legacy_limit_v1'])
@pytest.mark.parametrize('amount,reason', [
    ('0.01', 'below_minimum_order'), ('0.99', 'below_minimum_order'),
    ('1.001', 'amount_step_unsupported'), ('19.999', 'amount_step_unsupported'),
])
async def test_live_ledger_blocks_invalid_amount_even_with_lower_configured_minimum(
        live_setup, fill_model, amount, reason):
    env = live_setup
    env.portfolio.settings = replace(env.settings, minimum_order=Decimal('0.01'), paper_fill_model=fill_model)
    order = await submit_buy(env, amount=amount)
    assert order.status == 'rejected'
    assert order.rejection_reason == reason
    assert order.unfilled_reason == reason
    assert env.portfolio.reserved_cash == 0
    assert env.portfolio.get_open_orders() == []
    assert env.market.posts == []
    assert env.transport.orders == {}
    assert env.repo.all('orders')[0]['status'] == 'rejected'


async def test_higher_configured_minimum_is_preserved(live_setup):
    env = live_setup
    env.portfolio.settings = replace(env.settings, minimum_order=Decimal('2.00'))
    order = await submit_buy(env, amount='1.99')
    assert order.status == 'rejected'
    assert order.rejection_reason == 'below_minimum_order'
    assert env.market.posts == []


@pytest.mark.parametrize('budget,expected', [('0.999', None), ('1.009', '1.00'), ('19.999', '19.99')])
async def test_strategy_budget_rounds_down_without_raising_order_to_minimum(live_setup, budget, expected):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.settings = replace(env.settings, initial_weight=Decimal(budget) / env.settings.initial_cash)
    decision = PortfolioManager(env.portfolio).plan_entry(
        'AAPL', '20', '19.8', env.clock(), market_state='BULLISH', tradable=True,
        fractional_supported=True, trend_confirmed=True, support_confirmed=True, rebound_confirmed=True,
    )
    if expected is None:
        assert not decision.approved
        assert decision.intent is None
        assert env.market.posts == []
        return
    assert decision.approved
    assert decision.intent.amount == Decimal(expected)
    env.portfolio.submit_buy_with_quote(decision.intent, quote(), env.clock())
    await env.worker.poll_once()
    assert env.market.posts[0][1]['orderAmount'] == expected


async def test_buy_amount_minimum_does_not_block_small_quantity_sale(live_setup):
    env = live_setup
    await submit_buy(env, amount='1.00')
    env.market.fill('broker-1', qty='0.05', fee='0')
    await env.worker.poll_once()
    env.portfolio.submit_sell_with_quote(sell(qty='0.000001'), quote(), env.clock())
    await env.worker.poll_once()
    assert len(env.market.posts) == 2
    payload = env.market.posts[-1][1]
    assert payload['side'] == 'SELL'
    assert payload['quantity'] == '0.000001'
    assert 'orderAmount' not in payload


@pytest.mark.parametrize('amount', ['0.99', '1.001'])
def test_single_symbol_runtime_rejects_invalid_buy_before_account_access(tmp_path, amount):
    data = yaml.safe_load(Path('config/live.local.yaml').read_text(encoding='utf-8'))
    data['buy_amount'] = amount
    path = tmp_path / 'live.yaml'
    path.write_text(yaml.safe_dump(data), encoding='utf-8')
    with pytest.raises(ValueError, match='매수 금액'):
        load_live_config(path)
