"""입출금 자동 반영 화면의 개인정보 경계와 제한된 상태 조회를 검증한다."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from streamlit.testing.v1 import AppTest


NOW = datetime(2026, 12, 8, 6, 5, tzinfo=timezone.utc)


PANEL = '''
from datetime import datetime, timezone
from types import SimpleNamespace
from sessionquant.dashboard.capital_panel import render_capital_panel
data = SimpleNamespace(connected=True, error=None,
    context={'environment':'LIVE_LOCAL','execution_mode':'live','strategy':'pullback_simple'},
    state={'broker':{'initial_capital':'100','net_contributions':'100','net_pnl':'0','capital_revision':1}},
    engine_state={'mode':'live','run_id':'auto-capital-run','armed':True,'running':False,
        'draining':False,'heartbeat':datetime.now(timezone.utc).isoformat()})
render_capital_panel(data, {'account':data.state['broker'],'positions':[]}, 'private.db')
'''


@pytest.fixture
def status_panel(monkeypatch):
    from sessionquant.dashboard import access, capital_panel
    from sessionquant.database import dashboard_read, repository
    monkeypatch.setattr(access, 'is_admin', lambda: True)
    monkeypatch.delenv('SQ_DASHBOARD_READ_ONLY', raising=False)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)

    monkeypatch.setattr(capital_panel, 'datetime', FixedDatetime)
    state = {'row': {'enabled': True, 'status': 'CURRENT',
        'checked_at': '2026-12-08T06:04:59.123456+00:00'},
        'reads': [], 'budgets': [], 'closed': 0, 'opened': 0, 'error': None}

    class StatusRepository:
        def __init__(self, path, *, initialize, dashboard):
            assert initialize is False and dashboard is True
            state['opened'] += 1

        def get_control(self, name):
            state['reads'].append(name)
            assert name == 'live_capital_sync_status'
            if state['error']:
                raise state['error']
            return state['row']

        def close(self):
            state['closed'] += 1

        def __getattr__(self, name):
            pytest.fail('입출금 화면이 상태 외 자료를 조회했습니다: '+name)

    @contextmanager
    def budget(repo, *, seconds):
        state['budgets'].append(seconds)
        yield repo

    monkeypatch.setattr(repository, 'Repository', StatusRepository)
    monkeypatch.setattr(dashboard_read, 'read_budget', budget)
    return state


def test_automatic_status_is_private_even_when_account_state_is_present(status_panel, monkeypatch):
    from sessionquant.dashboard import access
    monkeypatch.setattr(access, 'is_admin', lambda: False)
    app = AppTest.from_string(PANEL).run()
    assert not app.exception
    assert not app.caption and not app.info and not app.warning and not app.text_input
    assert status_panel['opened'] == 0


def test_automatic_panel_reads_only_one_small_status_with_two_second_budget(status_panel):
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.text_input and not app.button and not app.radio
    assert status_panel['reads'] == ['live_capital_sync_status']
    assert status_panel['budgets'] == [2]
    assert status_panel['closed'] == 1
    assert any('추가로 반영할 달러 입출금은 없습니다' in row.value for row in app.info)
    captions = '\n'.join(row.value for row in app.caption)
    assert '12.08 15:04 KST' in captions
    assert '15:04:59' not in captions and '.123456' not in captions
    assert '과거 입출금은 추가하지 않습니다' in captions
    assert '원화 입금은 달러로 환전된 내역' in captions
    assert '입출금을 수익으로 계산하지 않습니다' in captions


def test_pending_cashflow_shows_amount_without_enabling_manual_or_trade_actions(status_panel):
    status_panel['row'].update(status='PENDING', pending_count=2, pending_amount='900.00')
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.text_input and not app.button
    captions = '\n'.join(row.value for row in app.caption)
    assert '2건 · 순변동 +$900.00' in captions
    assert '신규 매수를 보류' in captions and '위험 관리 매도는 계속' in captions
    assert any('자동 반영합니다' in row.value for row in app.info)


@pytest.mark.parametrize('status', ['REVIEW', 'UNAVAILABLE', 'INVENTED', ['CURRENT'], None])
def test_uncertain_status_never_displays_clear_or_raw_internal_reason(status_panel, status):
    status_panel['row'].update(status=status, reason='private-source-reference-123')
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.warning and not app.success and not app.text_input
    shown = '\n'.join(row.value for row in list(app.caption)+list(app.info)+list(app.warning))
    assert '입출금은 없습니다' not in shown and 'private-source-reference' not in shown


@pytest.mark.parametrize('checked_at', [None, 'invalid', '2026-12-08T06:04:59'])
def test_current_without_valid_check_time_remains_unconfirmed(status_panel, checked_at):
    status_panel['row']['checked_at'] = checked_at
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.warning and not app.success
    assert not any('입출금은 없습니다' in row.value for row in app.info)


@pytest.mark.parametrize('status', ['CURRENT', 'APPLIED', 'PENDING'])
def test_stale_status_is_unconfirmed_even_after_prior_success(status_panel, status):
    status_panel['row'].update(status=status, checked_at=(NOW-timedelta(seconds=181)).isoformat())
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.success and not app.text_input
    assert any('현재 반영 상태는 미확인' in row.value for row in app.warning)
    assert not any('입출금은 없습니다' in row.value for row in app.info)


def test_three_minute_boundary_keeps_last_confirmed_result(status_panel):
    status_panel['row']['checked_at'] = (NOW-timedelta(seconds=180)).isoformat()
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.warning
    assert any('마지막 확인한 내역까지' in row.value for row in app.info)


def test_future_check_time_cannot_claim_current_status(status_panel):
    status_panel['row']['checked_at'] = (NOW+timedelta(seconds=1)).isoformat()
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.warning and not app.success
    assert not any('입출금은 없습니다' in row.value for row in app.info)


def test_database_failure_does_not_offer_manual_amount_fallback(status_panel):
    status_panel['error'] = TimeoutError('private SQL error')
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.text_input and not app.button
    assert any('중복 반영을 막기 위해' in row.value for row in app.warning)
    assert all('private SQL error' not in row.value for row in app.warning)
    assert status_panel['reads'] == ['live_capital_sync_status']
    assert status_panel['closed'] == 1


@pytest.mark.parametrize('row', [{}, {'enabled': 'true'}, 'CURRENT'])
def test_malformed_setting_cannot_fall_back_to_manual_adjustment(status_panel, row):
    status_panel['row'] = row
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.warning and not app.text_input


@pytest.mark.parametrize('row', [None, {'enabled': False}])
def test_confirmed_legacy_mode_keeps_manual_form(status_panel, row):
    status_panel['row'] = row
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.text_input[0].label == '변경 금액 (USD)'
    assert any(button.label == '자금 변경 요청' for button in app.button)


def test_applied_withdrawal_displays_signed_amount_and_minutes(status_panel):
    status_panel['row'].update(status='APPLIED', last_applied_at='2026-12-08T06:03:45.987+00:00',
        last_applied_amount='-50.25')
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and app.success and not app.text_input
    assert any('최근 반영: -$50.25 · 12.08 15:03 KST' == row.value for row in app.caption)


def test_inspection_screen_marks_result_as_saved_status(status_panel, monkeypatch):
    monkeypatch.setenv('SQ_DASHBOARD_READ_ONLY', '1')
    app = AppTest.from_string(PANEL).run()
    assert not app.exception and not app.text_input
    assert any('저장된 확인 결과' in row.value for row in app.info)


@pytest.mark.parametrize('amount', ['NaN', 'Infinity', '1E3000', '1E1000001', True, None])
def test_invalid_pending_amount_is_never_shown_as_zero(status_panel, amount):
    status_panel['row'].update(status='PENDING', pending_count=None, pending_amount=amount)
    app = AppTest.from_string(PANEL).run()
    assert not app.exception
    assert not any('순변동' in row.value or '반영 대기: 0' in row.value for row in app.caption)
