"""최종 판단의 기준인 코드 결정과 구분된 저장 AI 설명이다."""
import re
from datetime import datetime
from html import escape

import streamlit as st

from .labels import LABELS
from .time_display import timestamp

# 전체 레이블 목록으로 치환하지 않는다. LOW/HIGH/GOOD는 종목 티커일 수 있다.
_NARRATION_LABELS = {code: LABELS[code] for code in
                     ('pullback_simple', 'pullback', 'momentum', 'gap_breakout', 'vwap')}
_NARRATION_LABELS.update({
    'UNKNOWN': '미확인', 'UNCERTAIN': '불확실', 'UNCONFIRMED': '미확인',
    'POSITIVE': '긍정', 'NEGATIVE': '부정', 'NEUTRAL': '중립',
    'CONFIRMED': '확인 완료', 'PLANNED': '예정',
    'VERIFIED': '검증 완료', 'UNVERIFIED': '미검증',
})
_NARRATION_CODE = re.compile(
    r'(?<![A-Za-z0-9_])(?P<code>'+ '|'.join(sorted(_NARRATION_LABELS, key=len, reverse=True))+
    r')(?![A-Za-z0-9_])(?P<quotes>[\'"`]*)(?P<particle>으로|로)?'
)
SESSION_WAITS = {'PREOPEN', 'POSTCLOSE', 'SESSION_WAIT'}


def narration_text(value):
    """생성된 설명과 저장된 뉴스 문장에 있는 알려진 코드를 한국어로 표시한다."""
    def replace(match):
        label = _NARRATION_LABELS[match['code']]
        particle = match['particle'] or ''
        if particle:
            # 모든 표시 이름은 한글로 끝난다. 'UNKNOWN로' -> '미확인으로'와
            # 'CONFIRMED으로' -> '확인 완료로'의 조사를 따옴표가 있어도 문법에 맞게 유지한다.
            final = (ord(label[-1])-0xAC00) % 28
            particle = '으로' if final not in (0, 8) else '로'
        return label+match['quotes']+particle
    text = _NARRATION_CODE.sub(replace, str(value or '').strip())
    return text.replace('종이 거래 모드', '모의매매').replace('종이 거래', '모의매매')


def missing_strategy_decision(view):
    """결정이 없다는 명시적 사실이 있을 때만 저장된 상태로 대체한다."""
    facts = view.get('facts')
    rows = facts.get('strategy') if isinstance(facts, dict) else None
    return (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and rows[0].get('id') == 'strategy:none'
            and rows[0].get('status') == 'NO_RECORDED_DECISION')


def unavailable_strategy_decision(view):
    """기록은 있지만 현재 설명에 사용할 수 없다는 명시적 근거만 읽는다."""
    facts = view.get('facts')
    rows = facts.get('strategy') if isinstance(facts, dict) else None
    if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and rows[0].get('id') == 'strategy:unavailable'
            and rows[0].get('status') == 'NO_CURRENT_DECISION'):
        return rows[0]
    return {}


def _assessment_time(value):
    """저장된 시각의 시간대를 추측하거나 새 시각으로 바꾸지 않는다."""
    try:
        at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return at if at.tzinfo is not None and at.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def strategy_basis(view):
    """브리핑 입력 시각과 구분하여 실제 판단 시각을 최대 다섯 종목까지 표시한다."""
    facts = view.get('facts')
    rows = facts.get('strategy') if isinstance(facts, dict) else None
    if not isinstance(rows, list):
        return ''
    as_of = _assessment_time(facts.get('as_of') or view.get('as_of'))
    labels, seen = [], set()
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        symbol = row.get('symbol')
        if (not isinstance(symbol, str) or not symbol or symbol in seen
                or row.get('id') != 'decision:'+symbol):
            continue
        at = _assessment_time(row.get('evaluated_at'))
        if at is None or as_of is not None and at > as_of:
            continue
        seen.add(symbol)
        labels.append(symbol[:32]+' '+timestamp(at))
    return '판단 기록 · '+' / '.join(labels) if labels else ''


