"""선택한 주문의 저장된 신호·상태 변경·체결을 연결하는 조회 전용 화면이다."""
from contextlib import closing
from datetime import datetime
from decimal import Decimal, DecimalException, localcontext
from html import escape

import streamlit as st

from .detail_read import DetailTooLarge, exact_record
from .time_display import timestamp
from .trade_reasons import ORDER_REASONS, SELL_REASONS

ORDER_SCHEMA = {
    **dict.fromkeys(('client_id', 'symbol', 'side', 'status', 'created_at', 'submitted_at',
                     'cancel_requested_at', 'filled_qty', 'filled_notional', 'amount', 'qty',
                     'reason', 'rejection_reason', 'unfilled_reason', 'fill_model_version', 'lifecycle')),
    'intent': dict.fromkeys(('client_id', 'symbol', 'side', 'created_at', 'amount', 'qty', 'reason', 'strategy')),
}
INTENT_SCHEMA = dict.fromkeys(('client_id', 'symbol', 'side', 'created_at', 'signal_id', 'reason', 'strategy'))
SIGNAL_SCHEMA = dict.fromkeys(('id', 'symbol', 'strategy', 'timestamp', 'reason'))
STATUS = {'submitted':'주문 제출', 'open':'주문 접수', 'accepted':'모의 접수', 'partial':'일부 체결',
          'filled':'체결 완료', 'cancel_pending':'취소 요청', 'cancelled':'취소 완료',
          'rejected':'주문 거절', 'unknown':'결과 확인 필요', 'pending':'접수 대기'}
MAX_EVENTS = 30


def flat_order(row):
    """이전 중첩 주문 형식과 현재의 펼친 주문 형식을 함께 읽는다."""
    nested = row.get('intent') if isinstance(row, dict) else None
    return {**(nested if isinstance(nested, dict) else {}), **(row if isinstance(row, dict) else {})}


def identity(row):
    row = flat_order(row)
    return row.get('client_id'), row.get('symbol'), str(row.get('side', '')).lower()


@st.cache_data(ttl=10, max_entries=64, show_spinner=False)
def read_order_details(path, client_id, scope):
    """클릭한 주문과 연결된 의도·신호만 최대 세 번 조회한다. 실패도 잠시 캐시한다."""
    from ..database.repository import Repository
    from ..database.dashboard_read import read_budget
    try:
        with closing(Repository(path, initialize=False, dashboard=True)) as repo:
            with read_budget(repo, seconds=3):
                order = exact_record(repo, 'orders', client_id, schema=ORDER_SCHEMA, max_bytes=256*1024)
                if not order:
                    return {'status':'MISSING'}
                if identity(order)[0] != client_id:
                    return {'status':'MISMATCH'}
                intent = exact_record(repo, 'order_intents', client_id, schema=INTENT_SCHEMA, max_bytes=64*1024)
                if intent and identity(intent) != identity(order):
                    return {'status':'MISMATCH'}
                signal = None
                signal_id = (intent or {}).get('signal_id')
                if isinstance(signal_id, str) and signal_id:
                    signal = exact_record(repo, 'signals', signal_id, schema=SIGNAL_SCHEMA, max_bytes=64*1024)
                    if signal and (signal.get('id') != signal_id or signal.get('symbol') != identity(order)[1]
                                   or signal.get('strategy') != intent.get('strategy')):
                        return {'status':'MISMATCH'}
        return {'status':'OK', 'order':order, 'intent':intent, 'signal':signal}
    except DetailTooLarge:
        return {'status':'TOO_LARGE'}
    except Exception:
        return {'status':'UNAVAILABLE'}


