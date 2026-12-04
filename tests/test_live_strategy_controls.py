"""실계좌 전략의 화면 제어는 계좌가 맞는 요청만 큐에 넣고 체결을 만들지 않는다."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository
from sessionquant.dashboard.overview import live_strategy_view
from sessionquant.dashboard.session_app import DashboardData, order_status_label
from sessionquant.dashboard.trade_reasons import fill_timing_label
from sessionquant.trading_controls import KEY, begin_session, finish_session, request_command


@pytest.fixture
def live_repo(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'local')
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    path = tmp_path/'live-controls.db'
    repo = Repository(path, backend='sqlite')
    now = datetime.now(timezone.utc)
    control = begin_session(repo, mode='live', account_seq=7, now=now)
    broker = {'mode': 'live', 'account_seq': 7, 'positions': {'AAPL': {'qty': '0.3'}}, 'exit_intents': {}}
    repo.set_control('runtime_kind', 'live_strategy')
    repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 7})
    repo.set_control('live_portfolio_v1', broker)
    repo.save_state({'environment': 'LIVE_LOCAL', 'broker': broker})
    yield repo, control, now, path
    repo.close()


def command(fixture, action='sell_symbol', **kwargs):
    repo, state, now, _ = fixture
    return request_command(repo, action, run_id=state['run_id'], environment='LIVE_LOCAL', now=now,
                           **({'symbol': 'AAPL'} if action == 'sell_symbol' else {}), **kwargs)


def test_live_sell_is_only_a_command_and_duplicate_clicks_are_idempotent(live_repo):
    repo, state, _, _ = live_repo
    first = command(live_repo)
    assert command(live_repo) == first
    assert first['account_seq'] == 7 and first['run_id'] == state['run_id']
    assert first['status'] == 'pending'
    assert len(repo.all('order_intents')) == 1
    assert not repo.all('orders') and not repo.all('executions')


@pytest.mark.parametrize('mutation', ['identity', 'identity_version', 'ledger_account', 'ledger_mode', 'ledger_environment'])
@pytest.mark.parametrize('action', ['start', 'stop_all', 'sell_symbol'])
def test_live_commands_reject_mismatched_identity(live_repo, mutation, action):
    repo, _, _, _ = live_repo
    ledger = repo.load_state()
    if mutation == 'identity':
        repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 8})
    elif mutation == 'identity_version':
        repo.set_control('live_strategy_identity_v1', {'version': 2, 'account_seq': 7})
    elif mutation == 'ledger_account':
        ledger['broker']['account_seq'] = 8
    elif mutation == 'ledger_mode':
        ledger['broker']['mode'] = 'paper'
    else:
        ledger['environment'] = 'PAPER_LOCAL'
    repo.save_state(ledger)
    with pytest.raises(ValueError, match='계좌가 다릅니다'):
        command(live_repo, action)
    assert not repo.all('order_intents')


@pytest.mark.parametrize('mutation', ['zero_qty', 'wrong_account', 'wrong_mode', 'exit_pending', 'missing'])
def test_live_sell_rechecks_authoritative_portfolio_instead_of_engine_snapshot(live_repo, mutation):
    repo, _, _, _ = live_repo
    broker = repo.get_control('live_portfolio_v1')
    if mutation == 'zero_qty':
        broker['positions']['AAPL']['qty'] = '0'
    elif mutation == 'wrong_account':
        broker['account_seq'] = 8
    elif mutation == 'wrong_mode':
        broker['mode'] = 'paper'
    elif mutation == 'exit_pending':
        broker['exit_intents']['AAPL'] = {'reason': 'stop_loss'}
    else:
        broker = {}
    repo.set_control('live_portfolio_v1', broker)
    with pytest.raises(ValueError):
        command(live_repo)
    assert not repo.all('order_intents')


@pytest.mark.parametrize('status', ['accepted', 'partial', 'cancel_pending', 'unknown'])
def test_live_sell_rejects_pending_sell_orders(live_repo, status):
    repo, _, _, _ = live_repo
    repo.record('orders', {'id': 'existing-sell', 'symbol': 'AAPL', 'side': 'sell', 'status': status})
    with pytest.raises(ValueError, match='매도 주문이 진행'):
        command(live_repo)


def test_legacy_live_start_stop_remain_available_but_individual_sell_stays_blocked(live_repo):
    repo, _, _, _ = live_repo
    repo.set_control('runtime_kind', 'fractional_live_test')
    assert command(live_repo, 'start')['status'] == 'pending'
    assert command(live_repo, 'stop_all')['status'] == 'pending'
    with pytest.raises(ValueError, match='관리 수량'):
        command(live_repo)


@pytest.mark.parametrize('action', ['start', 'stop_all', 'sell_symbol'])
def test_live_requests_still_require_admin(live_repo, monkeypatch, action):
    repo, _, _, _ = live_repo
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'shared')
    with pytest.raises(PermissionError):
        command(live_repo, action)
    assert not repo.all('order_intents')


def controls_app(path, *, compact=False):
    return AppTest.from_string(f'''
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import render_controls
repo = Repository({str(path)!r}, backend='sqlite')
render_controls(repo, positions=[{{'symbol': 'AAPL', 'qty': '0.3'}}], environment='LIVE_LOCAL', compact={compact!r})
repo.close()
''').run(timeout=15)


def test_live_ui_requires_confirmation_and_only_enqueues(live_repo):
    repo, control, _, path = live_repo
    app = controls_app(path)
    assert not app.exception
    assert app.button(key='sell-AAPL').disabled
    app.checkbox(key='confirm-sell-AAPL-'+control['run_id']).check().run()
    assert not app.button(key='sell-AAPL').disabled
    app.button(key='sell-AAPL').click().run()
    assert not app.exception and app.button(key='sell-AAPL').disabled
    assert [r['action'] for r in repo.all('order_intents')] == ['sell_symbol']
    assert not repo.all('orders') and not repo.all('executions')
    app.checkbox(key='confirm-stop-'+control['run_id']).check().run()
    assert app.button(key='trading-stop').disabled
    app.checkbox(key='confirm-live-'+control['run_id']).check().run()
    assert not app.button(key='trading-stop').disabled


def test_live_ui_disables_identity_mismatch_and_labels_confirmed_orders(live_repo):
    repo, control, _, path = live_repo
    repo.set_control(KEY, {**control, 'status': 'RUNNING', 'running': True})
    app = controls_app(path, compact=True)
    assert not app.exception
    assert any('실제 주문을 전송' in row.value for row in app.caption)
    assert not any('모의 주문' in row.value for row in app.caption)
    repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': 8})
    app = controls_app(path)
    for key in ('confirm-start-', 'confirm-stop-', 'confirm-live-', 'confirm-sell-AAPL-'):
        app.checkbox(key=key+control['run_id']).check().run()
    assert not app.exception
    assert all(app.button(key=key).disabled for key in ('trading-start', 'trading-stop', 'sell-AAPL'))


def test_actual_labels_do_not_reuse_paper_receipt_or_fill_assumptions():
    from sessionquant.dashboard.labels import label
    from sessionquant.dashboard.trade_reasons import ORDER_REASONS
    assert order_status_label({'status': 'accepted'}, live=True) == '접수 · 체결 확인 중'
    assert order_status_label({'status': 'accepted', 'execution_mode': 'live'}) == '접수 · 체결 확인 중'
    assert order_status_label({'status': 'accepted'}) == '모의 접수'
    assert order_status_label({'status': 'FILLED'}, live=True) == '체결 완료'
    assert fill_timing_label({'execution_mode': 'live', 'buy_fill_timing': 'submission_quote'}) == '증권사 확인 체결'
    assert fill_timing_label({'fill_model_version': 'toss_actual_v1'}) == '증권사 확인 체결'
    assert label('live_entry_unverified') == ORDER_REASONS['live_entry_unverified']
    assert '실계좌 주문 조건 미확인' in label('live_entry_unverified')


def test_live_strategy_display_is_distinct_from_legacy_and_paper():
    context = {'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple'}
    assert live_strategy_view(DashboardData(context=context))
    for key, value in [('environment', 'PAPER_LOCAL'), ('execution_mode', 'paper'), ('strategy', 'fractional')]:
        changed = deepcopy(context)
        changed[key] = value
        assert not live_strategy_view(DashboardData(context=changed))


def test_live_account_overview_shows_managed_budget_without_account_number(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    source = f'''
from sessionquant.dashboard.session_app import DashboardData, build_view
from sessionquant.dashboard.overview import render_account_overview
data = DashboardData(context={{'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple',
    'account': {{'equity': '101', 'cash': '81', 'reserved_cash': '20', 'realized_pnl': '1'}}}},
    state={{'broker': {{'account_seq': 123456789, 'positions': {{}}}}}})
render_account_overview(data, build_view(data), {str(tmp_path/'missing.db')!r})
'''
    app = AppTest.from_string(source).run(timeout=15)
    assert not app.exception
    metrics = {row.label: row.value for row in app.metric}
    assert metrics['전략 운용 총자산 · 실계좌'] == '$101.00'
    assert metrics['전략 매수 가능 금액'] == '$61.00'
    assert not any('모의' in row.label for row in app.metric)
    assert not any('123456789' in row.value for group in (app.caption, app.markdown, app.info) for row in group)


@pytest.mark.parametrize('entrypoint', ['render_dashboard', 'main'])
def test_live_login_caption_and_unauthenticated_page_do_not_read_or_label_paper(monkeypatch, entrypoint):
    from sessionquant.dashboard import access, shared_read, public_view, live_public
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash('live dashboard test password'))
    def forbidden(*args, **kwargs):
        pytest.fail('로그인 전에 실계좌 장부를 조회하면 안 됩니다.')
    monkeypatch.setattr(shared_read, 'read_page', forbidden)
    monkeypatch.setattr(public_view, 'snapshot', forbidden)
    monkeypatch.setattr(live_public, 'read_public_data', lambda *args, **kwargs: {'connected': True})
    source = '''
from sessionquant.dashboard.access import render_login
from sessionquant.dashboard.session_app import render_dashboard
render_login()
render_dashboard('not-used.db')
''' if entrypoint == 'render_dashboard' else '''
from sessionquant.dashboard.session_app import main
main()
'''
    app = AppTest.from_string(source).run(timeout=15)
    assert not app.exception
    assert any('계좌·매매 관리' in row.value for row in app.caption)
    assert any('공개 시장 정보' in row.value for row in app.caption)
    assert not any('모의' in row.value for row in app.caption)


@pytest.mark.parametrize('replacement', [None, {'run_id': 'new-run'}, {'account_seq': 8}, {'mode': 'paper'}])
def test_live_finish_preserves_newer_run_or_account_and_unrelated_fields(live_repo, replacement):
    repo, control, _, _ = live_repo
    current = {**control, 'running': True, 'message': '최근 엔진 상태'}
    if replacement:
        current.update(replacement)
    repo.set_control(KEY, current)
    finish_session(repo, control)
    saved = repo.get_control(KEY)
    if replacement:
        assert saved == current
    else:
        assert saved == {**current, 'running': False, 'armed': False, 'status': 'OFFLINE'}


def test_live_home_displays_saved_focus_progress_without_paper_approval(tmp_path, monkeypatch):
    from test_home_cards import NOW, snapshots
    from sessionquant.dashboard import overview, summary_panels
    state, assessment = snapshots()
    assessment['rows'][0]['order_status'] = 'APPROVED'
    class DisplayClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(overview, 'datetime', DisplayClock)
    monkeypatch.setattr(summary_panels, 'open_cost_repository', lambda *args, **kwargs: None)
    source = f'''
from sessionquant.dashboard.session_app import DashboardData, build_view
from sessionquant.dashboard.overview import render_account_overview
data = DashboardData(context={{'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple',
    'strategy_lab': {assessment!r}}}, watchlist_state={state!r})
render_account_overview(data, build_view(data), {str(tmp_path/'not-read.db')!r})
'''
    app = AppTest.from_string(source).run(timeout=15)
    assert not app.exception
    card = next(row.value for row in app.markdown if 'sq-focus-card' in row.value)
    assert 'AAPL' in card and '반등 확인' in card and '실계좌 주문 판단 승인' in card
    assert '모의' not in card


@pytest.mark.parametrize('panel,heading', [('시세·품질', '시세·거래 적격성·RVOL 데이터 품질'),
    ('감시·집중 종목', '시총 후보 최대'), ('매수 판단', '실계좌 주문 판단'),
    ('거래량 비교', '감시목록 과거 분봉·RVOL'), ('처리 속도', '처리 속도 확인')])
def test_live_market_panels_reuse_the_selected_page_snapshot(monkeypatch, panel, heading):
    from sessionquant.dashboard import shared_read
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'local')
    data = DashboardData(connected=True, context={'environment': 'LIVE_LOCAL', 'execution_mode': 'live',
        'strategy': 'pullback_simple', 'strategy_lab': {'rows': []}, 'paper_data_policy': 'observed_paper_v1'})
    reads = []
    def read_page(*args, **kwargs):
        reads.append(kwargs)
        return data
    monkeypatch.setattr(shared_read, 'read_page', read_page)
    app = AppTest.from_string(f'''
from sessionquant.dashboard.session_app import render_dashboard
render_dashboard('snapshot-only.db', selected_page='시장·종목', panel={panel!r})
''').run(timeout=15)
    assert not app.exception
    assert len(reads) == 1 and reads[0]['panel'] == panel
    assert (any(heading in row.value for row in app.subheader)
            or any(heading in row.label for row in app.expander))
    assert not any('거래는 모의' in row.value or '가상의 소수점' in row.value for row in [*app.info, *app.caption])
