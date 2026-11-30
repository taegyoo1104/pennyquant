"""선택한 집중 종목의 저장된 판단 근거와 하루 분봉만 조회한다."""
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
from html import escape

import streamlit as st

from ..market.bars import session_bounds
from ..market.close_display import closed_market, completed_session, day_key
from ..market.history import record_id, decode_history, SOURCE
from ..models import utc
from .assessment_status import assessment_freshness, assessment_records
from .detail_read import DetailTooLarge, exact_record
from .time_display import timestamp


@st.cache_data(ttl=30, max_entries=64, show_spinner=False)
def read_chart(path, symbol, day, scope):
    """종목을 선택한 경우에만 거래일 하나를 읽는다. 전체 분봉 검색은 하지 않는다."""
    from ..database.repository import Repository
    from ..database.dashboard_read import read_budget
    try:
        with closing(Repository(path, initialize=False, dashboard=True)) as repo:
            with read_budget(repo, seconds=3):
                record = exact_record(repo, 'market_history_sessions', record_id(symbol, day))
        return {'status':'OK', 'record':record}
    except DetailTooLarge:
        return {'status':'TOO_LARGE'}
    except Exception:
        # 실패도 잠시 공유해 자동 갱신·동시 방문자가 같은 느린 조회를 반복하지 않는다.
        return {'status':'UNAVAILABLE'}


def chart_points(record, symbol, bounds, now):
    """수신 공백과 해소되지 않은 분봉 충돌은 빈 구간으로 남긴다."""
    if not record:
        return []
    if (record.get('symbol') != symbol or record.get('session') != day_key(bounds)
            or record.get('source') != SOURCE or record.get('price_adjustment') != 'raw'):
        raise ValueError('종목·거래일이 맞는 분봉 기록인지 확인이 필요해요.')
    rows = record.get('bars')
    if not isinstance(rows, list) or len(rows) > 1600:
        raise DetailTooLarge('분봉 기록이 화면 조회 한도를 넘었어요.')
    from ..market.candle_revisions import selected_version
    groups = defaultdict(list)
    for bar in decode_history(symbol, record):
        if (bounds[0] < bar.timestamp <= min(bounds[1], now) and bar.timestamp <= bar.received_at <= now
                and not bar.timestamp.second and not bar.timestamp.microsecond):
            groups[bar.timestamp].append(bar)
    selected = (selected_version(group, now) for group in groups.values())
    return sorted(((bar.timestamp, bar.close) for bar in selected if bar is not None), key=lambda row: row[0])


def chart_html(points, symbol, bounds):
    """하루 전체의 가로축을 유지하고 확인된 분봉의 종가만 이어 그린다."""
    if not points:
        return '<p>이 거래일에 저장된 분봉이 없어요. 받지 못한 구간은 채우지 않아요.</p>'
    width, height = 600, 180
    low, high = min(p for _, p in points), max(p for _, p in points)
    span = high-low or max(high*.001, .01)
    segments, part, previous, dots = [], [], None, []
    for at, price in points:
        x = 10+(width-20)*(at-bounds[0]).total_seconds()/(bounds[1]-bounds[0]).total_seconds()
        y = 12+(height-24)*(high-price)/span
        if previous is not None and at-previous != timedelta(minutes=1):
            segments.append(part)
            part = []
        part.append(f'{x:.2f},{y:.2f}')
        dots.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="2" fill="#55dec5"><title>'
                    +escape(timestamp(at)+f' · ${price:,.2f}')+'</title></circle>')
        previous = at
    segments.append(part)
    lines = ''.join('<polyline fill="none" stroke="#55dec5" stroke-width="2" points="'+' '.join(part)+'"/>'
                    for part in segments if len(part) > 1)
    return ('<div style="min-width:0"><div style="display:flex;justify-content:space-between;font-size:.8rem">'
            f'<span>수신 구간 최고 ${high:,.2f}</span><span>최저 ${low:,.2f}</span></div>'
            f'<svg style="width:100%;height:auto;display:block" viewBox="0 0 {width} {height}" role="img" '
            'aria-label="'+escape(symbol, quote=True)+' 정규장 1분봉 종가">'+lines+''.join(dots)+'</svg>'
            '<div style="display:flex;justify-content:space-between;font-size:.8rem"><span>'
            +timestamp(bounds[0])+'</span><span>'+timestamp(bounds[1])+'</span></div></div>')