def trade_context_notice(view, execution_mode):
    """예전 AI 문장을 실계좌 체결로 바꾸지 않고 확인 가능한 출처만 사용한다."""
    facts = view.get('facts')
    recorded = facts.get('execution_mode') if isinstance(facts, dict) else None
    if execution_mode == 'live' and recorded != 'live':
        return '이전 브리핑의 모의·실계좌 구분을 확인할 수 없어 매매 설명을 표시하지 않습니다. 매매 기록에서 체결을 확인하세요.'
    if execution_mode == 'paper' and recorded == 'live':
        return '현재 화면과 다른 계좌 종류로 작성된 브리핑입니다. 매매 설명은 해당 계좌의 체결 기록에서 확인하세요.'
    rows = facts.get('trades') if isinstance(facts, dict) else None
    if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
            and rows[0].get('id') == 'trades:none' and rows[0].get('status') == 'NO_RECORDED_FILLS'):
        return '입력 기준 시점에 기록된 체결이 없습니다. 주문 제출·접수만으로 체결된 것으로 보지 않습니다.'
    if execution_mode == 'live' and (not isinstance(rows, list) or not rows or any(
            not isinstance(row, dict) or row.get('execution_mode') != 'live'
            or row.get('fill_model_version') != 'toss_actual_v1' for row in rows)):
        return '브리핑 입력에서 증권사 확인 체결을 검증할 수 없습니다. 매매 기록에서 실제 체결을 확인하세요.'
    return ''


def explanation_text(view, key, *, execution_mode=None):
    """내부 코드를 노출하거나 기록 누락 원인을 지어내지 않고 저장된 설명을 표시한다."""
    if key == 'trades' and (notice := trade_context_notice(view, execution_mode)):
        return notice
    if key == 'strategy' and missing_strategy_decision(view):
        return '입력 기준 시점에 기록된 전략 판단이 없습니다. 이 기록만으로는 매수 대기 이유를 알 수 없습니다.'
    if key == 'strategy' and (unavailable := unavailable_strategy_decision(view)):
        reason = unavailable.get('reason')
        if reason == 'STALE':
            text = '전략 판단 기록은 있지만, 이 브리핑에는 최근 2분 이내의 판단이 없습니다.'
        elif reason == 'PREVIOUS_SESSION':
            text = '이 브리핑에는 이번 미국 정규장의 전략 판단이 없습니다. 이전 거래일이나 장전의 판단은 현재 상태로 설명하지 않습니다.'
        elif reason == 'TIME_UNKNOWN':
            text = '전략 판단 기록의 시각을 확인할 수 없어 이 브리핑에 사용하지 않았습니다.'
        else:
            text = '전략 판단 기록은 있지만, 이 브리핑의 현재 전략 설명에 사용할 수 없습니다.'
        last_at = _assessment_time(unavailable.get('last_evaluated_at'))
        facts = view.get('facts') or {}
        as_of = _assessment_time(facts.get('as_of') or view.get('as_of'))
        if last_at is not None and (as_of is None or last_at <= as_of):
            text += '\n마지막 판단 기록: '+timestamp(last_at)+'.'
        return text+'\n현재 상태와 매수 대기 이유는 집중 종목 카드에서 확인하세요.'
    return narration_text(((view.get('sections') or {}).get(key) or {}).get('text'))


