"""키 등록 복구, 실제 요청 간격, 저장 중단 경계를 외부 연결 없이 검증한다."""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from sessionquant.database.repository import Repository
from sessionquant.macro.analysis import BudgetedAnalyzer
from sessionquant.macro.budget import CONTROL, BudgetLedger
from sessionquant.macro.models import LLMSettings
from sessionquant.strategy_explanation import STATE, VIEW, StrategyExplainer


NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
CONFIG = {'enabled': True, 'regular_session_only': True,
          'min_interval_seconds': 3600, 'max_attempts_per_day': None}


@pytest.fixture
def repo(tmp_path):
    repository = Repository(tmp_path / 'briefing.db', backend='sqlite')
    yield repository
    assert not repository.all('orders') and not repository.all('executions')
    repository.close()


def inputs(now=NOW, *, changed=False):
    return {'as_of': now.isoformat(), 'synthetic': True, 'strategy_name': 'pullback_simple',
            'market': [{'id': 'market:none', 'status': 'NO_RECENT_ANALYZED_NEWS'}],
            'strategy': [{'id': 'strategy:AAPL', 'symbol': 'AAPL',
                          'blockers': ['changed' if changed else 'simple_rebound_missing']}],
            'trades': [{'id': 'trades:none', 'status': 'NO_RECORDED_FILLS'}]}


