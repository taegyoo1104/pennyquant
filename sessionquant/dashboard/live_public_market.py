"""공개 시장 세부 탭에서 선택한 비금융 관측값만 표시한다."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import streamlit as st

from ..models import utc
from .live_public_market_data import read_public_market_data
from .time_display import timestamp


STATUS = {'UNKNOWN': '미확인', 'READY': '준비 완료', 'COMPLETE': '완료', 'GOOD': '검증 완료',
    'VERIFIED': '검증 완료', 'PARTIAL': '일부 확보', 'MISSING': '자료 부족', 'STALE': '이전 기록',
    'INCOMPLETE': '자료 부족', 'CONFLICT': '값 재확인 필요', 'INVALID': '확인 필요',
    'WAITING': '대기', 'WARMUP': '준비 중', 'UNVERIFIED': '근거 미확인', 'UNAVAILABLE': '자료 미확인',
    'CALCULATED': '계산 완료', 'REVISION_PENDING': '정정 재확인 중', 'CLOSED': '장 마감',
    'DELAYED': '지연 자료', 'UNKNOWN_LATENCY': '지연 여부 미확인'}
PHASES = {'api_pacing': 'API 호출 간격 대기', 'api_http': 'API 응답 대기', 'api_retry_wait': 'API 재시도 대기',
    'db_query': 'DB 요청·응답', 'db_commit': 'DB 저장 확정', 'json_encode': 'DB 자료 변환',
    'engine_batch': '엔진 판단·저장', 'engine_persist': '엔진 상태 저장', 'history_save': '분봉 합치기·저장',
    'history_load': '과거 분봉 읽기', 'indicators': '매매 지표 계산', 'rvol': 'RVOL 계산',
    'bar_quality': '분봉 품질 검사', 'warmup': '자료 준비', 'watchlist_publish': '감시 목록 저장'}


def _value(value, *, digits=2):
    try:
        number = Decimal(str(value))
        if isinstance(value, bool) or not number.is_finite():
            return '—'
        return f'{number:,.{digits}f}'
    except (ValueError, TypeError, InvalidOperation):
        return '—'


def _status(value):
    return STATUS.get(value, '확인 필요') if value else '미확인'


def _observation(at, limit=120):
    try:
        age = (datetime.now(timezone.utc)-utc(at)).total_seconds()
        return '최근 기록' if 0 <= age <= limit else '이전 기록' if age > limit else '시각 확인 필요'
    except (TypeError, ValueError, AttributeError):
        return '시각 미확인'


def _table(rows, empty):
    if rows:
        st.dataframe(rows, hide_index=True, width='stretch')
    else:
        st.info(empty)


def _quality(data):
    st.subheader('시세·분봉 데이터 품질')
    st.caption('공개 감시 목록의 저장된 평가입니다. 계좌 주문 자격과 보유·미체결 우선순위는 포함하지 않습니다.')
    rows = data['rows']
    columns = st.columns(3)
    columns[0].metric('평가 기록', f'{len(rows)}종목' if rows else '미평가')
    columns[1].metric('최근 평가', str(sum(_observation(row.get('observed_at'), 30) == '최근 기록' for row in rows)) if rows else '—')
    conflicts = [row.get('strategy_conflicting_minutes') for row in rows]
    known = [value for value in conflicts if type(value) in (int, float)]
    columns[2].metric('입력 충돌 확인', f'{sum(value > 0 for value in known)}종목' if known else '미확인')
    _table([{'종목': row['symbol'], '평가 기록': _observation(row.get('observed_at'), 30),
        '당일 분봉 수집': _status(row.get('status')), '전략 확정봉': _status(row.get('strategy_status')),
        '평가 시각': timestamp(row.get('observed_at')), '호가 시각': timestamp(row.get('quote_at')),
        '확정봉 시각': timestamp(row.get('last_closed_at')), '누락 분': row.get('missing_minutes'),
        '정정 충돌 분': row.get('conflicting_minutes'), '전략 입력 충돌 분': row.get('strategy_conflicting_minutes'),
        '5분봉 확보율': _value(row.get('five_coverage')), '15분봉 확보율': _value(row.get('fifteen_coverage')),
        '분봉 수신 지연(초)': _value(row.get('receipt_lag_seconds'))} for row in rows],
        '아직 평가한 공개 감시 종목이 없습니다. 입력 미확인은 매수 허가가 아닙니다.')
    st.caption('확보율 1.00은 평가 당시 필요한 자료를 모두 확보했다는 뜻입니다. 이전 평가를 현재 매수 입력으로 사용하지 않으며 누락·충돌 봉을 임의로 채우지 않습니다.')


def _volume(data):
    st.subheader('감시목록 과거 분봉·RVOL')
    st.caption('현재 눌림목 전략은 거래량 비교를 참고합니다. 계산값과 비교 근거까지 검증한 값은 구분합니다.')
    _table([{'종목': row['symbol'], '계산 상태': _status(row.get('calculation_status')),
        '비교 근거': _status(row.get('status')), '마지막 계산값·참고': _value(row.get('calculated_value')),
        '검증된 비교값·기록': _value(row.get('value')), '관측 기록': _observation(row.get('observed_at')),
        '과거 확보 거래일': row.get('complete_sessions'), '필요 거래일': row.get('required_sessions'),
        '당일 누락 분': row.get('current_missing_minutes'), '계산 기준 시각': timestamp(row.get('cutoff_at')),
        '수신·평가 시각': timestamp(row.get('observed_at')), '저장된 유효 시각': timestamp(row.get('valid_until'))}
        for row in data['rows']], '아직 거래량 비교 기록이 없습니다. 과거와 당일 분봉이 준비되면 표시합니다.')
    st.caption('이 표는 저장된 비교 기록입니다. 유효 시각이 지난 값은 현재 매수 조건을 충족한다는 뜻이 아닙니다.')


def _performance(data):
    st.subheader('처리 속도 확인')
    metrics = data.get('metrics') or {}
    columns = st.columns(2)
    columns[0].metric('전체 수집 시간(초)', _value(metrics.get('elapsed_seconds')))
    columns[1].metric('프로세스 CPU(초)', _value(metrics.get('process_cpu_seconds')))
    st.caption('마지막 수집 '+timestamp(metrics.get('observed_at')))
    _table([{'작업': PHASES.get(row.get('phase'), '기타 측정 작업'), '횟수': row.get('calls'),
        '누적 시간(초)': _value(row.get('seconds')), '최장 시간(초)': _value(row.get('max_seconds'))}
        for row in data['rows']], '처리 시간 측정 기록이 아직 없습니다.')
    st.caption('작업 시간은 서로 포함될 수 있어 합산하지 않습니다. API 응답 시간과 호출 간격·재시도 대기는 별도입니다.')


def _history(data):
    st.subheader('기술 분석 이력과 진입 근거')
    regimes = {'UPTREND': '상승', 'DOWNTREND': '하락', 'SIDEWAYS': '횡보', 'UNKNOWN': '미확인',
               'BULLISH': '상승', 'BEARISH': '하락', 'NEUTRAL': '중립'}
    _table([{'종목': row['symbol'], '분석 시각': timestamp(row.get('observed_at')),
        '전략': '눌림목' if row.get('strategy') == 'pullback_simple' else '기록된 기술 전략',
        '점수': _value(row.get('score')), '시장 방향': regimes.get(row.get('regime'), '미확인')}
        for row in data['rows']], '조회 범위에 기술 분석 이력이 없습니다.')
    st.caption('최근 분석 기록을 최대 50건 표시합니다. 과거 점수는 현재 진입 승인이나 체결을 뜻하지 않습니다.')


def _references(data):
    from .live_public import _benchmarks
    _benchmarks(data.get('benchmarks', []), available='benchmarks' in data.get('loaded', []))
    st.subheader('시장 참고 ETF · 거래 후보 제외')
    _table([{'종목': row['symbol'], '관측 가격(USD)': _value(row.get('current_price')),
        '자료 품질': _status(row.get('quality_status')), '전일 대비(%)·저장 평가': _value(row.get('day_return_pct')),
        '호가 차이(%)': _value(row.get('spread_pct')), '가격 시각': timestamp(row.get('event_at')),
        '관측 시각': timestamp(row.get('observed_at')), '기록 현재성': _observation(row.get('observed_at'))}
        for row in data['rows']], '저장된 시장 참고 ETF 자료가 없습니다.')
    st.caption('시장 참고용이며 거래 후보에서 제외됩니다. 수신 가격과 분석 검증은 별개이고, 시각이 지난 등락률은 현재 평가로 사용하지 않습니다.')


def _watchlist(data):
    st.subheader('감시·집중 종목')
    rows = data['rows']
    columns = st.columns(2)
    columns[0].metric('저장된 감시 목록', f'{len(rows)}종목')
    columns[1].metric('기록된 집중 선정', f"{sum(row.get('focused') is True for row in rows)}종목")
    _table([{'종목': row['symbol'], '선정 순위': row.get('rank'),
        '시가총액(USD)': _value(row.get('market_cap_usd'), digits=0),
        '공급자 시가총액': _value(row.get('market_cap_value'), digits=0), '시가총액 통화': row.get('currency') or '미확인',
        '관측 가격(USD)': _value(row.get('price')), '가격 시각': timestamp(row.get('price_at')),
        '운영 대상': {True: '선정', False: '관찰'}.get(row.get('operating'), '미확인'),
        '집중 분석': {True: '선정', False: '관찰'}.get(row.get('focused'), '미확인'),
        '목록 시각': timestamp(row.get('observed_at'))} for row in rows], '공개 감시 종목 기록이 아직 없습니다.')
    st.caption('저장된 선정 목록입니다. 집중 선정은 실제 보유 여부를 뜻하지 않습니다.')


def _selection(data):
    st.subheader('전략 조건과 매수 판단')
    st.info('상승·조정·반등의 기술 분석은 공개합니다. 자금·보유·미체결을 반영한 주문 승인과 차단 사유는 관리자 로그인 후 확인합니다.')
    stages = {'DATA_WAIT': '분봉 준비 중', 'TREND_MISSING': '상승 대기', 'TREND': '조정 대기',
        'CORRECTION': '반등 대기', 'REBOUND': '반등 확인', 'TOO_LONG': '새 조정 대기', 'TOO_DEEP': '새 조정 대기'}
    def check(value):
        return '통과' if value is True else '미충족' if value is False else '미확인'
    _table([{'종목': row['symbol'], '분석 시각': timestamp(row.get('evaluated_at')),
        '현재성': '현재 평가' if row.get('current') is True else '갱신 대기',
        '전략 단계': stages.get(row.get('stage'), '미확인'),
        '상승 추세': check(row.get('trend')), '조정': check(row.get('correction')), '반등': check(row.get('rebound')),
        '5분봉 기준': timestamp(row.get('five_at')), '15분봉 기준': timestamp(row.get('fifteen_at'))}
        for row in data['rows']], '공개 감시 종목의 전략 평가 기록이 아직 없습니다.')
    st.caption('가격의 상승·조정·반등을 평가한 기록이며 매수 승인·주문 접수·체결과 구분합니다.')


def render_public_market(path, *, panel=None):
    from .load_plan import MARKET_SECTIONS
    panel = panel if panel in MARKET_SECTIONS else '시세·품질'
    st.header('시장·종목')
    data = read_public_market_data(path, panel=panel)
    if not data.get('connected') or panel not in data.get('loaded', []):
        st.info('선택한 시장 자료의 조회가 끝나지 않았습니다. 다음 갱신 때 다시 확인합니다.')
        return
    if data.get('status') == 'PARTIAL':
        st.info('조회가 끝난 자료부터 표시합니다. 나머지는 다음 갱신 때 확인합니다.')
    renderers = {'시세·품질': _quality, '거래량 비교': _volume, '처리 속도': _performance,
                 '분석 이력': _history, '시장 참고': _references, '감시·집중 종목': _watchlist}
    if panel == '매수 판단':
        _selection(data)
    else:
        renderers[panel](data)
