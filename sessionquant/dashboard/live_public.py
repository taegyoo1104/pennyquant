"""로그인 전에는 공개용으로 추린 시장 자료만 표시한다."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import streamlit as st

from .live_public_data import PUBLIC_PAGES, read_public_data
from .time_display import timestamp


STAGE_LABELS = {
    'DATA_WAIT': '분봉 준비 중', 'TREND_MISSING': '상승 대기', 'TREND': '조정 대기',
    'CORRECTION': '반등 대기', 'REBOUND': '반등 확인',
    'TOO_LONG': '새 조정 대기', 'TOO_DEEP': '새 조정 대기',
}
BENCHMARK_NAMES = {'SPY': 'S&P 500 참고 ETF', 'QQQ': '나스닥 100 참고 ETF', 'SOXX': '반도체 참고 ETF'}


def _number(value, *, price=False):
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return '—'
        return f'${number:,.2f}' if price else f'{number:+.2f}%'
    except (InvalidOperation, TypeError, ValueError):
        return '—'


def _benchmarks(rows):
    st.subheader('시장 흐름')
    st.caption('시장 참고용 ETF · 저장된 수신 가격')
    if not rows:
        st.info('저장된 시장 참고 가격이 아직 없습니다.')
        return
    for column, row in zip(st.columns(min(len(rows), 3)), rows[:3]):
        with column, st.container(border=True):
            st.metric(row['symbol'], _number(row.get('price'), price=True))
            st.caption(BENCHMARK_NAMES.get(row['symbol'], '시장 참고'))
            st.caption('가격 기록 ' + timestamp(row.get('price_at')))
            points = [{'시각': timestamp(datetime.fromtimestamp(t / 1000, timezone.utc)), '가격(USD)': price}
                      for t, price in row.get('points', [])]
            if len(points) > 1:
                st.line_chart(points, x='시각', y='가격(USD)', height=180)


def _focus(rows):
    st.subheader('관찰 종목')
    st.caption('상승 → 조정 → 반등의 저장된 분석 단계입니다. 실제 보유나 주문 여부를 뜻하지 않습니다.')
    if not rows:
        st.info('공개할 종목 관찰 기록이 아직 없습니다.')
        return
    columns = st.columns(2)
    for index, row in enumerate(rows):
        with columns[index % 2], st.container(border=True):
            st.markdown('**' + row['symbol'] + '**')
            if row.get('name'):
                st.text(row['name'])
            st.metric('관측 가격', _number(row.get('price'), price=True),
                      _number(row['change_pct']) if row.get('change_pct') is not None else None)
            st.caption('전일 대비 · USD · 가격 기록 ' + timestamp(row.get('price_at')))
            st.write(STAGE_LABELS.get(row.get('stage'), '분석 기록 확인 필요'))
            st.caption('분석 기록 ' + timestamp(row.get('evaluated_at')))


def _strategy():
    st.subheader('눌림목 전략')
    st.write('상승 흐름을 확인한 뒤 잠시 조정받는 구간을 기다리고, 확정된 봉의 반등을 살펴봅니다.')
    for column, (name, description) in zip(st.columns(3), (
        ('1. 상승', '먼저 상승 추세가 형성됐는지 확인합니다.'),
        ('2. 조정', '상승 이후 잠시 쉬어 가는 가격 흐름을 관찰합니다.'),
        ('3. 반등', '완료된 봉으로 반등을 확인한 뒤 주문 조건을 별도로 검사합니다.'),
    )):
        with column, st.container(border=True):
            st.markdown('**' + name + '**')
            st.write(description)
    st.subheader('검증 결과 구분')
    st.write('과거 데이터로 계산한 백테스트, 모의 체결, 실제 계좌 성과는 서로 다른 기록입니다.')
    st.info('현재 공개 화면에는 공개용 백테스트 결과가 등록되어 있지 않습니다. 실제 계좌의 성과는 관리자 로그인 후 확인합니다.')


def _news(rows):
    st.subheader('수집한 기업·시장 뉴스')
    st.caption('저장된 기사 제목과 원문 링크 · 계좌·매매 내용을 포함하는 AI 브리핑은 관리자 화면에서 확인합니다.')
    if not rows:
        st.info('공개할 뉴스 기록이 아직 없습니다.')
    for row in rows:
        with st.container(border=True):
            st.text(row['title'])
            st.caption(' · '.join(row.get('symbols', [])) + ' · ' + timestamp(row.get('published_at')))
            if row.get('url'):
                st.link_button('기사 원문', row['url'])


def _system():
    st.subheader('서비스 안내')
    st.write('시세와 뉴스 수집 → 전략 분석 → 주문 조건 확인 → 증권사 체결 확인 순서로 동작합니다.')
    st.write('이 화면은 서버에 저장된 시장 자료를 조회합니다. 페이지 방문으로 주문이나 AI 분석을 요청하지 않습니다.')
    st.info('계좌·매매 정보, 설정 변경과 상세 운영 진단은 관리자 로그인 후 확인합니다.')


def render_live_public(path, *, selected_page=None, auto_refresh=True):
    """관리자 화면의 원본 데이터·내보내기·제어 위젯을 재사용하지 않는다."""
    from .overview import style
    from .session_hours import session_hours_html
    style()
    st.session_state['dashboard_raw_data'] = False
    st.session_state.pop('_sq_live_private_view', None)
    st.title('SESSIONQUANT')
    st.caption('공개 시장 정보 · 계좌와 매매 내역은 관리자 로그인 후 확인')
    st.markdown(session_hours_html(datetime.now(timezone.utc)), unsafe_allow_html=True)
    if selected_page is not None and selected_page not in PUBLIC_PAGES:
        st.info('계좌·매매 정보는 관리자 로그인 후 확인할 수 있습니다.')
        return
    if selected_page is None:
        if st.session_state.get('live_public_page') not in PUBLIC_PAGES:
            st.session_state['live_public_page'] = PUBLIC_PAGES[0]
        page = st.radio('화면', PUBLIC_PAGES, horizontal=True, key='live_public_page')
    else:
        page = selected_page
    if page == '전략·백테스트':
        _strategy()
        return
    if page == '시스템·설정':
        _system()
        return

    @st.fragment(run_every=15 if auto_refresh else None)
    def market_view():
        try:
            data = read_public_data(path, page=page)
            if not data.get('connected'):
                st.info('공개 시장 자료를 준비하고 있습니다. 잠시 후 다시 확인해 주세요.')
                return
            st.caption('저장 기록 기준' + (' · 최근 갱신 ' + timestamp(data['updated_at'])
                                        if data.get('updated_at') else ''))
            if page == '대시보드':
                _benchmarks(data.get('benchmarks', []))
                _focus([row for row in data.get('focus', []) if row.get('focused') is True][:10])
            elif page == '시장·종목':
                _focus(data.get('focus', []))
            elif page == '뉴스·LLM':
                _news(data.get('news', []))
        except Exception:
            # 예외 원문·SQL·연결 정보는 익명 화면이나 다운로드에 보내지 않는다.
            st.info('공개 시장 자료를 준비하고 있습니다. 잠시 후 다시 확인해 주세요.')

    market_view()
