"""거래 이력의 장부 표시와 조회 경로·로그인 경계를 함께 검증한다."""
from contextlib import closing
from datetime import datetime, timezone

import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository


def visible_text(app):
    text = [str(item.value) for kind in ('info', 'caption', 'markdown', 'text')
            for item in getattr(app, kind)]
    text.extend(frame.value.to_string() for frame in app.dataframe)
    return '\n'.join(text)


@pytest.fixture
def ledger_screen(tmp_path, monkeypatch):
    from sessionquant.dashboard import access

    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'admin')
    monkeypatch.setenv('SQ_DASHBOARD_READ_ONLY', '1')
    administrator = {'logged_in': True}
    monkeypatch.setattr(access, 'is_admin', lambda: administrator['logged_in'])
    live_path, paper_path = tmp_path / 'live.db', tmp_path / 'paper.db'
    for path, environment in ((live_path, 'LIVE_LOCAL'), (paper_path, 'PAPER_LOCAL')):
        with closing(Repository(path, backend='sqlite')) as repo:
            repo.set_control('sessionquant_context', {'environment': environment,
                'execution_mode': 'live' if environment == 'LIVE_LOCAL' else 'paper',
                'strategy': 'pullback_simple'})
            repo.save_state({'environment': environment, 'strategy': 'pullback_simple',
                             'broker': {'positions': {}, 'orders': {}, 'cash': '100'}})
    # 실계좌 장부가 비어 있어도 다른 장부의 체결을 가져오면 안 된다.
    with closing(Repository(paper_path, backend='sqlite', initialize=False)) as repo:
        repo.import_record('executions', {'id': 'paper-only-fill', 'symbol': 'PAPER_ONLY',
            'side': 'buy', 'qty': '1', 'price': '50',
            'timestamp': datetime.now(timezone.utc).isoformat()}, 'paper-only-fill')
    return live_path, paper_path, administrator


def run_trades(path):
    return AppTest.from_string(
        'from sessionquant.dashboard.session_app import render_dashboard\n'
        f'render_dashboard({str(path)!r}, selected_page="매매 내역")',
        default_timeout=20).run()


def test_empty_live_detail_uses_live_ledger_without_reading_paper_history(ledger_screen, monkeypatch):
    live_path, _, _ = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    opened = []
    original = Repository.__init__

    def connect(repo, path, **kwargs):
        opened.append(str(path))
        original(repo, path, **kwargs)

    monkeypatch.setattr(Repository, '__init__', connect)
    app = run_trades(live_path)
    assert not app.exception
    text = visible_text(app)
    assert '현재 실계좌 전략 장부에서 조회된 주문 기록이 없습니다.' in text
    assert '현재 실계좌 전략 장부에서 조회된 체결 기록이 없습니다.' in text
    assert '모의' not in text and 'PAPER_ONLY' not in text
    assert opened and set(opened) == {str(live_path)}


def test_live_history_filter_miss_is_not_reported_as_empty_ledger(ledger_screen, monkeypatch):
    live_path, _, _ = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    stamp = datetime.now(timezone.utc).isoformat()
    with closing(Repository(live_path, backend='sqlite', initialize=False)) as repo:
        repo.import_record('orders', {'client_id': 'live-order', 'symbol': 'NVDA',
            'side': 'buy', 'status': 'accepted', 'execution_mode': 'live',
            'created_at': stamp}, 'live-order')
        repo.import_record('executions', {'id': 'live-fill', 'client_id': 'live-order',
            'symbol': 'NVDA', 'side': 'buy', 'qty': '0.01', 'price': '140',
            'execution_mode': 'live', 'fill_model_version': 'toss_actual_v1',
            'timestamp': stamp}, 'live-fill')
    app = run_trades(live_path)
    assert not app.exception
    text = visible_text(app)
    assert 'live-fill' in text and '접수 · 체결 확인 중' in text
    assert '증권사 확인 체결' in text and '모의' not in text
    app.text_input(key='trade_symbol').set_value('AAPL').run()
    assert not app.exception
    text = visible_text(app)
    assert '선택한 기간·종목·전략에 맞는 주문 기록이 없습니다.' in text
    assert '선택한 기간·종목·전략에 맞는 체결 기록이 없습니다.' in text
    assert '현재 실계좌 전략 장부에서' not in text
    app.text_input(key='trade_symbol').set_value('').run()
    assert not app.exception and 'live-fill' in visible_text(app)


