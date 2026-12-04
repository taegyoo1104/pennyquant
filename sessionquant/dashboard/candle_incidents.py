"""전체 봉 이력을 조회하지 않고 범위를 제한한 사고 기록을 표시한다."""
import json


def conflict_rows(event):
    """대표 종목의 작은 진단만 표시하며 추가 분봉 조회를 하지 않는다."""
    from .session_app import timestamp
    from ..market.candle_incidents import revision_details
    fields = {'open':'시가', 'high':'고가', 'low':'저가', 'close':'종가',
              'volume':'거래량', 'source':'출처', 'price_adjustment':'수정주가 적용'}
    reasons = {'SETTLING':'봉 종료 후 안정화 대기', 'AWAITING_REPEAT':'동일 값 추가 확인 대기',
               'MIN_INTERVAL_WAIT':'동일 값 수신 간격 확인 대기',
               'MIXED_LATEST':'한 응답에 서로 다른 값 포함', 'SOURCE_MISMATCH':'출처·수정주가 기준 확인 필요'}
    rows = []
    for item in event.get('symbols', [])[:3]:
        for detail in revision_details(item.get('conflicts')):
            count = detail.get('confirmation_count')
            rows.append({'종목':item.get('symbol'), '충돌 봉':timestamp(detail['minute_at']),
                '달라진 항목':' · '.join(fields[k] for k in detail['changed_fields']) or '기록 없음',
                '확인 상태':reasons.get(detail.get('reason'), '기록 없음'),
                '동일 값 확인':f'{count} / 2회' if count is not None else '미확인',
                '마지막 수신':timestamp(detail.get('latest_received_at'))})
    return rows


def render_incidents(archive):
    import streamlit as st
    from .session_app import timestamp
    from ..market.candle_incidents import MAX_EVENTS
    labels = {'CANDLE_LATE':'최신 확정봉 지연', 'CANDLE_REQUEST_DELAY':'분봉 요청 실패·대기', 'SLOW_CYCLE':'수집 순회 지연', 'CANDLE_CONFLICT':'분봉 값 충돌'}
    events = (archive or {}).get('events', [])[-MAX_EVENTS:]
    st.subheader('자동 보관한 분봉 지연 기록')
    st.caption('분봉 값 충돌도 기록합니다. 수신 지연이 없어도 전략 판단을 막을 수 있습니다.')
    st.caption('정상 수집은 추가 기록하지 않습니다. 전 종목 합산 5분에 최대 1회, 최근 96건·최대 256KiB만 보관합니다. 대표 종목은 최대 3개이며 모든 지연의 전체 이력은 아닙니다. 기록 없음이 정상 동작을 보장하지는 않습니다.')
    if not events:
        st.info('아직 자동 보관한 지연 기록이 없습니다.')
        return
    rows = []
    for event in reversed(events):
        phases = event.get('phases', {})
        rows.append({'기록 시각':timestamp(event.get('at')),
            '감지 내용':' · '.join(labels.get(r, '지연 확인') for r in event.get('reasons', [])),
            '대표 종목':', '.join(s['symbol'] for s in event.get('symbols', [])),
            '대상 수':event.get('affected_count'), '전체 시간(초)':event.get('cycle_seconds'),
            'API 응답 대기(초)':phases.get('api_http'), 'DB 요청(초)':phases.get('db_query'),
            '판단·저장(초)':phases.get('engine_batch')})
    st.dataframe(rows, hide_index=True, use_container_width=True)
    st.caption('시간은 서로 포함될 수 있어 합산하지 않습니다. 시각·처리 시간은 관측 기록이며 원인을 확정한 결과가 아닙니다. 파일에는 봉 시각과 마지막 판단 시각도 포함됩니다.')
    latest_conflict = next((event for event in reversed(events) if 'CANDLE_CONFLICT' in event.get('reasons', [])), None)
    if latest_conflict:
        st.markdown('**최근 충돌 기록의 상세**')
        st.caption('기록 시각 '+timestamp(latest_conflict.get('at'))+' · 현재 상태와 다를 수 있습니다.')
        details = conflict_rows(latest_conflict)
        if details:
            st.dataframe(details, hide_index=True, use_container_width=True)
            st.caption('확인 기준: 봉 종료 후 60초가 지난 동일 값을 2회, 최소 5초 간격으로 수신해야 합니다.')
            st.caption('값이 달라진 항목과 재확인 진행 상황입니다. 공급자가 값을 수정한 이유까지 확인한 것은 아닙니다. 동일 값 확인 횟수만으로 매수 가능 여부를 판단하지 않습니다.')
        else:
            st.info('이전 기록에는 달라진 항목과 재확인 횟수가 없습니다. 새 충돌 기록부터 표시합니다.')
    st.download_button('분봉 지연 진단 파일 받기', json.dumps(archive, ensure_ascii=False, indent=2),
        file_name='sessionquant-candle-delay.json', mime='application/json', key='candle-delay-download')
