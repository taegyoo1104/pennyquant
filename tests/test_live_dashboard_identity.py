"""작은 홈 투영도 실계좌 식별자를 보존하며 실제 로그인·제어 검사를 거친다."""
from contextlib import closing
from datetime import datetime, timezone
import json

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard.session_app import load_database
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import begin_session


PASSWORD = 'projected live identity test password'
ACCOUNT = 37291047


@pytest.fixture
def live_ledger(tmp_path, monkeypatch):
    from sessionquant.dashboard import access

    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)
    access._ATTEMPTS.clear()
    path = tmp_path / 'live-projection.db'
    now = datetime.now(timezone.utc)
    ledger = {'environment': 'LIVE_LOCAL', 'broker': {
        'mode': 'live', 'account_seq': ACCOUNT, 'cash': '100', 'equity': '100',
        'reserved_cash': '0', 'positions': {}, 'exit_intents': {},
        'settings': {'initial_cash': '100'},
        'orders': {'old': {'unused': 'x' * 1_000_000}},
        'fills': [{'unused': 'x' * 1_000_000}],
    }}
    with closing(Repository(path, backend='sqlite')) as repo:
        state = begin_session(repo, mode='live', account_seq=ACCOUNT, now=now)
        repo.set_control('runtime_kind', 'live_strategy')
        repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': ACCOUNT})
        repo.set_control('sessionquant_context', {
            'environment': 'LIVE_LOCAL', 'execution_mode': 'live', 'strategy': 'pullback_simple'})
        repo.save_state(ledger)
    yield path, now, state, ledger
    access._ATTEMPTS.clear()


def forbid_recovery_read(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('화면은 전체 복구 장부를 다시 읽으면 안 됩니다.')
    monkeypatch.setattr(Repository, 'load_state', forbidden)


def test_live_home_projection_preserves_identity_without_lifetime_history(live_ledger, monkeypatch):
    path, _, _, ledger = live_ledger
    forbid_recovery_read(monkeypatch)
    data = load_database(path, page='대시보드', panel='live')
    assert data.connected and not data.error
    assert data.state['broker']['mode'] == 'live'
    assert data.state['broker']['account_seq'] == ACCOUNT
    assert len(json.dumps(ledger)) > 2_000_000
    assert len(json.dumps(data.state)) < 1000
    assert 'orders' not in data.state['broker'] and 'fills' not in data.state['broker']


def test_mysql_projection_queries_identity_without_fetching_full_ledger():
    from sessionquant.database.mysql_repository import MySQLRepository

    repo = object.__new__(MySQLRepository)
    repo.namespace = 'live-projection-test'
    calls = []

    def execute(sql, params, *, fetch):
        calls.append((sql, params, fetch))
        return None

    repo._execute = execute
    assert repo.load_dashboard_state() is None
    assert len(calls) == 1
    sql, params, fetch = calls[0]
    assert sql.startswith("SELECT JSON_OBJECT('chunks',JSON_ARRAY(")
    assert sql.endswith(' FROM pq_engine_state WHERE namespace=%s')
    assert params == ('live-projection-test',) and fetch == 'one'
    assert "JSON_EXTRACT(payload,'$.broker.mode')" in sql
    assert "JSON_EXTRACT(payload,'$.broker.account_seq')" in sql
    assert '$.broker.orders' not in sql and '$.broker.fills' not in sql


@pytest.mark.parametrize('mutation', [None, 'account_mismatch', 'account_missing',
                                     'account_string', 'mode_missing', 'paper_mode', 'identity_mismatch'])
def test_projected_live_controls_require_login_confirmation_and_matching_identity(
        live_ledger, monkeypatch, mutation):
    path, now, control, ledger = live_ledger
    if mutation == 'account_mismatch':
        ledger['broker']['account_seq'] = ACCOUNT + 1
    elif mutation == 'account_missing':
        ledger['broker'].pop('account_seq')
    elif mutation == 'account_string':
        ledger['broker']['account_seq'] = str(ACCOUNT)
    elif mutation == 'mode_missing':
        ledger['broker'].pop('mode')
    elif mutation == 'paper_mode':
        ledger['broker']['mode'] = 'paper'
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.save_state(ledger)
        if mutation == 'identity_mismatch':
            repo.set_control('live_strategy_identity_v1', {'version': 1, 'account_seq': ACCOUNT + 1})
    forbid_recovery_read(monkeypatch)
    app = AppTest.from_string(f'''
from contextlib import closing
from datetime import datetime
from sessionquant.dashboard.access import is_admin, render_login
from sessionquant.dashboard.session_app import load_database
from sessionquant.database.repository import Repository
from sessionquant.trading_controls import render_controls
render_login()
if is_admin():
    data = load_database({str(path)!r}, page='대시보드', panel='live')
    assert data.connected and not data.error
    with closing(Repository({str(path)!r}, backend='sqlite', initialize=False)) as repo:
        render_controls(repo, positions=[], environment='LIVE_LOCAL', compact=True,
                        ledger_state=data.state, now=datetime.fromisoformat({now.isoformat()!r}))
''').run(timeout=15)
    assert not app.exception
    assert not any(row.key == 'trading-start' for row in app.button)
    app.text_input(key='sq_admin_password').set_value(PASSWORD)
    next(row for row in app.button if row.label == '로그인').click().run(timeout=15)
    assert not app.exception
    assert app.button(key='trading-start').disabled
    app.checkbox(key='confirm-start-' + control['run_id']).check().run(timeout=15)
    assert not app.exception
    assert app.button(key='trading-start').disabled is (mutation is not None)
    visible = '\n'.join(str(row.value) for group in (app.markdown, app.caption, app.info) for row in group)
    assert str(ACCOUNT) not in visible
    with closing(Repository(path, backend='sqlite', initialize=False)) as repo:
        assert not repo.all('order_intents') and not repo.all('orders') and not repo.all('executions')
