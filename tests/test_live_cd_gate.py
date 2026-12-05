"""배포 인계는 신규 시작·매수만 차단하고 청산과 접수된 주문 대사는 유지한다."""
from types import SimpleNamespace

import pytest

from sessionquant.collectors.common import CapabilityUnavailable
from sessionquant.live import cd_gate
from sessionquant.trading_controls import can_start, enqueue, begin_session
from test_live_strategy_controls import live_repo, command
from test_live_strategy_execution import live_setup, buy, sell, quote, submit_buy
from test_live_strategy_session import session_env


@pytest.fixture
def marker(tmp_path, monkeypatch):
    path = tmp_path/'cd-maintenance.json'
    monkeypatch.setattr(cd_gate, 'MAINTENANCE_PATH', path)
    return path


@pytest.mark.parametrize('body', ['', '{invalid', '{"version":1,"owner":"test"}', 'x'*100000])
def test_every_existing_marker_blocks_until_supervisor_removes_it(marker, body):
    assert not cd_gate.maintenance_blocked()
    marker.write_text(body)
    assert cd_gate.maintenance_blocked()
    assert marker.read_text() == body
    marker.unlink()
    assert not cd_gate.maintenance_blocked()


def test_marker_symlink_and_access_error_fail_closed(marker, monkeypatch):
    marker.symlink_to(marker.parent/'missing-target')
    assert cd_gate.maintenance_blocked()
    def denied():
        raise PermissionError('private filesystem detail')
    monkeypatch.setattr(cd_gate, 'MAINTENANCE_PATH', SimpleNamespace(lstat=denied))
    assert cd_gate.maintenance_blocked()


def test_live_start_requests_are_rejected_but_stop_and_sell_commands_are_allowed(live_repo, marker):
    repo, state, now, _ = live_repo
    marker.write_text('{invalid')
    assert not can_start(state)
    with pytest.raises(ValueError, match='시작할 수 없습니다'):
        command(live_repo, 'start')
    with pytest.raises(ValueError, match='배포 확인 중'):
        enqueue(repo, 'start', run_id=state['run_id'], account_seq=7, now=now)
    assert command(live_repo, 'stop_all')['status'] == 'pending'
    assert command(live_repo, 'sell_symbol')['status'] == 'pending'
    assert not any(row.get('action') == 'start' for row in repo.all('order_intents'))


def test_paper_start_ignores_live_marker(live_repo, marker):
    repo, _, now, _ = live_repo
    marker.write_text('{}')
    state = begin_session(repo, mode='paper', now=now)
    assert can_start(state)
    assert enqueue(repo, 'start', run_id=state['run_id'], now=now)['status'] == 'pending'


async def test_queued_start_before_marker_is_rechecked_by_live_engine(session_env, marker):
    env = session_env
    control = env.repo.get_control('trade_control_state')
    control.update(running=False, heartbeat=env.clock().isoformat())
    env.repo.set_control('trade_control_state', control)
    env.engine.control_state.update(control)
    env.repo.record('order_intents', {'id': 'queued-before-deploy', 'kind': 'dashboard_command',
        'action': 'start', 'run_id': control['run_id'], 'account_seq': 7,
        'requested_at': env.clock().isoformat(), 'status': 'pending'})
    marker.write_text('{}')
    env.engine.tick(env.clock())
    result = env.repo.get_record('order_intents', 'queued-before-deploy')
    assert result['status'] == 'rejected' and '배포 확인 중' in result['message']
    assert not env.repo.get_control('trade_control_state')['running']
    assert not env.market.posts


async def test_queued_buy_remains_pending_without_submission_or_cancellation(live_setup, marker):
    env = live_setup
    await env.worker.poll_once()
    order = env.portfolio.submit_buy_with_quote(buy(), quote(), env.clock())
    marker.write_text('{}')
    await env.worker.poll_once()
    assert order.status == 'submitted'
    assert not env.market.posts and not env.portfolio.cancel_requests
    marker.unlink()
    await env.worker.poll_once()
    assert len(env.market.posts) == 1


async def test_marker_appearing_during_http_wait_prevents_broker_submission(live_setup, marker):
    env = live_setup
    await env.worker.poll_once()
    env.portfolio.submit_buy_with_quote(buy(), quote(), env.clock())
    async def pause():
        marker.write_text('{}')
    env.market.limiter.wait = pause
    with pytest.raises(CapabilityUnavailable):
        await env.worker.poll_once()
    assert not env.market.posts
    assert not env.portfolio.positions


async def test_existing_order_fill_and_sell_continue_under_marker(live_setup, marker):
    env = live_setup
    await submit_buy(env)
    marker.write_text('{}')
    await env.worker.poll_once()
    assert len(env.market.posts) == 1
    assert not any('/cancel' in url for url, _ in env.market.posts)
    env.market.fill('broker-1', qty='1')
    await env.worker.poll_once()
    assert env.portfolio.positions['AAPL'].qty == 1
    env.portfolio.submit_sell_with_quote(sell(), quote(), env.clock())
    await env.worker.poll_once()
    assert env.market.posts[-1][1]['side'] == 'SELL'
    env.market.fill('broker-2', qty='1')
    await env.worker.poll_once()
    assert not env.portfolio.positions


async def test_live_engine_eligibility_fails_before_other_callbacks(session_env, marker):
    env = session_env
    marker.write_text('{}')
    def forbidden(*args):
        pytest.fail('배포 확인 중 신규 매수 자격을 계속 평가하면 안 됩니다.')
    env.engine.live_entry_check = forbidden
    assert not env.engine._execution_eligibility_allowed(quote(), env.clock())


def test_admin_ui_disables_start_and_keeps_confirmed_liquidation_available(live_repo, marker):
    from streamlit.testing.v1 import AppTest
    _, state, now, path = live_repo
    marker.write_text('{}')
    app = AppTest.from_string(f'''
from datetime import datetime
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import render_controls
repo = Repository({str(path)!r}, backend='sqlite')
render_controls(repo, positions=[{{'symbol': 'AAPL', 'qty': '0.3'}}], environment='LIVE_LOCAL',
                now=datetime.fromisoformat({now.isoformat()!r}))
repo.close()
''').run(timeout=15)
    assert not app.exception
    app.checkbox(key='confirm-start-'+state['run_id']).check().run()
    assert app.button(key='trading-start').disabled
    assert any('배포 확인 중' in row.value for row in app.info)
    app.checkbox(key='confirm-stop-'+state['run_id']).check().run()
    app.checkbox(key='confirm-live-'+state['run_id']).check().run()
    assert not app.button(key='trading-stop').disabled
