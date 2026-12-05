"""공개 시스템 화면은 고정된 운영 집계만 읽고 계좌·설정·오류 원문은 조회하지 않는다."""
from pathlib import Path
import re
from time import monotonic

import streamlit as st

from .live_public_data import _count, _execute, _scalar, _stamp
from .retention_panel import KINDS
from .time_display import timestamp


STATES = {
    'UNKNOWN': '미확인', 'READY': '준비 완료', 'COMPLETE': '완료', 'CLEAR': '정리 대상 없음',
    'AVAILABLE': '정상', 'UNAVAILABLE': '확인 필요', 'PARTIAL': '일부 진행',
    'RUNNING': '진행 중', 'COLLECTING': '수집 중', 'WARMUP': '준비 중',
    'PENDING': '대기', 'WAITING': '대기', 'WAITING_WATCHLIST': '감시 목록 대기',
    'RETRY_WAIT': '재시도 대기', 'FAILED': '확인 필요', 'ERROR': '확인 필요',
    'DISABLED': '사용 안 함', 'NO_KEY': '연결 설정 필요', 'NO_CREDIT': '사용 한도 확인 필요',
    'AUTH_ERROR': '인증 확인 필요', 'RATE_LIMIT': '요청 간격 대기', 'TEMPORARY_ERROR': '일시 오류',
    'FETCHED': '수신 완료', 'NO_NEW_ARTICLES': '새 기사 없음',
    'PROVIDER_RATE_LIMITED': '요청 간격 대기', 'PROVIDER_UNAVAILABLE': '공급자 연결 확인 필요',
    'PROVIDER_HTTP_ERROR': '공급자 응답 확인 필요',
}
PROVIDERS = {
    'company_cycle': '기업 뉴스 수집', 'alpaca': 'Alpaca 기업 뉴스',
    'macro:official': '공식 기관 뉴스', 'macro:treasury': '미국 재무부 뉴스',
    'macro:gdelt': 'GDELT 시장 뉴스', 'macro:alpaca': 'Alpaca 시장 뉴스',
    'calendar_cycle': '경제 일정', 'fred_daily': 'FRED 경제 지표',
}
WARMUP_COUNTS = {
    'completed_tasks': '검사를 마친 구간', 'required_tasks': '검사 대상 구간',
    'complete_tasks': '자료가 완전한 구간', 'received_pages': '받은 자료 묶음',
    'reused_history_tasks': '기존 검사 재사용', 'deferred_history_tasks': '재조회 대기 구간',
    'history_ready_count': '과거 자료 준비 종목', 'history_excluded_count': '자료 부족으로 제외',
}


def _expression(repo, path, kind):
    # 경로는 아래 고정 목록으로만 만든다. 외부 키·SQL·원문을 경로로 받아들이지 않는다.
    if not re.fullmatch(r'\$[A-Za-z0-9_.":-]*', path):
        raise ValueError('공개 운영 자료 경로가 올바르지 않습니다.')
    value = f"JSON_EXTRACT(payload,'{path}')"
    mysql = repo.backend == 'mysql'
    raw_type = f'JSON_TYPE({value})' if mysql else f"JSON_TYPE(payload,'{path}')"
    allowed = {
        'count': "('INTEGER','DOUBLE','DECIMAL')" if mysql else "('integer','real')",
        'bool': "('BOOLEAN')" if mysql else "('true','false')",
        'text': "('STRING')" if mysql else "('text')",
    }
    if kind == 'exists':
        expected_type = 'OBJECT' if mysql else 'object'
        return f"CASE WHEN {raw_type}='{expected_type}' THEN 1 ELSE 0 END"
    scalar = f'LEFT(JSON_UNQUOTE({value}),64)' if mysql else f'SUBSTR({value},1,64)'
    return f'CASE WHEN {raw_type} IN {allowed[kind]} THEN {scalar} ELSE NULL END'


def _control(repo, name, fields):
    mysql = repo.backend == 'mysql'
    table, placeholder = ('pq_controls', '%s') if mysql else ('controls', '?')
    where = f'name={placeholder}'
    params = (name,)
    if mysql:
        where = 'namespace=%s AND ' + where
        params = (repo.namespace, name)
    sql = f"SELECT {','.join(_expression(repo, path, kind) for path, kind in fields.values())} FROM {table} WHERE {where} LIMIT 1"
    rows = _execute(repo, sql, params)
    if not rows:
        return {}
    result = {}
    for (key, (_, kind)), raw in zip(fields.items(), rows[0]):
        value = _scalar(raw)
        if kind == 'count':
            result[key] = _count(value)
        elif kind in {'bool', 'exists'}:
            result[key] = None if value is None else value in (True, 1, '1')
        else:
            result[key] = value if isinstance(value, str) else None
    return result


def _state(value):
    return value if value in STATES else 'UNKNOWN'


