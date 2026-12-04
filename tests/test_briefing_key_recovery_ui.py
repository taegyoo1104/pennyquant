"""실제 저장·조회 경로에서 키 복구와 브리핑 진행 상태, 공개 범위를 확인한다."""
import asyncio
from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from sessionquant.dashboard import access
from sessionquant.dashboard.session_app import load_database
from sessionquant.database.repository import Repository
from sessionquant.macro.analysis import BudgetedAnalyzer
from sessionquant.macro.models import LLMSettings
from sessionquant.portfolio.models import FractionalFill
from sessionquant.strategy_explanation import STATE, VIEW, StrategyExplainer, snapshot


NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
PASSWORD = 'briefing-test-password-only'
KEY = 'fixture-key-do-not-display'
PRIVATE = '관리자만 확인할 체결 기록입니다.'
SETTINGS = {'enabled': True, 'regular_session_only': True,
            'min_interval_seconds': 3600, 'max_attempts_per_day': None}


@pytest.fixture
def live_db(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    monkeypatch.setenv('SQ_ENV_FILE', str(tmp_path / 'absent.env'))
    monkeypatch.setenv('SQ_DASHBOARD_ACCESS', 'shared')
    monkeypatch.setenv('SQ_DASHBOARD_ADMIN_HASH', access.password_hash(PASSWORD))
    monkeypatch.setattr(access, '_ATTEMPTS', deque(maxlen=5))
    path = tmp_path / 'live.db'
    repo = Repository(path, backend='sqlite')
    repo.set_control('sessionquant_context', {'environment': 'LIVE_LOCAL',
        'execution_mode': 'live', 'strategy': 'pullback_simple', 'synthetic': False})
    yield path, repo
    repo.close()


def _inputs(now=NOW):
    fill = FractionalFill('fixture-fill', 'fixture-order', 'AAPL', 'buy', Decimal('.1'),
        Decimal('100'), Decimal('0'), now, fill_model_version='toss_actual_v1', execution_mode='live')
    engine = SimpleNamespace(selection_frame=None, _lab_rows=[], strategy='pullback_simple',
        synthetic=False, broker=SimpleNamespace(execution_mode='live', fills=[fill]))
    return snapshot(engine, None, now)


def _response(data):
    sections = {name: {'text': PRIVATE if name == 'trades' else '저장된 근거에 따른 설명입니다.',
                      'evidence_ids': [data[name][0]['id']]}
                for name in ('market', 'strategy', 'trades')}
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(sections)}}],
            'usage': {'prompt_tokens': 300, 'completion_tokens': 100}}


def _home(path, *, authenticated=True):
    script = ('import streamlit as st\n'
              'from sessionquant.dashboard.session_app import render_dashboard\n')
    if authenticated:
        script += ('from sessionquant.dashboard.access import login\n'
                   f'assert login(st.session_state, {PASSWORD!r})\n')
    script += f'render_dashboard({str(path)!r}, selected_page="대시보드", panel="news")\n'
    app = AppTest.from_string(script).run(timeout=10)
    assert not app.exception
    return app


def _text(app):
    return '\n'.join(str(item.value) for name in ('markdown', 'caption', 'info', 'warning', 'error')
                     for item in getattr(app, name))


def _assert_private_status(path, expected):
    data = load_database(path, page='대시보드', panel='news')
    assert data.connected and data.error is None
    assert data.strategy_explanation['status'] == expected
    return data.strategy_explanation