def explanation_items(text):
    """저장된 문구를 모두 유지하며 이전의 단일 문단 설명을 읽기 쉬운 항목으로 나눈다."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        # 소수 가격과 수량의 소수점 뒤에는 공백이 없다.
        # 정밀도를 바꾸거나 어떤 거래와 뉴스가 서로 관련되는지 추정하지 않는다.
        lines = re.split(r'(?<=[.!?])\s+', lines[0])
    return [re.sub(r'^(?:[-•]|\d+[.)])\s+', '', line) for line in lines]


def explanation_section(view, key, title, *, execution_mode=None):
    """홈과 상세 화면에서 공유하는, 이스케이프 처리된 축약 없는 설명이다."""
    items = explanation_items(explanation_text(view, key, execution_mode=execution_mode))
    if not items:
        return ''
    rows = ''.join('<li>'+escape(item)+'</li>' for item in items)
    basis = strategy_basis(view) if key == 'strategy' else ''
    note = ('<p><small>'+escape(basis)+'<br>브리핑 작성 당시의 판단입니다. '
            '현재 상태는 집중 종목 카드에서 확인하세요.</small></p>') if basis else ''
    return ('<section class="sq-ai-section"><h4>'+escape(title)+'</h4>'
            '<ul class="sq-ai-items">'+rows+'</ul>'+note+'</section>')


def explanation_status(view):
    """정해진 범위의 사유 코드만 사용하며 공급자 오류 원문이나 인증정보는 사용하지 않는다."""
    if view.get('status') == 'PREOPEN':
        from .session_app import timestamp
        return '개장 대기 · '+timestamp(view.get('opens_at'))+'부터 새 AI 브리핑을 준비합니다.'
    if view.get('status') == 'BUDGET_BLOCKED':
        if view.get('briefing_separate_schedule') and view.get('limit_reason') in {'DAILY_CALL_CAP','HOURLY_CALL_CAP'}:
            return '이전 요청은 횟수 한도로 중단됐습니다. 현재는 한 시간 간격의 다음 브리핑 요청을 기다립니다.'
        return {
            'HOURLY_CALL_CAP': '시간당 AI 호출 한도에 도달했습니다. 다음 UTC 정시 이후 다시 확인합니다.',
            'DAILY_CALL_CAP': '오늘의 AI 호출 한도에 도달했습니다. 한국시간 오전 9시에 한도가 초기화되며, 새 브리핑은 이후 정규장에 준비합니다.',
            'BRIEFING_INTERVAL': '직전 브리핑 요청 후 한 시간이 지나기를 기다립니다. 새 브리핑은 정규장에 준비합니다.',
            'MONTHLY_COST_CAP': '프로그램의 월 AI 금액 한도에 도달했습니다. OpenAI 충전 잔액과는 별개입니다.',
            'PROVIDER_COOLDOWN': 'AI 제공 서비스의 오류·요청 제한으로 재시도를 기다립니다.',
        }.get(view.get('limit_reason'), 'AI 호출·금액 한도 또는 제공 서비스의 대기 제한에 걸렸습니다. 이전 기록에는 상세 사유가 없습니다.')
    return {
        'POSTCLOSE': '정규장이 끝나 새 AI 브리핑을 쉬고 있습니다. 다음 정규장에 다시 준비합니다.',
        'SESSION_WAIT': '정규장 일정 확인 대기 · 정규장 시간이 확인되면 새 AI 브리핑을 준비합니다.',
        'NO_KEY': 'AI 연결 설정이 필요합니다.',
        'GENERATING': 'AI 브리핑을 생성하고 있습니다.',
        'RETRY_WAIT': '이전 AI 요청의 재시도 간격을 기다립니다.',
        'DAILY_LIMIT': '오늘의 AI 설명 횟수를 모두 사용했습니다. 한국시간 오전 9시에 한도가 초기화되며, 새 브리핑은 이후 정규장에 준비합니다.',
        'INVALID_RESPONSE': '새 AI 답변을 검증하지 못했습니다.',
        'AUDIT_UNAVAILABLE': 'AI 호출 기록을 읽지 못했습니다.',
        'FAILED': '새 AI 요청에 실패했습니다. 뉴스·AI 상세에서 확인할 수 있습니다.',
        'PENDING': 'AI가 설명할 자료를 기다리고 있습니다.',
    }.get(view.get('status'), '아직 저장된 AI 설명이 없습니다.' if not view else 'AI 분석 상태를 읽지 못했습니다.')


def saved_explanation(view):
    if view.get('status') == 'SUCCEEDED':
        return view
    saved = view.get('last_success') or {}
    return saved if saved.get('status') == 'SUCCEEDED' else {}


def budget_caption(view):
    budget = view.get('budget') or {}
    used = (budget.get('daily_calls') or {}).get('primary')
    cap = budget.get('daily_primary_cap')
    if type(used) is not int or type(cap) is not int:
        return ''
    if budget.get('briefing_separate_schedule'):
        return (f"뉴스 분석 {budget['daily_news_calls']:,} / {cap:,}회 · 브리핑 {budget['daily_briefing_calls']:,}회 · "
                '브리핑은 정규장 한 시간 간격이며 월 금액 한도를 함께 적용합니다.')
    return f'분석 시도 기준 · 뉴스·브리핑 합산 오늘 {used:,} / {cap:,}회 · 월 금액 한도와는 별개입니다.'


def saved_news_html(view, now=None):
    """새 설명을 생성할 수 없으면 이미 검증된 뉴스 사실을 사용한다."""
    from datetime import datetime, timedelta, timezone
    from ..models import utc
    from .session_app import timestamp
    now = utc(now or datetime.now(timezone.utc))
    items = []
    for row in (view.get('facts') or {}).get('market', []):
        try:
            published, analyzed = utc(row['published_at']), utc(row['analyzed_at'])
            if (not row.get('llm_call_ids') or not row.get('summary') or
                    not published <= analyzed <= now or now-published > timedelta(hours=24)):
                continue
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        title = str(row.get('symbol') or '시장 뉴스')
        caution = ' · 내용 확인 필요' if row.get('requires_verification', True) else ''
        items.append('<li><strong>'+escape(title)+'</strong><p>'+escape(narration_text(row['summary']))+
                     '</p><small>저장된 분석 · '+escape(timestamp(analyzed)+caution)+'</small></li>')
        if len(items) == 4:
            break
    if not items:
        return ''
    return ('<section class="sq-ai-section"><h4>최근 저장된 뉴스 분석</h4>'
            '<p>새 브리핑을 생성하지 않고, 최근 24시간 기사의 기존 분석을 보여드립니다.</p>'
            '<ul class="sq-ai-items">'+''.join(items)+'</ul></section>')


def render_previous_attempt(view):
    from .session_app import timestamp
    previous = view.get('previous_attempt') or {}
    if view.get('status') in SESSION_WAITS and previous:
        st.caption('이전 분석 시도 · '+timestamp(previous.get('as_of'))+' · '+explanation_status(previous)+
                   ' 현재 한도 상태를 다시 확인한 결과는 아닙니다.')


def render_explanation_summary(view, *, execution_mode='paper'):
    """갱신 실패를 표시하면서 마지막으로 성공한 설명을 유지한다."""
    from .session_app import timestamp
    view = view or {}
    saved = saved_explanation(view)
    st.markdown('<div class="sq-section"><h2>AI가 읽은 흐름</h2><p>뉴스와 전략을 쉽게 설명합니다</p></div>', unsafe_allow_html=True)
    if saved:
        trade_title = '최근 실계좌 체결' if execution_mode == 'live' else '최근 모의매매'
        content = ''.join(explanation_section(saved, key, title, execution_mode=execution_mode) for key, title in
                          (('market', '시장 뉴스'), ('strategy', '전략 상태'), ('trades', trade_title)))
        content = content or '<p>저장된 설명 본문이 없습니다.</p>'
        detail = '마지막 분석 · 입력 기준 '+timestamp(saved.get('as_of'))
        if saved.get('synthetic_inputs'):
            detail += ' · 합성 자료 설명'
    else:
        content = '<p>'+escape(explanation_status(view))+'</p>'
        if view.get('status') not in SESSION_WAITS:
            content += saved_news_html(view)
        detail = ('장전에는 새 AI 브리핑을 요청하지 않습니다. 뉴스 기사 수집은 별도로 진행합니다.'
                  if view.get('status') == 'PREOPEN' else '새 설명이 준비되면 표시합니다.')
    st.markdown('<div class="sq-ai"><h3>AI 브리핑</h3>'+content+'<small>'+escape(detail)+'</small></div>', unsafe_allow_html=True)
    if budget_caption(view):
        st.caption(budget_caption(view))
    if ((view.get('briefing_separate_schedule') or view.get('status') == 'RETRY_WAIT') and view.get('next_attempt_at')
            and view.get('status') not in SESSION_WAITS | {'NO_KEY', 'GENERATING'}):
        st.caption('다음 요청 가능 · '+timestamp(view['next_attempt_at'])+' · 정규장에 새 자료가 있을 때 갱신합니다.')
    if saved and view.get('status') != 'SUCCEEDED':
        prefix = '새 분석 진행 중 · ' if view.get('status') == 'GENERATING' else '새 분석 대기 · '
        st.caption(prefix+explanation_status(view)+' 위 내용은 이전 분석 시점의 설명입니다.')
    if saved and missing_strategy_decision(saved):
        st.caption('전략 판단 기록이 없어 해당 부분은 AI의 원인 추정 대신 기록 상태를 표시합니다.')
    elif saved and unavailable_strategy_decision(saved):
        st.caption('최근 전략 판단을 확인할 수 없어 해당 부분은 기록 상태를 표시합니다.')
    render_previous_attempt(view)
    st.caption('AI는 판단을 설명합니다. 매수·매도는 정한 전략과 주문 제한에 따라 결정합니다.')


def render_explanation(view, *, execution_mode='paper'):
    if not view:return
    from .session_app import timestamp
    trade_label = '실계좌 체결' if execution_mode == 'live' else '모의 체결'
    with st.expander('AI 설명 · 시장 / 전략 판단 / '+trade_label,expanded=True):
        if view.get('status')!='SUCCEEDED':
            st.caption(('대기 상태 확인 · ' if view.get('status') in SESSION_WAITS else '새 분석 시도 · 입력 시점 ')+timestamp(view.get('as_of')))
            st.info(explanation_status(view))
            render_previous_attempt(view)
            view = saved_explanation(view)
            if not view:
                return
            st.caption('이전 분석 시점의 설명을 유지하고 있습니다.')
        st.caption('입력 기준 '+timestamp(view.get('as_of'))+' · 저장된 시점의 AI 설명이며 주문을 결정하지 않습니다.')
        if view.get('synthetic_inputs'):st.info('합성 자료에 대한 설명 · 실제 시장 상황이 아닙니다.')
        st.caption('생성 '+timestamp(view.get('generated_at'))+' · 모델 '+str(view.get('model'))+
                   ' · 실제 호출 '+', '.join(view.get('llm_call_ids',[])))
        for key,label in [('market','시장 상황'),('strategy','전략 판단'),('trades','매매 결과')]:
            part=view.get('sections',{}).get(key,{})
            content = explanation_section(view, key, label, execution_mode=execution_mode)
            st.markdown('<div class="sq-ai">'+content+'</div>' if content else '**'+label+'** · 미확인',
                        unsafe_allow_html=True)
            st.caption('근거: '+', '.join(part.get('evidence_ids',[])))
        if missing_strategy_decision(view):
            st.caption('전략 판단 기록이 없어 해당 부분은 AI의 원인 추정 대신 기록 상태를 표시합니다.')
        elif unavailable_strategy_decision(view):
            st.caption('최근 전략 판단을 확인할 수 없어 해당 부분은 기록 상태를 표시합니다.')
        with st.expander('설명에 사용한 기록'):
            st.json(view.get('facts',{}))
            st.caption('저장된 AI 원문 · 화면의 쉬운 이름과 기록 상태 안내를 적용하기 전입니다.')
            st.json(view.get('sections',{}))