def _warmup(repo):
    fields = {name: ('$.' + name, 'text') for name in ('status', 'updated_at', 'finished_at', 'cutoff_at')}
    fields.update({name: ('$.' + name, 'count') for name in WARMUP_COUNTS})
    raw = _control(repo, 'startup_data_warmup_v1', fields)
    if not raw:
        return {}
    return {'status': _state(raw['status']), **{name: _stamp(raw[name]) for name in
        ('updated_at', 'finished_at', 'cutoff_at')}, **{name: raw[name] for name in WARMUP_COUNTS}}


def _retention(repo):
    fields = {name: ('$.' + name, 'text') for name in ('status', 'started_at', 'finished_at')}
    fields.update({name: ('$.' + name, 'count') for name in ('scanned', 'deleted')})
    fields['backlog_status'] = ('$.observability.backlog_status', 'text')
    fields['stop_reason'] = ('$.observability.stop_reason', 'text')
    for table in KINDS:
        root = '$.tables.' + table
        for name, path, kind in (
            ('present', '', 'exists'), ('scanned', '.scanned', 'count'), ('deleted', '.deleted', 'count'),
            ('complete', '.complete', 'bool'), ('backlog', '.observation.backlog_status', 'text'),
            ('remaining', '.observation.eligible_rows_min', 'count'), ('exact', '.observation.backlog_exact', 'bool'),
        ):
            fields[table + ':' + name] = (root + path, kind)
    raw = _control(repo, 'data_retention_v1', fields)
    if not raw:
        return {}
    result = {'status': _state(raw['status']), 'started_at': _stamp(raw['started_at']),
        'finished_at': _stamp(raw['finished_at']), 'scanned': raw['scanned'], 'deleted': raw['deleted'],
        'backlog': raw['backlog_status'] if raw['backlog_status'] in {'CLEAR', 'PRESENT'} else 'UNKNOWN',
        'stop_reason': raw['stop_reason'] if raw['stop_reason'] in
            {'ROW_LIMIT', 'TIME_LIMIT', 'QUERY_TIMEOUT', 'PASS_COMPLETE', 'SESSION_COMPLETE'} else 'UNKNOWN', 'tables': []}
    for table, label in KINDS.items():
        if raw[table + ':present'] is not True:
            continue
        result['tables'].append({'name': label, 'scanned': raw[table + ':scanned'],
            'deleted': raw[table + ':deleted'], 'complete': raw[table + ':complete'],
            'backlog': raw[table + ':backlog'] if raw[table + ':backlog'] in {'CLEAR', 'PRESENT'} else 'UNKNOWN',
            'remaining': raw[table + ':remaining'], 'exact': raw[table + ':exact'] is True})
    return result


def _news(repo):
    header = _control(repo, 'session_news_status', {'status': ('$.status', 'text'), 'updated_at': ('$.updated_at', 'text')})
    fields = {}
    for provider in PROVIDERS:
        root = '$."' + provider + '"'
        for name, kind in (('present', 'exists'), ('status', 'text'), ('last_attempt_at', 'text'),
                           ('last_success_at', 'text'), ('calls', 'count'), ('last_count', 'count')):
            fields[provider + ':' + name] = (root + ('.' + name if name != 'present' else ''), kind)
    # 엔진의 종합 상태에 복사된 과거 schedule 대신 수집기가 직접 갱신하는 기록을 쓴다.
    raw = _control(repo, 'news_provider_schedule_v1', fields)
    if not raw and not header:
        return {}
    providers = []
    for provider, label in PROVIDERS.items():
        if raw.get(provider + ':present') is not True:
            continue
        providers.append({'name': label, 'status': _state(raw[provider + ':status']),
            'last_attempt_at': _stamp(raw[provider + ':last_attempt_at']),
            'last_success_at': _stamp(raw[provider + ':last_success_at']),
            'calls': raw[provider + ':calls'], 'last_count': raw[provider + ':last_count']})
    return {'status': _state(header.get('status')), 'updated_at': _stamp(header.get('updated_at')), 'providers': providers}


def _llm(repo):
    raw = _control(repo, 'llm_provider_health', {name: ('$.' + name, 'text') for name in ('code', 'updated_at')})
    return {'status': _state(raw['code']), 'updated_at': _stamp(raw['updated_at'])} if raw else {}


def load_public_system(path):
    """세 초 안에서 고정된 제어 기록 다섯 개를 읽으며 실패 이전의 집계는 보존한다."""
    from sessionquant.local_env import load_local_env
    from sessionquant.database.config import database_backend
    from sessionquant.database.repository import Repository
    from sessionquant.database.dashboard_read import read_budget
    load_local_env(database_only=True)
    data = {'connected': False, 'status': 'UNAVAILABLE', 'loaded': [],
            'warmup': {}, 'retention': {}, 'news': {}, 'llm': {}}
    repo = None
    deadline = monotonic() + 3
    try:
        if database_backend() == 'sqlite' and not Path(path).is_file():
            return data
        repo = Repository(path, initialize=False, dashboard=True)
        with read_budget(repo, seconds=max(.001, deadline - monotonic())):
            for name, read in (('warmup', _warmup), ('retention', _retention), ('news', _news), ('llm', _llm)):
                data[name] = read(repo)
                data['loaded'].append(name)
        data.update(connected=True, status='READY')
    except Exception:
        data.update(connected=bool(data['loaded']), status='PARTIAL' if data['loaded'] else 'UNAVAILABLE')
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass
    return data


