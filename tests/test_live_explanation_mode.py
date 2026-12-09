"""뉴스 브리핑에서 실계좌·모의매매 정보를 제외하는 경계를 검증한다."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest

from sessionquant.database.repository import Repository
from sessionquant.macro.analysis import BudgetedAnalyzer
from sessionquant.portfolio.broker import PaperBroker
from sessionquant.portfolio.models import FractionalFill
from sessionquant.strategy_explanation import STATE, VIEW, VERSION, StrategyExplainer, fingerprint, snapshot


NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)


def _inputs(mode='live', *, filled=True):
    fills = [FractionalFill('private-fill', 'private-order', 'AAPL', 'buy', Decimal('.1'),
        Decimal('100'), Decimal('0'), NOW,
        execution_mode=mode, fill_model_version='toss_actual_v1' if mode == 'live' else 'market_v2')] if filled else []
    broker = PaperBroker() if mode == 'paper' else SimpleNamespace(execution_mode=mode)
    broker.fills = fills
    return snapshot(SimpleNamespace(selection_frame=None, _lab_rows=[], strategy='pullback_simple',
        synthetic=False, broker=broker), None, NOW)


def _sections(data):
    return {'market': {'text': '입력된 최근 분석 뉴스가 없어 시장 상황을 판단할 수 없습니다.',
                       'evidence_ids': [data['market'][0]['id']]}}


def _response(sections):
    return {'choices': [{'finish_reason': 'stop',
        'message': {'content': json.dumps(sections, ensure_ascii=False)}}],
        'usage': {'prompt_tokens': 300, 'completion_tokens': 100}}


def _view(data):
    return {'status': 'SUCCEEDED', 'as_of': NOW.isoformat(), 'generated_at': NOW.isoformat(),
            'facts': data, 'sections': _sections(data), 'prompt_version': VERSION}


@pytest.mark.parametrize('mode, filled', [('paper', True), ('live', True), ('live', False)])
def test_snapshot_does_not_include_mode_fills_or_strategy(mode, filled):
    data = _inputs(mode, filled=filled)
    assert set(data) == {'as_of', 'synthetic', 'market'}
    assert 'private-fill' not in json.dumps(data)
    assert data == _inputs('paper', filled=False)


@pytest.mark.parametrize('mode', ['paper', 'live'])
async def test_audited_request_contains_news_only_and_does_not_write_orders(tmp_path, mode):
    data, calls = _inputs(mode), []
    # 예전 입력을 전달해도 브리핑 요청에는 계좌나 매매 사실이 포함되지 않아야 한다.
    legacy = {**data, 'execution_mode': mode, 'strategy_name': 'private-strategy',
              'strategy': [{'checks': ['private-condition']}],
              'trades': [{'id': 'private-fill', 'price': '123.45', 'realized_pnl': '67.89'}],
              'account_seq': 12345, 'cash': 'private-balance'}
    original = deepcopy(legacy)

    def handler(request):
        calls.append(request)
        body = json.loads(request.content)
        system, user = body['messages']
        sent = json.loads(user['content'])
        assert sent == data
        assert 'news' in system['content'].lower()
        assert all(secret not in request.content.decode() for secret in
                   ('private-strategy', 'private-condition', 'private-fill', 'private-balance'))
        return httpx.Response(200, json=_response(_sections(data)))

    repo = Repository(tmp_path / 'mode.db', backend='sqlite')
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: NOW)
            result = await StrategyExplainer(repo, analyzer, {'enabled': True}).refresh(legacy, NOW)
        assert result['status'] == 'SUCCEEDED' and len(calls) == 1
        assert result['prompt_version'] == VERSION and result['facts'] == data
        assert set(result['sections']) == {'market'}
        assert result['role'] == 'EXPLANATION_ONLY' and result['live_orders_enabled'] is False
        call = repo.recent('llm_calls', 1)[0]
        assert call['source_kind'] == 'strategy_snapshot'  # 기존 브리핑 예산 구분은 유지한다.
        assert not repo.all('orders') and not repo.all('executions')
        assert legacy == original
    finally:
        repo.close()


@pytest.mark.parametrize('extra', ['strategy', 'trades', 'place_order'])
async def test_non_news_response_sections_are_rejected_without_trade(tmp_path, extra):
    data = _inputs()
    sections = _sections(data)
    sections[extra] = {'text': '매수 체결입니다.', 'evidence_ids': ['private-fill']}
    repo = Repository(tmp_path / 'extra.db', backend='sqlite')
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=_response(sections)))) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: NOW)
            result = await StrategyExplainer(repo, analyzer, {'enabled': True}).refresh(data, NOW)
        assert result['status'] == 'INVALID_RESPONSE'
        assert result['validation_error_code'] == 'SCHEMA_MISMATCH'
        assert 'sections' not in result
        assert not repo.all('orders') and not repo.all('executions')
    finally:
        repo.close()


async def test_news_summary_must_reference_supplied_news_evidence(tmp_path):
    data = _inputs()
    sections = _sections(data)
    sections['market']['evidence_ids'] = ['fill:not-news']
    repo = Repository(tmp_path / 'evidence.db', backend='sqlite')
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json=_response(sections)))) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: NOW)
            result = await StrategyExplainer(repo, analyzer, {'enabled': True}).refresh(data, NOW)
        assert result['status'] == 'INVALID_RESPONSE'
        assert result['failed_field'] == 'market'
        assert not repo.all('orders') and not repo.all('executions')
    finally:
        repo.close()


async def test_news_only_prompt_upgrade_preserves_existing_hourly_reservation(tmp_path, monkeypatch):
    from sessionquant import strategy_explanation
    repo = Repository(tmp_path / 'interval.db', backend='sqlite')
    data = _inputs()
    with monkeypatch.context() as legacy:
        legacy.setattr(strategy_explanation, 'VERSION', 'strategy-explanation-v5')
        old_key = fingerprint(data)
    assert fingerprint(data) != old_key
    last = (NOW - timedelta(minutes=10)).isoformat()
    repo.set_control(STATE, {'day': NOW.date().isoformat(), 'attempts': 1,
        'last_attempt_at': last, 'last_attempt_kind': 'generation', 'success_key': old_key})
    old_view = {**_view(data), 'input_hash': old_key, 'prompt_version': 'strategy-explanation-v5'}
    old_view['sections']['strategy'] = {'text': '이전 전략 설명'}
    old_view['sections']['trades'] = {'text': '이전 매매 설명'}
    repo.set_control(VIEW, old_view)
    calls, clock = [], [NOW]

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=_response(_sections(data)))

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            analyzer = BudgetedAnalyzer(repo, api_key='fixture-key', client=client, clock=lambda: clock[0])
            service = StrategyExplainer(repo, analyzer, {'enabled': True, 'min_interval_seconds': 3600})
            assert await service.refresh(data, NOW) is None and not calls
            assert repo.get_control(STATE)['last_attempt_at'] == last
            assert repo.get_control(STATE)['attempts'] == 1
            assert repo.get_control(VIEW)['prompt_version'] == 'strategy-explanation-v5'
            clock[0] += timedelta(minutes=50)
            result = await service.refresh(data, clock[0])
        assert len(calls) == 1 and result['status'] == 'SUCCEEDED'
        assert result['prompt_version'] == VERSION and set(result['sections']) == {'market'}
        assert repo.get_control(STATE)['attempts'] == 2
    finally:
        repo.close()