def assessment_rows(saved):
    """저장된 세 조건만 표시하며 새로운 전략 판단을 계산하지 않는다."""
    labels = {'trend':'상승 · 15분봉의 상승 흐름', 'correction':'조정 · 1~4개 봉의 눌림',
              'rebound':'반등 · 직전 고가 위에서 5분봉 마감'}
    checks = saved.get('checks')
    checks = {r['key']:r for r in checks if isinstance(r, dict) and isinstance(r.get('key'), str)
              and r['key'] in labels} if isinstance(checks, list) else {}
    return [{'조건':label, '저장된 평가':('충족' if checks[key]['passed'] else '미충족')
             if key in checks and type(checks[key].get('passed')) is bool else '기록 없음'}
            for key, label in labels.items()]


def render_symbol_details(data, cards, path, *, now):
    """비선택 상태에서는 추가 DB 연결도 만들지 않는다."""
    if not cards:
        return
    options = {card['symbol']:card for card in cards[:10]}
    key = 'home_symbol_detail'
    if st.session_state.get(key) not in {'', *options}:
        st.session_state[key] = ''
    symbol = st.selectbox('종목 자세히 보기', ['', *options], key=key,
                          format_func=lambda value: value+' · '+options[value].get('name', '') if value else '종목을 선택하세요')
    if not symbol:
        return
    card = options[symbol]
    saved = assessment_records(data.context.get('strategy_lab')).get(symbol, {})
    evidence = assessment_freshness(saved, now=now)
    with st.container(border=True):
        st.markdown('**'+symbol+' · '+card.get('name', '')+'**')
        st.write(card['title']+' · '+card['explanation'])
        st.caption(evidence['evaluation_label']+' · 한국시간 기준')
        if not card.get('stage_fresh'):
            st.caption('아래는 마지막으로 저장된 평가예요. 현재 매수 가능 상태를 뜻하지 않아요.')
        for row in assessment_rows(saved):
            st.write(row['조건']+' · **'+row['저장된 평가']+'**')
        st.caption('평가에 사용한 5분봉 '+evidence['five_label']+' · 15분봉 '+evidence['fifteen_label'])
        from .status_labels import blocker_summary
        blockers = saved.get('blockers')
        if isinstance(blockers, list) and blockers:
            st.info('매수 보류 이유 · '+blocker_summary(blockers, limit=3))
        st.caption('전략 조건을 충족해도 잔고·보유 한도·시세 상태에 따라 주문이 보류될 수 있어요.')
        bounds = completed_session(now) if closed_market(now) else session_bounds(now)
        if not bounds:
            st.info('거래일을 확인할 수 없어 차트를 표시하지 못했어요.')
            return
        st.markdown('**'+day_key(bounds)+' 미국 거래일 · 1분봉 종가**')
        try:
            from .shared_read import cache_scope
            result = read_chart(str(path), symbol, day_key(bounds), cache_scope(path))
            if result['status'] == 'TOO_LARGE':
                raise DetailTooLarge()
            if result['status'] != 'OK':
                raise TimeoutError()
            points = chart_points(result['record'], symbol, bounds, utc(now))
            st.markdown(chart_html(points, symbol, bounds), unsafe_allow_html=True)
            if points:
                st.caption(f'저장된 {len(points)}개 분봉 · 빠진 구간은 선으로 잇지 않아요. 차트는 최대 30초 간격으로 다시 조회해요.')
        except DetailTooLarge:
            st.info('저장된 분봉이 커서 이번 차트 조회는 생략했어요. 종목 판단 요약은 위에서 볼 수 있어요.')
        except Exception:
            st.info('분봉 차트를 불러오지 못했어요. 다른 화면은 계속 이용할 수 있고, 잠시 후 다시 선택해 확인할 수 있어요.')
