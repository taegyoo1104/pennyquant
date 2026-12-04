"""실계좌 호출 없이 거절 사유의 최소 보관과 기존 재전송 차단을 검증한다."""
from datetime import timedelta
import json

import httpx
import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.live.broker import FractionalLiveBroker, FractionalRequest
from sessionquant.live.order_errors import (
    MAX_ERROR_BODY_BYTES, UNKNOWN_ERROR_CODE, broker_rejection_label,
    capture_rejection_details, sanitize_rejection_details,
)
from sessionquant.live.portfolio import LiveOrderWorker, LivePortfolioBroker, broker_id

from test_live_strategy_execution import buy, live_setup, quote, submit_buy


async def install_response(env, status, body):
    await env.market.client.aclose()

    def handle(request):
        env.market.posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(status, json=body)

    env.market.client = httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize('status,code', [
    (400, 'invalid-request'), (401, 'expired-token'), (403, 'unknown-broker-code'),
    (404, 'unknown-broker-code'), (422, 'stock-restricted'), (429, 'rate-limit-exceeded'),
])
async def test_rejection_keeps_only_known_code_and_existing_terminal_behavior(live_setup, status, code):
    env = live_setup
    secret = 'PRIVATE-ACCOUNT-AND-TOKEN'
    await install_response(env, status, {'error': {
        'code': code, 'message': secret, 'requestId': secret,
        'data': {'accountNumber': secret, 'accessToken': secret},
    }, 'other': secret})
    order = await submit_buy(env)
    expected = {'stage': 'submission', 'http_status': status,
                'code': code if status not in (403, 404) else UNKNOWN_ERROR_CODE}
    adapter = env.transport.orders[broker_id('buy-1')]
    assert adapter['status'] == 'REJECTED' and adapter['rejection'] == expected
    assert order.status == 'rejected' and order.unfilled_reason == 'broker_rejected'
    assert order.rejection_reason == ''
    assert order._order_audit()['broker_rejection'] == expected
    row = env.repo.get_record('orders', 'buy-1')
    assert row['broker_rejection'] == expected
    assert secret not in json.dumps(env.repo.get_control('fractional_strategy_v1'))
    assert secret not in json.dumps(env.repo.get_control('live_portfolio_v1'))
    assert secret not in json.dumps(row)
    assert secret not in broker_rejection_label(expected)
    assert not env.portfolio.fills and not env.portfolio.positions and env.portfolio.reserved_cash == 0
    await env.worker.poll_once()
    await env.transport.submit_order(FractionalRequest(broker_id('buy-1'), 'AAPL', 'BUY', amount='20'),
                                     buy_cap='100', eligibility_verified=True)
    assert len(env.market.posts) == 1
    # 신규 필드가 없어도 읽는 기존 상태 복원 형식을 유지한다.
    restored = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    assert restored.orders['buy-1']._order_audit()['broker_rejection'] == expected


@pytest.mark.parametrize('body', [
    b'not-json', b'[]', b'{"error":[]}', b'{"error":{"code":[]}}',
    b'{"error":{"code":{"private":"DO-NOT-SAVE"}}}',
    b'{"error":{"code":"private-account-number"}}',
    b'{"error":{"code":"stock-restricted"},"padding":"' + b'x' * MAX_ERROR_BODY_BYTES + b'"}',
    b'[' * 2000 + b'0' + b']' * 2000,
])
def test_malformed_unknown_or_large_bodies_do_not_leak_or_override_rejection(body):
    details = capture_rejection_details(httpx.Response(422, content=body))
    assert details == {'stage': 'submission', 'http_status': 422, 'code': UNKNOWN_ERROR_CODE}
    assert '상세 사유 미확인' in broker_rejection_label(details)


@pytest.mark.parametrize('value', [None, [], {'stage': []}, {'stage': {}},
                                  {'stage': 'PRIVATE-ACCOUNT'}, {'code': 'stock-restricted'}])
def test_malformed_saved_diagnostics_only_show_legacy_fallback(value):
    assert sanitize_rejection_details(value) is None
    assert broker_rejection_label(value) == '증권사 주문 거절 · 상세 사유 기록 없음'


async def test_accepted_then_rejected_has_no_invented_broker_error(live_setup):
    env = live_setup
    order = await submit_buy(env)
    env.market.details['broker-1'].update(status='REJECTED', rejectionReason='PRIVATE-ACCOUNT')
    await env.worker.poll_once()
    assert order.status == 'rejected' and order.accepted_at is not None
    detail = env.repo.get_record('orders', 'buy-1')['broker_rejection']
    assert detail == {'stage': 'order_status', 'code': UNKNOWN_ERROR_CODE}
    assert broker_rejection_label(detail) == '증권사 접수 후 주문 거절 · 상세 사유 제공 없음'
    assert 'PRIVATE-ACCOUNT' not in json.dumps(env.repo.get_control('live_portfolio_v1'))


@pytest.mark.parametrize('status', [409, 500, 503])
async def test_ambiguous_responses_keep_unknown_and_never_resend_after_restart(live_setup, status):
    env = live_setup
    await install_response(env, status, {'error': {'code': 'stock-restricted', 'message': 'DO-NOT-SAVE'}})
    with pytest.raises(httpx.HTTPStatusError):
        await submit_buy(env)
    assert env.portfolio.orders['buy-1'].status == 'unknown'
    assert env.portfolio.reserved_cash > 0
    assert 'rejection' not in env.transport.orders[broker_id('buy-1')]
    env.current[0] += timedelta(minutes=11)
    transport = FractionalLiveBroker(env.market, env.repo, armed=True, multi_strategy=True,
                                    max_positions=3, clock=env.clock)
    portfolio = LivePortfolioBroker(env.settings, env.repo, 7, clock=env.clock)
    worker = LiveOrderWorker(portfolio, transport, eligibility_verifier=lambda symbol, now: True, clock=env.clock)
    assert not await worker.poll_once()
    previous = await transport.submit_order(FractionalRequest(broker_id('buy-1'), 'AAPL', 'BUY', amount='20'),
                                            buy_cap='100', eligibility_verified=True)
    assert previous['status'] == 'UNKNOWN'
    with pytest.raises(CapabilityUnavailable):
        await transport.submit_order(FractionalRequest('new-id', 'MSFT', 'BUY', amount='20'),
                                     buy_cap='100', eligibility_verified=True)
    assert len(env.market.posts) == 1


async def test_local_not_ready_rejection_is_not_relabelled_as_broker_rejection(live_setup):
    env = live_setup
    order = env.portfolio.submit_buy_with_quote(buy(), quote(), env.clock())
    assert order.status == 'rejected' and order.rejection_reason == 'live_account_not_ready'
    assert env.repo.get_record('orders', 'buy-1')['broker_rejection'] is None
    assert not env.market.posts