async def test_key_recovery_reaches_stored_generating_then_home_success_without_public_leak(live_db, monkeypatch):
    path, repo = live_db
    clock, calls = [NOW], []
    entered, release = asyncio.Event(), asyncio.Event()
    data = _inputs()

    async def handler(request):
        calls.append(request)
        entered.set()
        await release.wait()
        return httpx.Response(200, json=_response(data))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        missing = BudgetedAnalyzer(repo, LLMSettings(briefing_separate_schedule=True),
            api_key='', client=client, clock=lambda: clock[0], environment='LIVE_LOCAL')
        result = await StrategyExplainer(repo, missing, SETTINGS).refresh(data, clock[0])
        assert result['status'] == 'NO_KEY' and not calls
        # 이전 버전이 실제 전송 없이 남긴 한 시간 예약까지 복구 대상으로 확인한다.
        repo.set_control(STATE, {'day': NOW.date().isoformat(), 'attempts': 0,
            'last_attempt_at': NOW.isoformat()})
        repo.set_control(VIEW, {**result, 'briefing_separate_schedule': True,
            'next_attempt_at': (NOW + timedelta(hours=1)).isoformat()})
        initial = _text(_home(path))
        assert 'AI 연결 설정이 필요합니다.' in initial
        assert '다음 요청 가능' not in initial
        clock[0] += timedelta(minutes=1)
        restored = BudgetedAnalyzer(repo, LLMSettings(briefing_separate_schedule=True),
            api_key=KEY, client=client, clock=lambda: clock[0], environment='LIVE_LOCAL')
        task = asyncio.create_task(StrategyExplainer(repo, restored, SETTINGS).refresh(data, clock[0]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            _assert_private_status(path, 'GENERATING')
            generating = _text(_home(path))
            assert 'AI 브리핑을 생성하고 있습니다.' in generating
            assert 'AI 연결 설정이 필요합니다.' not in generating
            assert '다음 요청 가능' not in generating and KEY not in generating
            release.set()
            completed = await asyncio.wait_for(task, timeout=2)
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert completed['status'] == 'SUCCEEDED' and len(calls) == 1
        _assert_private_status(path, 'SUCCEEDED')
        success = _text(_home(path))
        assert PRIVATE in success and 'AI 브리핑을 생성하고 있습니다.' not in success
        assert KEY not in success and 'AI 연결 설정이 필요합니다.' not in success
        assert len(repo.recent('llm_calls', limit=10)) == 1
        assert not repo.all('orders') and not repo.all('executions')

    def private_read_forbidden(*args, **kwargs):
        pytest.fail('로그인 전에는 계좌·브리핑 저장 자료를 읽으면 안 됩니다.')

    monkeypatch.setattr('sessionquant.dashboard.session_app.load_database', private_read_forbidden)
    anonymous = _text(_home(path, authenticated=False))
    assert '공개 시장 정보' in anonymous
    assert PRIVATE not in anonymous and KEY not in anonymous
    assert '<h3>AI 브리핑</h3>' not in anonymous


async def test_generating_preserves_last_success_in_actual_home(live_db):
    path, repo = live_db
    clock, calls = [NOW], []
    data = _inputs()
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(request):
        calls.append(request)
        if len(calls) == 2:
            entered.set()
            await release.wait()
        return httpx.Response(200, json=_response(data))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        analyzer = BudgetedAnalyzer(repo, LLMSettings(briefing_separate_schedule=True),
            api_key=KEY, client=client, clock=lambda: clock[0], environment='LIVE_LOCAL')
        service = StrategyExplainer(repo, analyzer, SETTINGS)
        saved = deepcopy(await service.refresh(data, clock[0]))
        assert saved['status'] == 'SUCCEEDED'
        clock[0] += timedelta(hours=1)
        changed = deepcopy(data)
        changed['as_of'] = clock[0].isoformat()
        changed['market'][0]['meaning'] = '새 분석을 기다리는 변경된 기록입니다.'
        task = asyncio.create_task(service.refresh(changed, clock[0]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            pending = _assert_private_status(path, 'GENERATING')
            assert pending['last_success'] == saved
            displayed = _text(_home(path))
            assert PRIVATE in displayed
            assert 'AI 브리핑을 생성하고 있습니다.' in displayed
            assert '이전 분석 시점의 설명입니다.' in displayed
            assert '새 분석 대기 · AI 브리핑을 생성' not in displayed
            assert KEY not in displayed
        finally:
            release.set()
            await asyncio.wait_for(task, timeout=2)
        assert len(calls) == 2 and not repo.all('orders') and not repo.all('executions')


@pytest.mark.parametrize('status', ['NO_KEY', 'GENERATING', 'RETRY_WAIT'])
def test_home_status_uses_safe_message_and_only_meaningful_retry_time(live_db, status):
    path, repo = live_db
    secret_error = 'raw-provider-error-with-fixture-secret'
    repo.set_control(VIEW, {'status': status, 'as_of': NOW.isoformat(),
        'briefing_separate_schedule': status != 'RETRY_WAIT',
        'next_attempt_at': (NOW + timedelta(hours=1)).isoformat(),
        'error': secret_error, 'api_key': KEY})
    displayed = _text(_home(path))
    expected = {'NO_KEY': 'AI 연결 설정이 필요합니다.',
        'GENERATING': 'AI 브리핑을 생성하고 있습니다.',
        'RETRY_WAIT': '이전 AI 요청의 재시도 간격을 기다립니다.'}[status]
    assert expected in displayed
    assert ('다음 요청 가능' in displayed) == (status == 'RETRY_WAIT')
    assert secret_error not in displayed and KEY not in displayed


@pytest.mark.parametrize('key_wait', ['llm_key_missing', 'llm_key_format'])
def test_fresh_regular_news_queue_explains_key_wait_without_raw_error(monkeypatch, key_wait):
    from sessionquant.dashboard import news_queue_panel

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(news_queue_panel, 'datetime', Clock)
    status = {'analysis_queue': {'updated_at': NOW.isoformat(), 'day': '2026-12-04',
        'pending': 3, 'key_wait': key_wait, 'api_key': KEY, 'error': '원본 공급자 오류'}}
    app = AppTest.from_string('from sessionquant.dashboard.news_queue_panel import render_news_queue\n'
                             f'render_news_queue({status!r})').run()
    assert not app.exception
    displayed = _text(app)
    assert 'AI 연결 설정 대기 · 분석 대기 3건' in displayed
    assert '기사 유효기간이 남은 뉴스는 대기 목록에 보관' in displayed
    assert '키 설정 적용 후 정규장에 순차 분석' in displayed
    assert KEY not in displayed and '원본 공급자 오류' not in displayed and key_wait not in displayed


@pytest.mark.parametrize('now,age,key_wait,title,detail', [
    (NOW, 901, 'llm_key_missing', '마지막 뉴스 준비 기록', '보유·집중 종목과 최신 뉴스'),
    (NOW - timedelta(hours=2), 0, 'llm_key_missing', '장전 뉴스 준비', '장전에는 수집·저장·중복 정리'),
    (NOW + timedelta(hours=6), 0, 'llm_key_missing', '정규장 분석 대기', '정규장 밖에서는 새 AI 분석'),
    (NOW, 0, None, '뉴스 순차 분석', '보유·집중 종목과 최신 뉴스'),
    (NOW, 0, 'unknown-provider-error', '뉴스 순차 분석', '보유·집중 종목과 최신 뉴스'),
])
def test_news_key_wait_does_not_override_other_phases_or_stale_records(now, age, key_wait, title, detail):
    from sessionquant.dashboard.news_queue_panel import queue_summary

    status = {'analysis_queue': {'updated_at': (now - timedelta(seconds=age)).isoformat(),
        'pending': 3, 'key_wait': key_wait}}
    result = queue_summary(status, now)
    assert result['title'] == title and detail in result['detail']
    assert 'AI 연결 설정 대기' not in result['title']
    assert 'unknown-provider-error' not in json.dumps(result, ensure_ascii=False)
