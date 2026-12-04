"""키 준비 전 미호출은 뉴스 실패 한도를 소모하지 않으며 실제 재시도 제한은 유지한다."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from sessionquant.database.repository import Repository
from sessionquant.macro.analysis import BudgetedAnalyzer
from sessionquant.macro.service import NewsPipeline
from sessionquant.models import NewsEvent, jsonable
from sessionquant.news.analysis_queue import NewsAnalysisQueue, STATE
from sessionquant.news.intake import archive


NOW = datetime(2026, 12, 4, 15, 30, tzinfo=timezone.utc)


@pytest.fixture
def repo(tmp_path):
    value = Repository(tmp_path / 'news-key.db', backend='sqlite')
    yield value
    value.close()


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


class Empty:
    status = []
    events = []
    include_alpaca = False

    async def fetch(self, *args, **kwargs):
        return []

    async def refresh(self, *args, **kwargs):
        return []

    async def aclose(self):
        pass


def article():
    return NewsEvent('alpaca:key-recovery', ('AAPL',), 'Company product update',
        NOW - timedelta(minutes=2), NOW - timedelta(minutes=1), 'Publisher',
        'https://example.test/product', 'Company announced updated product details.', True, False)


def enqueue(repo, queue, clock):
    value = article()
    receipt = archive(repo, jsonable(value), provider='alpaca', ticker='AAPL')
    queue.enqueue(receipt, kind='company', ticker='AAPL', now=clock())


def response():
    result = {'ticker': 'AAPL', 'events': [{'type': 'OTHER', 'status': 'CONFIRMED',
        'company_impact': 'NEUTRAL', 'shareholder_impact': 'NEUTRAL', 'importance': 'LOW',
        'dilution_risk': False, 'evidence': 'Company announced updated product details.'}],
        'overall_sentiment': 'NEUTRAL', 'confidence': 0.8, 'requires_verification': True,
        'missing_information': [], 'reason': '기록된 제품 발표이며 재무 영향은 미확인입니다.'}
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(result)}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 100}}


def pipeline(repo, clock, analyzer):
    return NewsPipeline(repo, analyzer=analyzer, company_service=Empty(), official_client=Empty(),
        treasury_client=Empty(), gdelt_client=Empty(), fred_client=Empty(), clock=clock,
        regular_session_analysis=True)


@pytest.mark.parametrize('key,reason', [('', 'llm_key_missing'), ('invalid\nkey', 'llm_key_format')])
async def test_pipeline_keeps_news_without_key_then_restart_analyzes_once(repo, key, reason):
    clock, requests = Clock(), []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json=response())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        analyzer = BudgetedAnalyzer(repo, api_key=key, client=client, clock=clock)
        original = pipeline(repo, clock, analyzer)
        try:
            enqueue(repo, original.analysis_queue, clock)
            for _ in range(4):
                status = await original.refresh([])
                assert status['analysis_queue']['pending'] == 1
                assert status['analysis_queue']['key_wait'] == reason
                assert not requests and not repo.recent('llm_calls', limit=10)
                assert not repo.recent('news_analysis', limit=10)
                clock.now += timedelta(minutes=15)
            state = repo.get_control(STATE)
            assert next(iter(state['items'].values()))['attempts'] == 0
            assert state['done'] == {} and not state.get('next_batch_at')
        finally:
            await original.aclose()
        restored = pipeline(repo, clock, BudgetedAnalyzer(repo, api_key='fixture', client=client, clock=clock))
        try:
            status = await restored.refresh([])
            assert status['analysis_queue']['pending'] == 0
            assert status['analysis_queue']['counts']['analyzed'] == 1
            assert status['analysis_queue']['key_wait'] is None
            assert len(requests) == 1
            saved = repo.recent('news_analysis', limit=1)[0]
            assert not saved['error'] and len(saved['llm_call_ids']) == 1
            assert not repo.all('orders') and not repo.all('executions')
        finally:
            await restored.aclose()


@pytest.mark.parametrize('reason', ['llm_key_missing', 'llm_key_format'])
async def test_direct_queue_key_failure_does_not_exhaust_attempts(repo, reason):
    clock = Clock()
    queue = NewsAnalysisQueue(repo, clock=clock, version='test')
    enqueue(repo, queue, clock)

    async def missing(*args):
        return reason

    for _ in range(4):
        await queue.drain(missing)
        clock.now += timedelta(minutes=15)
    state = repo.get_control(STATE)
    assert len(state['items']) == 1 and not state['done']
    assert next(iter(state['items'].values()))['attempts'] == 0
    assert not state['counts'].get('excluded')
    assert queue.snapshot()['key_wait'] == reason


async def test_recovery_clears_key_error_once_before_new_inflight_reservation(repo):
    clock, calls = Clock(), []
    queue = NewsAnalysisQueue(repo, clock=clock, version='test')
    enqueue(repo, queue, clock)
    state = repo.get_control(STATE)
    next(iter(state['items'].values())).update(last_error='llm_key_missing',
        retry_at=(NOW + timedelta(minutes=15)).isoformat())
    repo.set_control(STATE, state)

    async def interrupted(*args):
        calls.append(1)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await queue.drain(interrupted)
    pending = next(iter(repo.get_control(STATE)['items'].values()))
    assert 'last_error' not in pending
    assert pending['retry_at'] == (NOW + timedelta(minutes=15)).isoformat()
    clock.now += timedelta(minutes=5)
    await NewsAnalysisQueue(repo, clock=clock, version='test').drain(interrupted)
    assert len(calls) == 1
    clock.now += timedelta(minutes=10)
    with pytest.raises(asyncio.CancelledError):
        await NewsAnalysisQueue(repo, clock=clock, version='test').drain(interrupted)
    assert len(calls) == 2


async def test_legacy_key_retry_recovers_only_after_existing_batch_interval(repo):
    clock, calls = Clock(), []
    queue = NewsAnalysisQueue(repo, clock=clock, version='test')
    enqueue(repo, queue, clock)
    state = repo.get_control(STATE)
    item = next(iter(state['items'].values()))
    item.update(last_error='llm_key_missing', attempts=2,
                retry_at=(NOW + timedelta(minutes=15)).isoformat())
    state['next_batch_at'] = (NOW + timedelta(minutes=5)).isoformat()
    repo.set_control(STATE, state)

    async def actual_failure(*args):
        calls.append(1)
        return 'llm_invalid_json'

    clock.now += timedelta(minutes=4)
    await queue.drain(actual_failure)
    assert not calls and queue.snapshot()['pending'] == 1
    clock.now += timedelta(minutes=1)
    await queue.drain(actual_failure)
    assert len(calls) == 1 and queue.snapshot()['pending'] == 0
    assert queue.snapshot()['counts']['excluded'] == 1  # 이전 실제 실패 여부를 모르면 횟수를 임의로 초기화하지 않는다.


@pytest.mark.parametrize('reason', ['llm_budget_limit', 'budget_or_provider_cooldown', 'llm_in_progress'])
async def test_key_recovery_does_not_release_other_retry_reservations(repo, reason):
    clock, calls = Clock(), []
    queue = NewsAnalysisQueue(repo, clock=clock, version='test')
    enqueue(repo, queue, clock)

    async def blocked(*args):
        calls.append(1)
        return reason

    await queue.drain(blocked)
    clock.now += timedelta(minutes=5)
    await NewsAnalysisQueue(repo, clock=clock, version='test').drain(blocked)
    assert len(calls) == 1 and queue.snapshot()['pending'] == 1
    assert next(iter(repo.get_control(STATE)['items'].values()))['attempts'] == 0


async def test_completed_legacy_keys_stay_deduplicated_after_key_recovery(repo):
    clock, calls = Clock(), []
    queue = NewsAnalysisQueue(repo, clock=clock, version='test')
    enqueue(repo, queue, clock)
    state = repo.get_control(STATE)
    key, item = next(iter(state['items'].items()))
    state['done'][key] = item['expires_at']
    state['items'].clear()
    repo.set_control(STATE, state)
    enqueue(repo, queue, clock)

    async def process(*args):
        calls.append(1)

    await queue.drain(process)
    assert not calls and queue.snapshot()['pending'] == 0
    assert queue.snapshot()['counts']['duplicates'] == 1


async def test_missing_key_wait_still_expires_old_articles(repo):
    clock = Clock()
    queue = NewsAnalysisQueue(repo, clock=clock, version='test', company_max_age=1)
    enqueue(repo, queue, clock)
    clock.now += timedelta(hours=1)

    async def forbidden(*args):
        pytest.fail('키가 없는 상태에서 분석을 호출하면 안 됩니다.')

    await queue.drain(forbidden, key_error='llm_key_missing')
    assert queue.snapshot()['pending'] == 0
    assert queue.snapshot()['counts']['expired'] == 1