def _at(value):
    try:
        value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return value if value.tzinfo is not None and value.utcoffset() is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _display_number(value):
    """짧은 지수 표현도 거대한 표시를 만들지 않도록 제한하며 원본 장부는 변경하지 않는다."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        text = str(value)
        if len(text) > 128:
            return None
        number = Decimal(text)
        if not number.is_finite():
            return None
        parts = number.as_tuple()
        if (len(parts.digits) > 34 or not -18 <= parts.exponent <= 15
                or number < 0 or number > Decimal('1e15')):
            return None
        return number
    except (DecimalException, ValueError, TypeError, OverflowError):
        return None


def _quantity(value):
    number = _display_number(value)
    if number is None:
        return '—'
    text = format(number, 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _usd(value):
    number = _display_number(value)
    return '—' if number is None else f'${number:,.2f}'


def _remaining(total, used):
    """음수·모순된 누적값을 0으로 숨기지 않고 미확인으로 표시한다."""
    total, used = _display_number(total), _display_number(used)
    if total is None or used is None or used > total:
        return None
    with localcontext() as context:
        context.prec = 40
        context.Emax, context.Emin = 999, -999
        return total-used


def _reason(value):
    from .labels import LABELS
    if not isinstance(value, str) or not value:
        return '이유 기록 없음'
    known = SELL_REASONS.get(value) or ORDER_REASONS.get(value) or LABELS.get(value)
    if known:
        return known
    # 원인 코드나 예외 메시지를 사용자용 설명으로 그대로 내보내지 않는다.
    return value[:240] if any('가' <= c <= '힣' for c in value) else '상세 이유 기록 확인 필요'


def timeline(order, *, intent=None, signal=None, executions=()):
    """같은 주문·종목·방향의 사실만 사용한다. 예정된 접수·취소 시각은 전이로 만들지 않는다."""
    row = flat_order(order)
    key = identity(row)
    events, notes = [], []
    event_ids = set()

    def add(label, at, detail, event_id):
        if event_id in event_ids:
            return
        event_ids.add(event_id)
        events.append({'label':label, 'at':_at(at), 'detail':detail, 'sequence':len(events)})

    linked = bool(intent and identity(intent) == key and signal and signal.get('id') == intent.get('signal_id')
                  and signal.get('symbol') == key[1] and signal.get('strategy') == intent.get('strategy'))
    if linked and key[2] == 'buy':
        add('매수 신호 기준봉', signal.get('timestamp'), '신호를 만든 확정봉의 마감 시각이에요. 엔진이 확인한 시각과는 다를 수 있어요.', 'signal')
    else:
        notes.append('연결된 매수 신호 기록이 없어요. 다른 시각의 신호로 대신 채우지 않아요.' if key[2] == 'buy'
                     else '매도는 주문에 저장된 청산 이유를 표시해요.')
    fills = [fill for fill in executions if isinstance(fill, dict) and identity(fill) == key and key[0]]
    by_time = {}
    for fill in fills:
        stamp = _at(fill.get('timestamp') or fill.get('filled_at'))
        if stamp:
            by_time.setdefault(stamp, []).append(fill)
    history = row.get('lifecycle')
    history = history if isinstance(history, list) else []
    if len(history) > 200:
        notes.append('상태 변경이 많아 최근 200개 기록에서 과정을 표시해요.')
    statuses = {event.get('status') for event in history[-200:] if isinstance(event, dict)
                and isinstance(event.get('status'), str) and event.get('event') != 'audit'}
    if 'submitted' not in statuses and row.get('submitted_at'):
        add('주문 제출', row['submitted_at'], '주문에 저장된 제출 시각이에요.', 'submitted')
    elif not statuses and row.get('created_at'):
        add('주문 생성', row['created_at'], '생성 기록이에요. 접수 시각을 뜻하지는 않아요.', 'created')
    shown_fills = set()
    audit = history[0].get('order_audit') if history and isinstance(history[0], dict) else None
    cancellation = _reason(audit.get('cancel_reason')) if isinstance(audit, dict) else '이유 기록 없음'
    for index, event in enumerate(history[-200:]):
        if not isinstance(event, dict):
            continue
        code = event.get('status')
        if not isinstance(code, str) or code not in STATUS or event.get('event') == 'audit':
            continue
        stamp = _at(event.get('observed_at'))
        if event.get('event') == 'fill':
            matching = by_time.get(stamp, ())
            attached = False
            if matching:
                for fill in matching:
                    fid = fill.get('id')
                    if not isinstance(fid, str) or not fid or fid in shown_fills:
                        continue
                    shown_fills.add(fid)
                    attached = True
                    add('일부 체결' if code == 'partial' else '모의 체결', stamp,
                        _quantity(fill.get('qty'))+'주 · 체결가 '+_usd(fill.get('price')), ('fill', fid))
                if attached:
                    continue
            add(STATUS[code], stamp, '상태 변경 기록이에요. 해당 체결의 수량·가격은 현재 조회 범위에 없어요.', ('state', index))
            continue
        detail = {
            'submitted':'주문을 제출한 시점이에요.',
            'accepted':'모의 체결 모델이 접수를 확인한 시점이에요.',
            'cancel_pending':'남은 주문의 취소를 요청했어요.',
            'cancelled':'남은 주문이 취소됐어요. 이미 체결된 수량은 되돌리지 않아요.',
            'rejected':_reason(row.get('rejection_reason')),
            'unknown':'확인된 결과가 없어 체결이나 취소를 추정하지 않아요.',
        }.get(code, '저장된 주문 상태 변경이에요.')
        if code in {'cancel_pending', 'cancelled'}:
            detail += ' 취소 이유: '+cancellation
        add(STATUS[code], stamp, detail, ('state', index))
    if 'cancel_pending' not in statuses and row.get('cancel_requested_at'):
        add('취소 요청', row['cancel_requested_at'], '남은 주문의 취소 요청 시각이에요.', 'cancel_requested')
    for fill in fills:
        fid = fill.get('id')
        if not isinstance(fid, str) or not fid or fid in shown_fills:
            continue
        add('모의 체결', fill.get('timestamp') or fill.get('filled_at'),
            _quantity(fill.get('qty'))+'주 · 체결가 '+_usd(fill.get('price')), ('fill', fid))
    events.sort(key=lambda event: (event['at'] is None, event['at'].timestamp() if event['at'] else 0,
                                   event['sequence']))
    if len(events) > MAX_EVENTS:
        events = events[:3] + events[-(MAX_EVENTS-3):]
        notes.append('표시는 첫 3단계와 최근 27단계로 제한해요. 중간 기록은 생략됐어요.')
    remaining = None
    if key[2] == 'sell':
        quantity = _remaining(row.get('qty'), row.get('filled_qty'))
        if quantity is not None:
            remaining = _quantity(quantity)+'주'
    if key[2] == 'buy':
        amount = _remaining(row.get('amount'), row.get('filled_notional'))
        if amount is not None:
            remaining = _usd(amount)
    return {'events':events, 'notes':notes, 'status':STATUS.get(str(row.get('status')), '상태 확인 필요'),
            'reason':_reason(row.get('reason')), 'filled':_quantity(row.get('filled_qty'))+'주',
            'remaining':remaining or '기록 없음'}


def timeline_html(model):
    pieces = []
    for event in model['events']:
        when = timestamp(event['at']) if event['at'] else '시각 기록 없음'
        pieces.append('<li><div class="sq-order-time">'+escape(when)+'</div><div><strong>'
                      +escape(event['label'])+'</strong><p>'+escape(event['detail'])+'</p></div></li>')
    return '''<style>
.sq-order-timeline{list-style:none;padding:0;margin:14px 0}
.sq-order-timeline li{display:grid;grid-template-columns:140px minmax(0,1fr);gap:12px;border-left:2px solid #55dec5;padding:0 0 20px 16px}
.sq-order-timeline p{margin:5px 0 0;color:#a7b8ca;overflow-wrap:anywhere;font-size:.86rem}
.sq-order-time{font-size:.78rem;color:#a7b8ca;font-variant-numeric:tabular-nums}
@media(max-width:540px){.sq-order-timeline li{grid-template-columns:1fr;gap:5px}}
</style><ol class="sq-order-timeline" aria-label="저장된 주문 처리 과정">'''+''.join(pieces)+'</ol>'


def render_order_timeline(data, path, *, scope='home'):
    """열지 않은 상세는 DB 연결도 만들지 않으며 한 주문만 선택한다."""
    environment = data.context.get('environment', data.state.get('environment', 'PAPER_LOCAL'))
    if environment != 'PAPER_LOCAL':
        return
    if not st.toggle('주문 과정 보기', key='trade_'+scope+'_timeline_open'):
        return
    if scope == 'home':
        st.caption('체결 기록에 연결된 주문이에요. 미체결·취소 주문은 매매 내역에서 확인할 수 있어요.')
    from .trade_pages import newest_first
    rows = data.tables.get('orders', []) if scope != 'home' else data.tables.get('executions', [])
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    options = {}
    for row in newest_first(rows)[:75]:
        key = identity(row)
        if isinstance(key[0], str) and key[0] and key[1] and key[2] in {'buy', 'sell'}:
            options.setdefault(key[0], flat_order(row))
    if not options:
        st.info('현재 조회 범위에 연결할 주문이 없어요.')
        return
    labels = {cid:f"{index}. {row['symbol']} {'매수' if row['side'].lower() == 'buy' else '매도'} · "
              +timestamp(row.get('timestamp') or row.get('created_at'))
              for index, (cid, row) in enumerate(options.items(), 1)}
    select_key = 'trade_'+scope+'_timeline_order'
    if st.session_state.get(select_key) not in options:
        st.session_state[select_key] = next(iter(options))
    selected = st.selectbox('확인할 주문', list(options), format_func=labels.get, key=select_key)
    from .shared_read import cache_scope
    result = read_order_details(str(path), selected, cache_scope(path))
    if result['status'] != 'OK':
        message = {'MISSING':'이 주문의 상세 기록이 없어요.', 'MISMATCH':'연결된 기록의 종목·주문이 일치하지 않아 표시를 보류해요.',
                   'TOO_LARGE':'상세 기록이 커서 화면 조회 한도를 넘었어요.',
                   'UNAVAILABLE':'주문 상세를 제때 읽지 못했어요. 다른 화면은 계속 사용할 수 있어요.'}
        st.info(message[result['status']])
        return
    if identity(result['order']) != identity(options[selected]):
        st.info('선택한 기록과 주문의 종목·방향이 일치하지 않아요.')
        return
    try:
        model = timeline(result['order'], intent=result['intent'], signal=result['signal'],
                         executions=data.tables.get('executions', []))
    except (TypeError, ValueError, AttributeError, KeyError, DecimalException, OverflowError):
        st.info('주문 상세의 기록 형식을 확인할 수 없어요. 다른 화면은 계속 사용할 수 있어요.')
        return
    st.markdown('**'+model['status']+'**')
    st.caption('모의 주문 · 수량·가격은 저장된 기록 기준 · 시각은 한국시간 시·분으로 표시')
    st.write('주문 이유: '+model['reason'])
    st.caption('누적 체결 '+model['filled']+' · 미체결 수량·금액 '+model['remaining'])
    st.caption('취소된 주문의 미체결분은 주문 잔여분이며 현재 보유 수량과는 다를 수 있어요.')
    if model['events']:
        st.markdown(timeline_html(model), unsafe_allow_html=True)
    else:
        st.info('상태 변경 시각이 남아 있지 않아요. 현재 저장된 주문 상태만 확인할 수 있어요.')
    for note in model['notes']:
        st.caption(note)
    st.caption('현재 화면에서 조회한 체결만 연결해요. 같은 분 안에서도 실제 기록 순서는 유지해요.')
