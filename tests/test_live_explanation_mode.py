"""브리핑의 실행 구분과 확인된 체결만 표시하는 경계를 검증한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.database.repository import Repository
from sessionquant.dashboard.explanation_panel import explanation_text
from sessionquant.macro.analysis import BudgetedAnalyzer
from sessionquant.portfolio.broker import PaperBroker
from sessionquant.portfolio.models import FractionalFill
from sessionquant.strategy_explanation import STATE, VIEW, VERSION, StrategyExplainer, fingerprint, snapshot


NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)


def _inputs(mode='live', *, filled=True):
    fills = [FractionalFill('fill-1', 'order-1', 'AAPL', 'buy', Decimal('.1'),
        Decimal('100'), Decimal('0'), NOW,
        execution_mode=mode, fill_model_version='toss_actual_v1' if mode == 'live' else 'market_v2')] if filled else []
    broker = PaperBroker() if mode == 'paper' else SimpleNamespace(execution_mode=mode)
    broker.fills = fills
    return snapshot(SimpleNamespace(selection_frame=None, _lab_rows=[], strategy='pullback_simple',
        synthetic=False, broker=broker), None, NOW)


def _sections(data, trade_text='AAPL 0.1주가 100.00달러에 체결된 기록입니다.'):
    return {name: {'text': trade_text if name == 'trades' else '저장된 근거에 따른 설명입니다.',
                   'evidence_ids': [data[name][0]['id']]}
            for name in ('market', 'strategy', 'trades')}


def _response(data, trade_text):
    return {'choices': [{'finish_reason': 'stop',
        'message': {'content': json.dumps(_sections(data, trade_text), ensure_ascii=False)}}],
        'usage': {'prompt_tokens': 300, 'completion_tokens': 100}}


def _view(data, text='AAPL 0.1주가 100.00달러에 체결된 기록입니다.'):
    return {'status': 'SUCCEEDED', 'as_of': NOW.isoformat(), 'generated_at': NOW.isoformat(),
            'facts': data, 'sections': _sections(data, text), 'prompt_version': VERSION}


@pytest.mark.parametrize('mode', ['paper', 'live'])
def test_snapshot_records_broker_mode_and_fill_evidence(mode):
    data = _inputs(mode)
    assert data['execution_mode'] == mode
    assert data['trades'][0]['execution_mode'] == mode
    assert data['trades'][0]['fill_model_version'] == ('toss_actual_v1' if mode == 'live' else 'market_v2')


@pytest.mark.parametrize('mode', [None, 'unknown', {'mode': 'live'}])
def test_broker_mode_unknown_never_inferred_from_fill_or_other_context(mode):
    engine = SimpleNamespace(selection_frame=None, strategy='pullback_simple', synthetic=False,
        execution_mode='live', broker=SimpleNamespace(execution_mode=mode, fills=[]))
    data = snapshot(engine, None, NOW)
    assert data['execution_mode'] == 'unknown'
    assert data['trades'] == [{'id': 'trades:none', 'status': 'NO_RECORDED_FILLS'}]


@pytest.mark.parametrize('mode,filled,text', [
    ('live', True, 'AAPL 0.1주의 증권사 확인 체결 기록이 있습니다.'),
    ('paper', True, 'AAPL 0.1주의 모의매매 체결 기록이 있습니다.'),
    ('live', False, '입력 시점에 기록된 체결이 없습니다.'),
])
async def test_audited_mock_request_distinguishes_actual_paper_and_no_fills(tmp_path, mode, filled, text):
    data, calls = _inputs(mode, filled=filled), []

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        system, user = body['messages']
        assert 'Only a recorded fill' in system['content']
        assert 'fill_model_version=toss_actual_v1' in system['content']
        assert 'An approved or submitted order is not a fill' in system['content']
        assert 'Korean Paper trading demonstration' not in system['content']
        sent = json.loads(user['content'])
        assert sent == data and sent['execution_mode'] == mode
        return httpx.Response(200, json=_response(data, text))

    repo = Repository(tmp_path / 'mode.db', backend='sqlite')
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: NOW)
            result = await StrategyExplainer(repo, analyzer, {'enabled': True}).refresh(data, NOW)
        assert result['status'] == 'SUCCEEDED' and len(calls) == 1
        assert result['prompt_version'] == VERSION and result['facts'] == data
        assert result['role'] == 'EXPLANATION_ONLY' and result['live_orders_enabled'] is False
        assert len(repo.recent('llm_calls', 10)) == 1
        assert not repo.all('orders') and not repo.all('executions')
    finally:
        repo.close()


@pytest.mark.parametrize('text', ['AAPL 모의매매 체결입니다.', 'AAPL 모의 체결 기록입니다.',
                                 'AAPL 종이 거래 기록입니다.', 'AAPL paper trading execution.'])
async def test_live_paper_claim_is_rejected_without_writing_trade(tmp_path, text):
    data = _inputs()
    repo = Repository(tmp_path / 'wrong-mode.db', backend='sqlite')
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=_response(data, text)))) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: NOW)
            result = await StrategyExplainer(repo, analyzer, {'enabled': True}).refresh(data, NOW)
        assert result['status'] == 'INVALID_RESPONSE'
        assert result['validation_error_code'] == 'EXECUTION_MODE_MISMATCH'
        assert result['failed_field'] == 'trades' and 'sections' not in result
        assert not repo.all('orders') and not repo.all('executions')
    finally:
        repo.close()


def _display(view, mode, monkeypatch):
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'local')
    environment = 'LIVE_LOCAL' if mode == 'live' else 'PAPER_LOCAL'
    script = ('from sessionquant.dashboard.session_app import DashboardData\n'
              'from sessionquant.dashboard.operations_overview import render_home_news\n'
              'from sessionquant.dashboard.explanation_panel import render_explanation\n'
              f'view = {view!r}\n'
              f'data = DashboardData(context={{"environment": {environment!r}, "execution_mode": {mode!r}, '
              f'"strategy": "pullback_simple"}}, strategy_explanation=view)\n'
              'render_home_news(data)\n'
              f'render_explanation(view, execution_mode={mode!r})\n')
    app = AppTest.from_string(script).run(timeout=10)
    assert not app.exception
    return app, '\n'.join(str(e.value) for e in app.markdown)


@pytest.mark.parametrize('mode,heading,expander', [
    ('live', '최근 실계좌 체결', '실계좌 체결'), ('paper', '최근 모의매매', '모의 체결')])
def test_home_and_detail_heading_follow_current_mode_without_database_reads(mode, heading, expander, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('저장된 브리핑 표시 중 DB를 다시 읽으면 안 됩니다.')

    monkeypatch.setattr(Repository, 'get_control', forbidden)
    monkeypatch.setattr(Repository, 'recent', forbidden)
    view = _view(_inputs(mode))
    original = deepcopy(view)
    app, text = _display(view, mode, monkeypatch)
    assert heading in text and view['sections']['trades']['text'] in text
    assert any(e.label == 'AI 설명 · 시장 / 전략 판단 / '+expander for e in app.expander)
    assert view == original


@pytest.mark.parametrize('fallback', [False, True])
def test_old_live_briefing_mode_unknown_is_not_relabeled_as_actual(fallback, monkeypatch):
    facts = _inputs()
    del facts['execution_mode']
    view = _view(facts, 'AAPL 모의매매 매수 완료 기록입니다.')
    view.pop('prompt_version')
    if fallback:
        view = {'status': 'GENERATING', 'as_of': NOW.isoformat(), 'last_success': view}
    original = deepcopy(view)
    app, text = _display(view, 'live', monkeypatch)
    assert '이전 브리핑의 모의·실계좌 구분을 확인할 수 없어' in text
    assert '모의매매 매수 완료' not in text and '실계좌 매수 완료' not in text
    assert '저장된 근거에 따른 설명입니다.' in text
    assert '저장된 AI 원문' in '\n'.join(e.value for e in app.caption)
    assert view == original


@pytest.mark.parametrize('mode', ['live', 'paper'])
def test_explicit_absent_fills_never_present_ai_invented_execution(mode, monkeypatch):
    view = _view(_inputs(mode, filled=False), 'AAPL 매수 체결을 완료했습니다.')
    _, text = _display(view, mode, monkeypatch)
    assert '입력 기준 시점에 기록된 체결이 없습니다.' in text
    assert '매수 체결을 완료했습니다.' not in text


@pytest.mark.parametrize('rows', [None, [], [{'id': 'fill:unconfirmed', 'execution_mode': 'live'}],
    [{'id': 'fill:paper', 'execution_mode': 'paper', 'fill_model_version': 'market_v2'}]])
def test_live_missing_or_unverified_fill_evidence_is_not_an_actual_fill(rows):
    facts = _inputs()
    facts['trades'] = rows
    view = {'facts': facts, 'sections': {'trades': {'text': 'AAPL 체결 완료.'}}}
    assert '증권사 확인 체결을 검증할 수 없습니다.' in explanation_text(view, 'trades', execution_mode='live')


async def test_new_prompt_version_does_not_bypass_existing_hourly_reservation(tmp_path, monkeypatch):
    from sessionquant import strategy_explanation
    repo = Repository(tmp_path / 'interval.db', backend='sqlite')
    data = _inputs()
    with monkeypatch.context() as legacy:
        legacy.setattr(strategy_explanation, 'VERSION', 'strategy-explanation-v4')
        old_key = fingerprint(data)
    assert fingerprint(data) != old_key
    last = (NOW - timedelta(minutes=10)).isoformat()
    repo.set_control(STATE, {'day': NOW.date().isoformat(), 'attempts': 1,
        'last_attempt_at': last, 'last_attempt_kind': 'generation', 'success_key': old_key})
    repo.set_control(VIEW, {**_view(data), 'input_hash': old_key, 'prompt_version': 'strategy-explanation-v4'})
    calls, clock = [], [NOW]

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_response(data, '증권사 확인 체결 기록입니다.'))

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: clock[0])
            service = StrategyExplainer(repo, analyzer, {'enabled': True, 'min_interval_seconds': 3600})
            assert await service.refresh(data, NOW) is None and not calls
            assert repo.get_control(STATE)['last_attempt_at'] == last
            assert repo.get_control(STATE)['attempts'] == 1
            assert repo.get_control(VIEW)['prompt_version'] == 'strategy-explanation-v4'
            clock[0] += timedelta(minutes=50)
            result = await service.refresh(data, clock[0])
        assert len(calls) == 1 and result['status'] == 'SUCCEEDED'
        assert result['prompt_version'] == VERSION
        assert repo.get_control(STATE)['attempts'] == 2
    finally:
        repo.close()
