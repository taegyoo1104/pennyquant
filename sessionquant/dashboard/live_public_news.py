"""공개 뉴스 탭은 시장 기사와 제한된 처리 집계만 읽는다."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic

import streamlit as st

from .live_public_data import (
    MAX_NEWS, SENTIMENTS, _analyses, _count, _execute, _expression, _news,
    _scalar, _stamp, _text, _url,
)
from .load_plan import NEWS_SECTIONS
from .time_display import timestamp

TOPICS = {
    'us_monetary_policy': '미국 통화정책', 'inflation_and_employment': '물가·고용',
    'trade_and_tariffs': '무역·관세', 'export_controls': '수출 규제',
    'geopolitical_conflict': '지정학 갈등', 'oil_supply_disruption': '원유 공급',
    'financial_system_risk': '금융 안정', 'technology_regulation': '기술 규제',
}
CALL_STATES = frozenset({'REQUESTED', 'RESPONSE_RECEIVED', 'SUCCEEDED', 'OUTCOME_UNKNOWN',
    'HTTP_FAILED', 'RATE_LIMITED', 'REFUSED', 'INCOMPLETE', 'JSON_PARSE_FAILED',
    'SCHEMA_VALIDATION_FAILED', 'EVIDENCE_MISMATCH', 'BUSINESS_RULE_REJECTED',
    'CACHE_HIT', 'SKIPPED_PRECHECK'})
MAX_AUDIT = 1000


def _rows(repo, table, fields, *, limit, booleans=()):
    """허용된 표의 최근 키 범위에서 지정한 짧은 값만 반환한다."""
    if table not in {'macro_news', 'macro_analysis', 'llm_calls', 'news_ingestions'}:
        raise ValueError('지원하지 않는 공개 뉴스 자료입니다.')
    mysql = repo.backend == 'mysql'
    name = 'pq_' + table if mysql else table
    index = 'FORCE INDEX (ix_namespace_seq)' if mysql else ''
    where, params = ('WHERE namespace=%s', (repo.namespace,)) if mysql else ('', ())
    columns = []
    for path, maximum in fields:
        expression = _expression(repo, 'payload', path, maximum=maximum)
        if path in booleans:
            typed = (f"JSON_TYPE(JSON_EXTRACT(payload,'{path}'))='BOOLEAN'"
                     if mysql else f"JSON_TYPE(payload,'{path}') IN ('true','false')")
            expression = f'CASE WHEN {typed} THEN {expression} ELSE NULL END'
        columns.append(expression)
    sql = f"SELECT {','.join(columns)} FROM {name} {index} {where} ORDER BY seq DESC LIMIT {limit}"
    return [[_scalar(value) for value in row] for row in _execute(repo, sql, params)]


def _macro_news(repo):
    rows = _rows(repo, 'macro_news', (('$.title', 512), ('$.published_at', 64),
        ('$.url', 2048), ('$.topic', 64)), limit=MAX_NEWS)
    return [{'title': _text(title), 'published_at': _stamp(at), 'url': _url(url),
             'topic': topic if topic in TOPICS else 'unknown'}
            for title, at, url, topic in rows if isinstance(title, str) and title.strip()]


def _macro_analyses(repo):
    rows = _rows(repo, 'macro_analysis', (('$.topic', 64), ('$.direction', 32),
        ('$.analyzed_at', 64)), limit=MAX_NEWS)
    return [{'topic': topic if topic in TOPICS else 'unknown',
             'sentiment': direction if direction in SENTIMENTS else 'UNKNOWN', 'analyzed_at': _stamp(at)}
            for topic, direction, at in rows]


def _calls(repo, now):
    # JSON 조건으로 요청 행을 찾으며 오래된 이력을 훑지 않는다. 최신 원본 1,000건만 검사한다.
    rows = _rows(repo, 'llm_calls', (('$.network_attempted', 8), ('$.status', 64),
        ('$.request_started_at', 64), ('$.recorded_at', 64), ('$.input_tokens', 32),
        ('$.output_tokens', 32)), limit=MAX_AUDIT + 1, booleans=('$.network_attempted',))
    complete = len(rows) <= MAX_AUDIT
    visible = []
    cache_hits = 0
    for attempted, status, started, recorded, inputs, outputs in rows[:MAX_AUDIT]:
        at = _stamp(started) or _stamp(recorded)
        if not at or not now - timedelta(hours=24) <= datetime.fromisoformat(at) <= now:
            continue
        if status == 'CACHE_HIT':
            cache_hits += 1
        # SQLite JSON true는 1로 나오며 문자열 'true'는 _scalar에서 bool로 바뀐다.
        if attempted is not True and attempted != '1' and attempted != 1:
            continue
        visible.append({'at': at, 'status': status if status in CALL_STATES else 'UNKNOWN',
                        'input_tokens': _count(inputs), 'output_tokens': _count(outputs)})
    return {'rows': visible[:30], 'attempts': len(visible),
            'succeeded': sum(row['status'] == 'SUCCEEDED' for row in visible),
            'input_tokens': sum(row['input_tokens'] or 0 for row in visible),
            'output_tokens': sum(row['output_tokens'] or 0 for row in visible),
            'tokens_complete': all(row['input_tokens'] is not None and row['output_tokens'] is not None for row in visible),
            'cache_hits': cache_hits, 'complete': complete, 'source_rows': min(len(rows), MAX_AUDIT)}


def _receipts(repo, now):
    rows = _rows(repo, 'news_ingestions', (('$.received_at', 64),), limit=MAX_AUDIT + 1)
    count = 0
    for (value,) in rows[:MAX_AUDIT]:
        at = _stamp(value)
        if at and now - timedelta(hours=24) <= datetime.fromisoformat(at) <= now:
            count += 1
    return {'count': count, 'complete': len(rows) <= MAX_AUDIT}


def load_news_data(path, *, section='기업 뉴스'):
    if section not in NEWS_SECTIONS:
        raise ValueError('지원하지 않는 공개 뉴스 화면입니다.')
    from sessionquant.local_env import load_local_env
    from sessionquant.database.config import database_backend
    from sessionquant.database.repository import Repository
    from sessionquant.database.dashboard_read import read_budget
    load_local_env(database_only=True)
    result = {'connected': False, 'status': 'UNAVAILABLE', 'loaded': [],
              'news': [], 'analyses': [], 'calls': {}, 'receipts': {}}
    if database_backend() == 'sqlite' and not Path(path).is_file():
        return result
    repo = None
    deadline = monotonic() + 3
    try:
        repo = Repository(path, initialize=False, dashboard=True)
        now = datetime.now(timezone.utc)
        if section == '기업 뉴스':
            tasks = (('news', lambda: _news(repo)), ('analyses', lambda: _analyses(repo)))
        elif section == '경제·정치·국제정세':
            tasks = (('news', lambda: _macro_news(repo)), ('analyses', lambda: _macro_analyses(repo)))
        else:
            tasks = (('calls', lambda: _calls(repo, now)), ('receipts', lambda: _receipts(repo, now)))
        for name, operation in tasks:
            with read_budget(repo, seconds=max(.001, deadline - monotonic())):
                result[name] = operation()
            result['loaded'].append(name)
        result.update(connected=True, status='READY')
    except Exception:
        result.update(connected=bool(result['loaded']), status='PARTIAL' if result['loaded'] else 'UNAVAILABLE')
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass
    return result


@st.cache_data(ttl=15, max_entries=20, show_spinner=False)
def _snapshot(path, *, section, scope):
    return load_news_data(path, section=section)


def read_news_data(path, *, section='기업 뉴스'):
    from .shared_read import cache_scope
    return _snapshot(str(path), section=section, scope=cache_scope(path))


def _loaded(data, source):
    return source in data['loaded'] if 'loaded' in data else data.get('status') != 'PARTIAL'


def _count_label(value, complete):
    return str(value) if complete else f'최소 {value}' if value else '미확인'


def render_news_page(data, *, section='기업 뉴스'):
    st.header('뉴스·LLM')
    if section == 'LLM 사용량':
        st.subheader('뉴스 처리 진행 상황')
        calls, receipts = data.get('calls') or {}, data.get('receipts') or {}
        columns = st.columns(4)
        columns[0].metric('기사 수신', _count_label(receipts.get('count', 0), receipts.get('complete')) if _loaded(data, 'receipts') else '미확인')
        columns[1].metric('LLM 요청 시도', _count_label(calls.get('attempts', 0), calls.get('complete')) if _loaded(data, 'calls') else '미확인')
        columns[2].metric('응답 검증 통과', _count_label(calls.get('succeeded', 0), calls.get('complete')) if _loaded(data, 'calls') else '미확인')
        columns[3].metric('캐시 재사용', _count_label(calls.get('cache_hits', 0), calls.get('complete')) if _loaded(data, 'calls') else '미확인')
        st.caption('최근 24시간 · 최신 수신·처리 기록 각 1,000건 안에서 확인합니다. 이전 기록은 전체 누계에 포함되지 않을 수 있습니다.')
        if not calls.get('complete') or not receipts.get('complete'):
            st.info('표시한 건수는 확인된 최소 수량입니다. 미확인은 0건이 아닙니다.')
        st.subheader('LLM 사용량')
        columns = st.columns(3)
        complete = calls.get('complete') and calls.get('tokens_complete')
        columns[0].metric('입력 토큰', _count_label(calls.get('input_tokens', 0), complete) if _loaded(data, 'calls') else '미확인')
        columns[1].metric('출력 토큰', _count_label(calls.get('output_tokens', 0), complete) if _loaded(data, 'calls') else '미확인')
        columns[2].metric('비용·예산', '비공개')
        st.caption('비용·충전 잔액·예산은 관리자 로그인 후 확인합니다.')
        labels = {'SUCCEEDED': '검증 통과', 'REQUESTED': '요청 중', 'RESPONSE_RECEIVED': '응답 수신',
                  'OUTCOME_UNKNOWN': '결과 미확인', 'HTTP_FAILED': '연결 실패', 'RATE_LIMITED': '요청 제한'}
        rows = [{'시각': timestamp(row['at']), '처리 결과': labels.get(row['status'], '확인 필요'),
                 '입력 토큰': row['input_tokens'], '출력 토큰': row['output_tokens']} for row in calls.get('rows', [])]
        if rows:
            st.dataframe(rows, hide_index=True, width='stretch')
        elif _loaded(data, 'calls'):
            st.info('확인한 최근 범위에 생성 요청이 없습니다.' if calls.get('complete') else '최근 범위에서는 요청을 찾지 못했습니다. 이전 요청은 미확인입니다.')
        else:
            st.info('처리 기록을 조회하지 못했습니다. 다음 갱신 때 다시 확인합니다.')
        return
    macro = section == '경제·정치·국제정세'
    st.subheader('경제·정치·국제정세 분석' if macro else '기업 뉴스 분석')
    st.caption('저장된 기사 분류 · 계좌를 포함한 개인별 AI 브리핑은 관리자 로그인 후 확인합니다.')
    labels = {'POSITIVE': '긍정', 'BULLISH': '긍정', 'NEGATIVE': '부정', 'BEARISH': '부정',
              'NEUTRAL': '중립', 'MIXED': '혼재', 'UNKNOWN': '미확인'}
    rows = [{('주제' if macro else '종목'): TOPICS.get(row.get('topic'), '기타·미확인') if macro else row['symbol'],
             '분류': labels.get(str(row.get('sentiment', '')).upper(), '미확인'),
             '분석 시각': timestamp(row.get('analyzed_at'))} for row in data.get('analyses', [])]
    if rows:
        st.dataframe(rows, hide_index=True, width='stretch')
    else:
        st.info('저장된 뉴스 분석이 아직 없습니다.' if _loaded(data, 'analyses') else '뉴스 분석을 조회하지 못했습니다. 다음 갱신 때 다시 확인합니다.')
    st.subheader('수집한 경제·정치·국제정세 뉴스' if macro else '수집한 기업·시장 뉴스')
    if not data.get('news'):
        st.info('공개할 뉴스 기록이 아직 없습니다.' if _loaded(data, 'news') else '뉴스 기록을 조회하지 못했습니다. 다음 갱신 때 다시 확인합니다.')
    for row in data.get('news', []):
        with st.container(border=True):
            st.text(row['title'])
            subject = TOPICS.get(row.get('topic'), '기타·미확인') if macro else ' · '.join(row.get('symbols', []))
            st.caption(subject+' · '+timestamp(row.get('published_at')))
            if row.get('url'):
                st.link_button('기사 원문', row['url'])
    if macro:
        st.caption('검색 결과와 기사 분류는 사건 확정의 증거가 아닙니다. 원문 출처·공개 시각·독립 검증을 함께 확인하세요.')