def completion(request):
    data = json.loads(json.loads(request.content)['messages'][-1]['content'])
    sections = {name: {'text': '기록된 자료를 설명합니다.', 'evidence_ids': [data[name][0]['id']]}
                for name in ('market', 'strategy', 'trades')}
    return httpx.Response(200, json={
        'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(sections)}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 10}})


def legacy_no_key(repo, *, at=NOW, wrapped=False, attempts=0):
    state = {'day': at.date().isoformat(), 'last_attempt_at': at.isoformat(), 'attempts': attempts}
    attempt = {'status': 'NO_KEY', 'as_of': at.isoformat(), 'llm_call_ids': []}
    view = ({'status': 'PREOPEN', 'previous_attempt': {
        'status': attempt['status'], 'as_of': attempt['as_of']}} if wrapped else attempt)
    repo.set_control(STATE, state)
    repo.set_control(VIEW, view)
    return state


def analyzer(repo, client, clock, *, key='fixture-key', separate=True, **limits):
    owner = BudgetedAnalyzer(repo, LLMSettings(briefing_separate_schedule=separate, **limits),
                             api_key=key, client=client, clock=lambda: clock[0])
    owner.regular_session_only = True
    return owner


async def test_missing_key_does_not_reserve_or_rewrite_each_tick_and_restart_recovers(repo, monkeypatch):
    clock = [NOW]
    calls = []
    writes = []
    original = repo.set_control
    def write(key, value):
        writes.append(key)
        return original(key, value)
    monkeypatch.setattr(repo, 'set_control', write)
    def request(req):
        calls.append(req)
        return completion(req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
        service = StrategyExplainer(repo, analyzer(repo, client, clock, key=''), CONFIG)
        assert (await service.refresh(inputs(), clock[0]))['status'] == 'NO_KEY'
        view = deepcopy(repo.get_control(VIEW))
        writes.clear()
        clock[0] += timedelta(seconds=30)
        assert await service.refresh(inputs(clock[0], changed=True), clock[0]) is None
        assert writes == [] and repo.get_control(VIEW) == view
        assert repo.get_control(STATE) is None and repo.get_control(CONTROL) is None
        assert not repo.all('llm_calls') and calls == [] and 'next_attempt_at' not in view
        restarted = StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG)
        result = await restarted.refresh(inputs(clock[0]), clock[0])
        assert result['status'] == 'SUCCEEDED' and len(calls) == 1
        assert repo.get_control(STATE)['attempts'] == 1


@pytest.mark.parametrize('wrapped', [False, True])
async def test_matching_legacy_missing_key_recovers_immediately(repo, wrapped):
    old = legacy_no_key(repo, wrapped=wrapped, attempts=2)
    clock = [NOW + timedelta(minutes=1)]
    calls = []
    def request(req):
        calls.append(req)
        assert repo.get_control(VIEW)['status'] == 'GENERATING'
        return completion(req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
        result = await StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG).refresh(inputs(clock[0]), clock[0])
    assert result['status'] == 'SUCCEEDED' and len(calls) == 1
    assert repo.get_control(STATE)['attempts'] == old['attempts'] + 1
    assert repo.get_control(STATE)['last_attempt_kind'] == 'generation'
    assert 'fixture-key' not in json.dumps(result)


@pytest.mark.parametrize('difference', ['newer_state', 'generation_marker', 'call_ids', 'missing_time'])
async def test_uncertain_missing_key_view_cannot_bypass_actual_attempt_interval(repo, difference):
    state = legacy_no_key(repo)
    view = repo.get_control(VIEW)
    if difference == 'newer_state':
        state['last_attempt_at'] = (NOW + timedelta(seconds=10)).isoformat()
    elif difference == 'generation_marker':
        state['last_attempt_kind'] = 'generation'
    elif difference == 'call_ids':
        view['llm_call_ids'] = ['existing-request']
    else:
        view.pop('as_of')
    repo.set_control(STATE, state)
    repo.set_control(VIEW, view)
    clock = [NOW + timedelta(minutes=1)]
    def forbidden(req):
        pytest.fail('이전 실제 시도를 구분하지 못하면 간격을 지켜야 합니다.')
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        assert await StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG).refresh(inputs(clock[0]), clock[0]) is None
    assert repo.get_control(STATE) == state
    assert repo.get_control(VIEW)['status'] == 'RETRY_WAIT'


async def test_missing_key_keeps_existing_actual_attempt_and_counter(repo):
    state = {'day': NOW.date().isoformat(), 'last_attempt_at': NOW.isoformat(),
             'last_attempt_kind': 'generation', 'attempts': 4}
    repo.set_control(STATE, state)
    clock = [NOW + timedelta(seconds=30)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
        missing = StrategyExplainer(repo, analyzer(repo, client, clock, key=''), CONFIG)
        assert (await missing.refresh(inputs(clock[0]), clock[0]))['status'] == 'NO_KEY'
        assert repo.get_control(STATE) == state
        recovered = StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG)
        assert await recovered.refresh(inputs(clock[0]), clock[0]) is None
        assert repo.get_control(STATE) == state and not repo.all('llm_calls')


async def test_legacy_key_recovery_keeps_daily_limit(repo):
    state = legacy_no_key(repo, attempts=2)
    clock = [NOW + timedelta(minutes=1)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
        service = StrategyExplainer(repo, analyzer(repo, client, clock), {**CONFIG, 'max_attempts_per_day': 2})
        assert (await service.refresh(inputs(clock[0]), clock[0]))['status'] == 'DAILY_LIMIT'
    assert repo.get_control(STATE) == state and not repo.all('llm_calls')


@pytest.mark.parametrize('limit', ['monthly', 'actual_briefing_interval'])
async def test_legacy_key_recovery_keeps_transactional_budget_limits(repo, limit):
    legacy_no_key(repo, at=NOW + timedelta(minutes=1))
    clock = [NOW + timedelta(minutes=2)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
        owner = analyzer(repo, client, clock, **({'monthly_soft_budget_usd': '0',
                        'monthly_hard_budget_usd': '0'} if limit == 'monthly' else {}))
        if limit != 'monthly':
            await BudgetLedger(repo, owner.settings).reserve('primary', {}, NOW,
                                                             metadata={'source_kind': 'strategy_snapshot'})
        before = deepcopy(repo.get_control(CONTROL))
        result = await StrategyExplainer(repo, owner, CONFIG).refresh(inputs(clock[0]), clock[0])
    assert result['status'] == 'BUDGET_BLOCKED'
    assert result['limit_reason'] == ('MONTHLY_COST_CAP' if limit == 'monthly' else 'BRIEFING_INTERVAL')
    assert repo.get_control(CONTROL) == before and not repo.all('llm_usage')
    if limit != 'monthly':
        assert result['next_attempt_at'] == (NOW + timedelta(hours=1)).isoformat()


@pytest.mark.parametrize('http_status', [200, 503])
@pytest.mark.parametrize('separate', [False, True])
async def test_real_success_and_failure_keep_interval_after_restart(repo, http_status, separate):
    clock = [NOW]
    calls = []
    def request(req):
        calls.append(req)
        return completion(req) if http_status == 200 else httpx.Response(http_status)
    async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
        owner = analyzer(repo, client, clock, separate=separate)
        first = await StrategyExplainer(repo, owner, CONFIG).refresh(inputs(), clock[0])
        assert first['status'] == ('SUCCEEDED' if http_status == 200 else 'FAILED')
        state = deepcopy(repo.get_control(STATE))
        clock[0] += timedelta(minutes=1)
        restarted = StrategyExplainer(repo, analyzer(repo, client, clock, separate=separate), CONFIG)
        assert await restarted.refresh(inputs(clock[0], changed=True), clock[0]) is None
        assert len(calls) == 1 and repo.get_control(STATE) == state
        clock[0] = NOW + timedelta(hours=1)
        assert await restarted.refresh(inputs(clock[0], changed=True), clock[0])
    assert len(calls) == 2 and repo.get_control(STATE)['attempts'] == 2


@pytest.mark.parametrize('at,expected', [(NOW.replace(hour=13), 'PREOPEN'),
    (NOW.replace(hour=22), 'POSTCLOSE'), (NOW + timedelta(days=1), 'SESSION_WAIT')])
async def test_key_recovery_respects_regular_session(repo, at, expected):
    state = legacy_no_key(repo)
    async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
        assert await StrategyExplainer(repo, analyzer(repo, client, [at]), CONFIG).refresh(inputs(at), at) is None
    assert repo.get_control(VIEW)['status'] == expected
    assert repo.get_control(STATE) == state and not repo.all('llm_calls')


async def test_generation_publish_failure_cannot_reuse_matching_old_no_key(repo, monkeypatch):
    legacy_no_key(repo)
    clock = [NOW]
    original = repo.set_control
    def fail_generating(key, value):
        if key == VIEW and value['status'] == 'GENERATING':
            raise OSError('진행 상태 저장 실패')
        return original(key, value)
    monkeypatch.setattr(repo, 'set_control', fail_generating)
    async with httpx.AsyncClient(transport=httpx.MockTransport(completion)) as client:
        owner = analyzer(repo, client, clock)
        with pytest.raises(OSError, match='진행 상태 저장 실패'):
            await StrategyExplainer(repo, owner, CONFIG).refresh(inputs(), clock[0])
        assert repo.get_control(VIEW)['status'] == 'NO_KEY'
        state = deepcopy(repo.get_control(STATE))
        assert state['last_attempt_kind'] == 'generation' and state['attempts'] == 1
        assert not repo.all('llm_calls') and repo.get_control(CONTROL) is None
        monkeypatch.setattr(repo, 'set_control', original)
        clock[0] += timedelta(minutes=1)
        assert await StrategyExplainer(repo, owner, CONFIG).refresh(inputs(clock[0]), clock[0]) is None
        assert repo.get_control(VIEW)['status'] == 'RETRY_WAIT'
        assert repo.get_control(STATE) == state and not repo.all('llm_calls')


@pytest.mark.parametrize('sent', [False, True])
async def test_interrupted_generation_keeps_reservation_and_stops_claiming_active_after_restart(repo, sent):
    clock = [NOW]
    calls = []
    async def interrupted(req=None, **kwargs):
        if sent:
            calls.append(req)
        raise asyncio.CancelledError
    async with httpx.AsyncClient(transport=httpx.MockTransport(interrupted)) as client:
        owner = analyzer(repo, client, clock)
        if not sent:
            owner._adapters['primary'].post = interrupted
        service = StrategyExplainer(repo, owner, CONFIG)
        with pytest.raises(asyncio.CancelledError):
            await service.refresh(inputs(), clock[0])
        assert repo.get_control(VIEW)['status'] == 'GENERATING'
        state = deepcopy(repo.get_control(STATE))
        budget = deepcopy(repo.get_control(CONTROL))
        clock[0] += timedelta(minutes=1)
        restarted = StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG)
        assert await restarted.refresh(inputs(clock[0]), clock[0]) is None
        assert repo.get_control(VIEW)['status'] == 'RETRY_WAIT'
        assert repo.get_control(STATE) == state and repo.get_control(CONTROL) == budget
        assert len(calls) == int(sent)


async def test_current_pending_request_remains_generating_and_preserves_saved_success(repo):
    clock = [NOW]
    entered, release = asyncio.Event(), asyncio.Event()
    async def slow(req):
        entered.set()
        await release.wait()
        return completion(req)
    saved = {'status': 'SUCCEEDED', 'as_of': (NOW - timedelta(hours=2)).isoformat(),
             'input_hash': 'old-facts', 'sections': {'market': {'text': '이전 설명'}}}
    repo.set_control(VIEW, saved)
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        service = StrategyExplainer(repo, analyzer(repo, client, clock), CONFIG)
        task = asyncio.create_task(service.refresh(inputs(), clock[0]))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert repo.get_control(VIEW)['status'] == 'GENERATING'
            assert repo.get_control(VIEW)['last_success'] == saved
            assert await service.refresh(inputs(), clock[0]) is None
            assert repo.get_control(VIEW)['status'] == 'GENERATING'
        finally:
            release.set()
            result = await task
    assert result['status'] == 'SUCCEEDED' and 'last_success' not in result
    assert 'last_success' not in repo.recent('llm_calls', 1)[0]['normalized_result']
