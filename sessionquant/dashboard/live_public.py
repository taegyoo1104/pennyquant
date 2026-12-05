"""공통 카드와 탐색을 사용하되 공개 화면에는 시장 전용 DTO만 전달한다."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from html import escape

import streamlit as st

from ..models import utc
from .home_cards import STAGES, focus_cards_html
from .live_public_data import PUBLIC_PAGES, read_public_data
from .time_display import timestamp


BENCHMARK_NAMES = {'SPY': 'S&P 500', 'QQQ': '나스닥 100', 'SOXX': '미국 반도체 ETF'}
PRIVATE_NOTICE = '관리자 로그인 후 확인할 수 있습니다.'


def _source_loaded(data, source):
    """조회에 실패한 빈 값과 조회를 마친 실제 0건을 구분한다."""
    if 'loaded' in data:
        return source in data['loaded']
    return data.get('status') != 'PARTIAL'


def _number(value, *, price=False):
    try:
        number = Decimal(str(value))
        if isinstance(value, bool) or not number.is_finite():
            return '—'
        return f'${number:,.2f}' if price else f'{number:+.2f}%'
    except (InvalidOperation, TypeError, ValueError):
        return '—'


def _fresh(at, *, now=None):
    try:
        return 0 <= ((now or datetime.now(timezone.utc))-utc(at)).total_seconds() <= 120
    except (ValueError, TypeError, AttributeError):
        return False


def _section(title, description=''):
    st.markdown('<div class="sq-section"><h2>'+escape(title)+'</h2><p>'+
                escape(description)+'</p></div>', unsafe_allow_html=True)


def public_focus_cards(rows):
    """주문 차단 사유나 보유 여부를 공통 카드에 섞지 않는다."""
    cards = []
    for row in rows:
        title, explanation, steps = STAGES.get(row.get('stage'),
            ('분석 기록 확인 필요', '확인된 분석 단계가 준비되면 표시해요.', ('pending',)*3))
        fresh = _fresh(row.get('price_at'))
        change = row.get('change_pct')
        cards.append({'symbol': row['symbol'], 'name': row.get('name', ''),
            'price': _number(row.get('price'), price=True), 'price_kind': row.get('price_kind', '관측가'),
            'price_status': '최근 수신' if fresh else '이전 가격' if row.get('price') else '수신 대기',
            'price_fresh': fresh, 'time_label': timestamp(row.get('price_at')),
            'change': _number(change), 'change_tone': 'gain' if change and change > 0 else 'loss' if change and change < 0 else 'flat',
            'change_help': '표시 가격의 전일 대비' if change is not None else '전일 기준가 미확인',
            'title': title, 'explanation': explanation,
            'evaluation_label': '최근 판단 '+timestamp(row.get('evaluated_at')) if row.get('evaluated_at') else '분석 기록 대기',
            'steps': [{'label': label, 'state': state} for label, state in zip(('상승', '조정', '반등'), steps)]})
    return cards


def _benchmarks(rows, *, available=True):
    from .home_benchmarks import benchmark_cards_html
    _section('시장 흐름', '참고용 · 매수 조건과 별개')
    cards = []
    for row in rows[:3]:
        points = [(datetime.fromtimestamp(t/1000, timezone.utc), Decimal(str(price)))
                  for t, price in row.get('points', [])]
        segments = row.get('segments') or [None]*len(points)
        segments = [value if type(value) is int else -(index+1) for index, value in enumerate(segments)]
        if len(segments) != len(points):
            # 구간 정보가 맞지 않으면 연결선을 만들지 않고 각 관측값을 분리한다.
            segments = list(range(len(points)))
        fresh = _fresh(row.get('price_at'))
        reference = Decimal(str(row['reference'])) if row.get('reference') else None
        change = row.get('change_pct')
        cards.append({'symbol': row['symbol'], 'name': BENCHMARK_NAMES.get(row['symbol'], '시장 참고 ETF'),
            'price': _number(row.get('price'), price=True), 'price_kind': '수신 체결가',
            'price_status': '최근 수신' if fresh else '이전 가격' if row.get('price') else '수신 대기', 'price_fresh': fresh,
            'tone': 'up' if change and change > 0 else 'down' if change and change < 0 else 'flat',
            'reference': reference, 'reference_label': '전 거래일 종가 기준' if reference else '전일 기준가 미확인',
            'change': _number(change) if change is not None else '전일 대비 미확인', 'time_label': timestamp(row.get('price_at')),
            'points': points, 'segments': segments, 'chart_kind': 'session_trade',
            'trend_status': '저장된 수신 가격 · 1분 간격' if points else '차트 수신 대기'})
    if cards:
        st.markdown(benchmark_cards_html(cards), unsafe_allow_html=True)
    elif available:
        st.info('저장된 시장 참고 가격이 아직 없습니다.')
    else:
        st.info('시장 참고 가격을 조회하지 못했습니다. 다음 갱신 때 다시 확인합니다.')


def _focus(rows, *, heading='집중 감시'):
    _section(heading, '가격과 전략 단계를 한눈에')
    cards = public_focus_cards(rows)
    # 전체 감시 목록에서도 열 개 단위로 공통 카드 배치를 유지한다.
    for start in range(0, max(len(cards), 1), 10):
        st.markdown(focus_cards_html(cards[start:start+10]), unsafe_allow_html=True)
    st.caption('눌림목 전략 · 상승 → 잠시 조정 → 반등 확인 순서로 살펴봅니다. 분석 단계는 보유 여부나 주문 허가를 뜻하지 않습니다.')


def _home(data):
    focused = [row for row in data.get('focus', []) if row.get('focused') is True][:10]
    controls = st.columns(2)
    controls[0].button('매매 시작', disabled=True, key='public-start', type='primary', width='stretch')
    controls[1].button('전체 매도', disabled=True, key='public-stop', width='stretch')
    st.caption('매매 시작·청산은 왼쪽 메뉴의 관리자 로그인 후 사용할 수 있습니다.')
    with st.container(key='home_metrics'):
        summary = st.columns(6)
        latest = max((row.get('price_at') or '' for row in data.get('focus', [])), default='')
        summary[0].metric('시세', '최근 수신' if _fresh(latest) else '저장 기록' if latest else '수신 대기')
        summary[0].caption(timestamp(latest) if latest else '시세 수신을 기다려요.')
        summary[1].metric('종목', f'{len(focused)}개 관찰')
        summary[1].caption('아래 카드에서 전략 진행을 확인하세요.')
        for column, label in zip(summary[2:], ('전략 총자산', '매수 가능 금액', '일간 수익률', '총 수익률')):
            column.metric(label, '비공개')
            column.caption('로그인 후 확인')
    _benchmarks(data.get('benchmarks', []), available=_source_loaded(data, 'benchmarks'))
    _focus(focused)
    _section('보유 종목', '증권사 체결을 확인한 전략 보유분')
    st.info('보유 종목은 '+PRIVATE_NOTICE)
    _section('매매 기록', '증권사에서 확인한 주문·체결')
    st.info('실제 주문·체결 기록은 '+PRIVATE_NOTICE)


def _strategy(data):
    st.header('전략·백테스트')
    st.caption('저장된 분석 단계와 검증 결과를 확인합니다.')
    st.subheader('눌림목 전략')
    st.write('상승 흐름을 확인한 뒤 잠시 조정받는 구간을 기다리고, 확정된 봉의 반등을 살펴봅니다.')
    for column, (name, description) in zip(st.columns(3), (
        ('1. 상승', '먼저 상승 추세가 형성됐는지 확인합니다.'),
        ('2. 조정', '상승 이후 잠시 쉬어 가는 가격 흐름을 관찰합니다.'),
        ('3. 반등', '완료된 봉으로 반등을 확인한 뒤 주문 조건을 별도로 검사합니다.'),
    )):
        with column, st.container(border=True):
            st.markdown('**'+name+'**')
            st.write(description)
    _focus([row for row in data.get('focus', []) if row.get('focused') is True][:10], heading='현재 전략 단계')
    st.subheader('백테스트')
    from .overview import render_research_report
    # 로그인 상태에서 올린 보고서를 로그아웃 후 그대로 보여주지 않는다.
    render_research_report(widget_prefix='public_')
    st.caption('과거 데이터 검증은 실제 계좌 성과와 구분합니다.')
    st.subheader('전략 성과')
    st.info('실제 계좌의 자산과 수익률은 '+PRIVATE_NOTICE)


def _news(data, *, section='기업 뉴스'):
    from .live_public_news import render_news_page
    render_news_page(data, section=section)


def _home_news(data):
    _section('뉴스·AI 요약', '저장된 기업 뉴스와 기사 분류')
    complete = all(_source_loaded(data, name) for name in ('news', 'analyses'))
    if not complete:
        st.info('뉴스·AI 자료 일부를 조회하지 못했습니다. 조회가 끝난 자료부터 표시하며 다음 갱신 때 다시 확인합니다.')
    labels = {'POSITIVE': '긍정', 'BULLISH': '긍정', 'NEGATIVE': '부정', 'BEARISH': '부정',
              'NEUTRAL': '중립', 'MIXED': '혼재', 'UNKNOWN': '미확인'}
    analyses = data.get('analyses', [])[:5]
    if analyses:
        st.caption(' · '.join(row['symbol']+' '+labels.get(row.get('sentiment'), '미확인') for row in analyses))
    for row in data.get('news', [])[:3]:
        with st.container(border=True):
            st.text(row['title'])
            st.caption(' · '.join(row.get('symbols', []))+' · '+timestamp(row.get('published_at')))
            if row.get('url'):
                st.link_button('기사 원문', row['url'])
    if complete and not analyses and not data.get('news'):
        st.info('새 뉴스와 분석 기록이 준비되면 표시합니다.')
    st.caption('계좌·보유·매매 정보를 반영한 개인별 AI 브리핑은 관리자 로그인 후 확인합니다.')


def render_live_public(path, *, selected_page=None, selected_panel=None, auto_refresh=True):
    """공개 자료만 읽으며 로그인 전후에도 공통 탐색·카드·차트를 유지한다."""
    from .overview import style
    style()
    st.session_state['dashboard_raw_data'] = False
    st.session_state.pop('_sq_live_private_view', None)
    st.caption('공개 시장 정보 · 계좌와 매매 내역은 관리자 로그인 후 확인')
    if selected_page is None:
        if st.session_state.get('live_public_page') not in PUBLIC_PAGES:
            st.session_state['live_public_page'] = PUBLIC_PAGES[0]
        page = st.radio('화면', PUBLIC_PAGES, horizontal=True, key='live_public_page')
    else:
        page = selected_page
    if page not in PUBLIC_PAGES or page == '매매 내역':
        st.header('매매 내역')
        st.info('실제 주문·체결 기록은 '+PRIVATE_NOTICE)
        return
    if page == '대시보드':
        from .labels import market_hours_label
        from .session_hours import session_hours_html
        now = datetime.now(timezone.utc)
        st.markdown('<div class="sq-hero"><div><h1>SESSIONQUANT</h1><p>'+
            escape(market_hours_label(now))+'</p></div><span class="sq-pill">실계좌</span></div>', unsafe_allow_html=True)
        st.markdown(session_hours_html(now), unsafe_allow_html=True)

    news_section = '기업 뉴스'
    if page == '뉴스·LLM':
        from .load_plan import NEWS_SECTIONS
        news_section = st.radio('확인할 뉴스', tuple(NEWS_SECTIONS), horizontal=True, key='live_public_news_section')

    @st.fragment(run_every=15 if auto_refresh else None)
    def market_view():
        try:
            if page == '시장·종목':
                from .live_public_market import render_public_market
                render_public_market(path, panel=selected_panel)
                return
            if page == '시스템·설정':
                from .live_public_system import render_public_system
                render_public_system(path)
                return
            if page == '뉴스·LLM':
                from .live_public_news import read_news_data
                data = read_news_data(path, section=news_section)
            else:
                data = read_public_data(path, page=page)
            if not data.get('connected'):
                st.info('공개 시장 자료를 준비하고 있습니다. 잠시 후 다시 확인해 주세요.')
                return
            if data.get('status') == 'PARTIAL':
                st.info('조회가 끝난 시장 자료부터 표시합니다. 나머지는 다음 갱신 때 확인합니다.')
            if page == '대시보드':
                _home(data)
            elif page == '전략·백테스트':
                _strategy(data)
            elif page == '뉴스·LLM':
                _news(data, section=news_section)
            st.caption('저장 기록 기준'+(' · 최근 갱신 '+timestamp(data['updated_at']) if data.get('updated_at') else ''))
        except Exception:
            # 예외 원문·SQL·연결 정보는 익명 화면이나 다운로드에 보내지 않는다.
            st.info('공개 시장 자료를 준비하고 있습니다. 잠시 후 다시 확인해 주세요.')

    market_view()
    if page == '대시보드':
        @st.fragment(run_every=60 if auto_refresh else None)
        def news_view():
            try:
                data = read_public_data(path, page='뉴스·LLM')
                if data.get('connected'):
                    _home_news(data)
                else:
                    _section('뉴스·AI 요약', '저장된 기업 뉴스와 기사 분류')
                    st.info('뉴스 기록을 준비하고 있습니다. 다음 갱신 때 다시 확인합니다.')
            except Exception:
                st.info('뉴스 기록을 준비하고 있습니다. 다음 갱신 때 다시 확인합니다.')
        news_view()