@st.cache_data(ttl=15, max_entries=20, show_spinner=False)
def _snapshot(path, *, scope):
    return load_public_system(path)


def read_public_system(path):
    from .shared_read import cache_scope
    return _snapshot(str(path), scope=cache_scope(path))


def _count_label(value, suffix='건'):
    return f'{value:,}{suffix}' if type(value) is int else '미확인'


def _record(data, name):
    if name not in data.get('loaded', []):
        st.info('자료를 조회하지 못했습니다. 다음 갱신 때 다시 확인합니다.')
        return None
    row = data.get(name) or {}
    if not row:
        st.info('아직 저장된 기록이 없습니다.')
        return None
    st.caption('상태: ' + STATES.get(row.get('status'), '미확인') + ' · 마지막 기록 ' +
               timestamp(row.get('updated_at') or row.get('finished_at')))
    return row


def render_public_system(path):
    """기존 시스템 화면의 자료 준비·정리·수집 표 구성을 공개 집계로 채운다."""
    from .version_panel import render_version
    st.header('시스템·설정')
    st.caption('저장된 운영 상태 · 설정 변경은 관리자 로그인 후 가능')
    render_version(st)
    data = read_public_system(path)
    st.subheader('자료 보관·정리')
    report = _record(data, 'retention')
    if report:
        st.write('검사 ' + _count_label(report['scanned'], '행') + ' · 삭제 ' + _count_label(report['deleted'], '행'))
        st.caption({'CLEAR': '이번 관측에서 남은 정리 대상이 없습니다.', 'PRESENT': '정리 대상이 남아 있습니다.'}.get(
            report['backlog'], '남은 정리 대상은 미확인입니다.'))
        stops = {'ROW_LIMIT': '검사 행 수 한도 도달', 'TIME_LIMIT': '검사 시간 한도 도달',
                 'QUERY_TIMEOUT': 'DB 조회 시간 초과 · 정리 미완료', 'PASS_COMPLETE': '이번 검사 순회 종료',
                 'SESSION_COMPLETE': '연속 정리 검사 완료'}
        if report['stop_reason'] in stops:
            st.caption(stops[report['stop_reason']])
        rows = []
        for row in report['tables']:
            remaining = _count_label(row['remaining'], '행')
            if row['remaining'] is None or (row['remaining'] == 0 and not row['exact']):
                remaining = '미확인'
            elif not row['exact']:
                remaining = '최소 ' + remaining
            rows.append({'자료': row['name'], '검사': _count_label(row['scanned'], '행'),
                '이번 삭제': _count_label(row['deleted'], '행'),
                '검사 상태': '순회 완료' if row['complete'] is True else '미완료' if row['complete'] is False else '미확인',
                '남은 정리 대상': remaining})
        if rows:
            st.dataframe(rows, hide_index=True, width='stretch')
        st.caption('순회 완료와 남은 대상 없음은 다릅니다. 미확인은 0이 아니며, 삭제 후 DB 파일 크기가 즉시 줄어드는 것은 아닙니다.')
    st.subheader('자료 준비')
    warmup = _record(data, 'warmup')
    if warmup:
        st.caption('검사 기준 ' + timestamp(warmup['cutoff_at']))
        st.dataframe([{'항목': label, '확인 수': _count_label(warmup[name], '종목' if name.endswith('_count') else '개')}
                      for name, label in WARMUP_COUNTS.items()], hide_index=True, width='stretch')
        st.caption('자료 준비 검사와 현재 전략·주문 조건은 별도로 판단합니다.')
    st.subheader('뉴스 수집 상태')
    news = _record(data, 'news')
    if news:
        rows = [{'공급자·작업': row['name'], '상태': STATES[row['status']],
                 '최근 시도': timestamp(row['last_attempt_at']), '최근 성공': timestamp(row['last_success_at']),
                 '요청 수': _count_label(row['calls']), '최근 기사 수': _count_label(row['last_count'])}
                for row in news['providers']]
        if rows:
            st.dataframe(rows, hide_index=True, width='stretch')
        else:
            st.info('저장된 공통 수집 작업 기록이 아직 없습니다.')
        st.caption('공통 수집 작업의 저장 기록입니다. 종목별 작업과 현재 API 연결 성공 여부는 포함하지 않습니다.')
    st.subheader('AI 연결 상태')
    _record(data, 'llm')
    st.caption('계좌·매매 정보는 관리자 로그인 후 확인합니다. API 키와 원본 오류 메시지는 공개하지 않습니다.')