def test_live_detail_after_logout_never_reads_or_exports_private_history(ledger_screen, monkeypatch):
    from sessionquant.dashboard import shared_read

    live_path, _, administrator = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    app = run_trades(live_path)
    assert not app.exception and app.get('download_button')
    administrator['logged_in'] = False

    def forbidden(*args, **kwargs):
        pytest.fail('로그아웃한 매매 내역 요청은 개인 장부를 조회하면 안 됩니다.')

    monkeypatch.setattr(shared_read, 'read_page', forbidden)
    monkeypatch.setattr(Repository, '__init__', forbidden)
    app.run()
    assert not app.exception
    assert not app.dataframe and not app.get('download_button')
    assert '현재 실계좌 전략 장부에서' not in visible_text(app)


def test_live_order_table_separates_signal_from_safe_broker_rejection(ledger_screen, monkeypatch):
    live_path, _, _ = ledger_screen
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    with closing(Repository(live_path, backend='sqlite', initialize=False)) as repo:
        repo.import_record('orders', {'client_id': 'live-rejected', 'symbol': 'SPCX',
            'side': 'buy', 'status': 'rejected', 'execution_mode': 'live',
            'reason': '눌림목 반등 확인', 'unfilled_reason': 'broker_rejected',
            'broker_rejection': {'stage': 'submission', 'code': 'stock-restricted',
                'http_status': 422, 'message': 'PRIVATE_BROKER_RESPONSE', 'account': 'PRIVATE_ACCOUNT'},
            'created_at': datetime.now(timezone.utc).isoformat()}, 'live-rejected')
    app = run_trades(live_path)
    assert not app.exception
    orders = next(frame.value for frame in app.dataframe if '주문 ID' in frame.value.columns)
    assert orders.iloc[0]['사유'] == '눌림목 반등 확인'
    assert orders.iloc[0]['처리 사유'] == '증권사 주문 거절 · 해당 종목 주문 제한'
    assert 'PRIVATE_' not in visible_text(app)
    assert 'broker_rejected' not in visible_text(app)


@pytest.mark.parametrize('row, expected', [
    ({'status': 'rejected', 'rejection_reason': 'below_minimum_order',
      'broker_rejection': {'stage': 'submission', 'code': 'stock-restricted'}},
     '주문 거절 · 최소 주문 금액 미달'),
    ({'status': 'rejected', 'unfilled_reason': 'broker_rejected'},
     '증권사 주문 거절 · 상세 사유 기록 없음'),
    ({'status': 'rejected', 'lifecycle': [{'order_audit': {'broker_rejection': {
        'stage': 'submission', 'code': 'order-hours-closed'}}}]},
     '증권사 주문 거절 · 주문 접수 시간이 아님'),
    ({'status': 'rejected', 'rejection_reason': 'PRIVATE_ACCOUNT',
      'broker_rejection': {'stage': 'submission', 'code': 'PRIVATE_TOKEN',
                           'message': 'PRIVATE_RESPONSE'}},
     '증권사 주문 거절 · 상세 사유 미확인'),
    ({'status': 'rejected', 'broker_rejection': {'stage': [], 'code': 'PRIVATE_TOKEN'}},
     '증권사 주문 거절 · 상세 사유 기록 없음'),
    ({'status': 'accepted', 'unfilled_reason': 'broker_pending',
      'broker_rejection': {'stage': 'submission', 'code': 'stock-restricted'}},
     '증권사 접수 후 체결 확인 중'),
    ({'status': 'unknown', 'broker_rejection': {'stage': 'submission', 'code': 'stock-restricted'}},
     '증권사 주문 결과 미확인'),
    ({'status': 'filled', 'unfilled_reason': 'broker_rejected'}, '—'),
])
def test_live_processing_reason_does_not_expose_raw_details_or_override_order_status(row, expected):
    from sessionquant.dashboard.trade_reasons import live_order_processing_reason

    assert live_order_processing_reason(row) == expected


@pytest.mark.parametrize('environment, expected', [
    ('PAPER_LOCAL', '모의 장부'), ('LIVE_LOCAL', '실계좌 전략 장부'),
    ('LIVE_GCP', '실계좌 전략 장부'), ('UNKNOWN', '장부'),
])
@pytest.mark.parametrize('kind, label', [('orders', '주문'), ('executions', '체결')])
def test_shared_empty_history_labels_only_the_supplied_environment(environment, expected, kind, label):
    app = AppTest.from_string(
        'from sessionquant.dashboard.trade_pages import trade_page\n'
        f'trade_page([], kind={kind!r}, source_count=0, environment={environment!r})').run()
    assert not app.exception
    assert [item.value for item in app.info] == [f'현재 {expected}에서 조회된 {label} 기록이 없습니다.']
