"""저장된 매도 원인을 읽으며 손실이나 이후 신호로 추정하지 않는다."""

SELL_REASONS = {
    'stop_loss':'손절 기준 가격 도달',
    'net_profit_target':'목표 수익 도달',
    'profit_protection':'수익 보호 · 하락 신호 확인',
    'daily_loss_limit':'하루 손실 한도 도달',
    'holding_time_exit':'정해진 보유 시간 종료',
    'session_exit':'장 마감 전 정리',
    'overnight_position':'전 거래일 잔여 보유 정리',
    'confirmed_adverse_news':'확인된 악재',
    'manual_market_sell':'직접 전량 매도',
    'operator_stop_all':'매매 종료 · 전체 매도',
}

ORDER_REASONS = {
    'live_entry_unverified':'실계좌 주문 조건 미확인 · 허용 종목·계좌·수수료 확인 중',
    'assumed_order_timeout':'주문 대기 시간 초과',
    'day_expired':'장 마감 · 당일 주문 만료',
    'websocket_quote_unavailable':'실시간 호가 확인 대기',
    'daily_loss_limit':'하루 손실 한도 도달',
    'outside_entry_window':'매수 가능 시간 종료',
    'position_exit_pending':'보유 종목 매도 진행',
    'insufficient_sellable_quantity':'매도 가능한 수량 부족',
    'news_risk_restriction':'뉴스 위험 제한',
    'macro_reference_risk_restriction':'시장 위험 제한',
    'operator_stop_or_data_not_ready':'매매 중지 또는 시작 자료 준비 미완료',
    'awaiting_post_acceptance_quote':'접수 후 새 호가 대기',
    'awaiting_acceptance':'모의 접수 대기',
    'awaiting_quote':'호가 대기',
    'quote_invalid_stale_halted_or_missing_depth':'호가 유효성·최신성·거래 수량 확인 대기',
    'duplicate_or_out_of_order_quote':'새로운 시각의 호가 대기',
    'buy_halted_or_untradable':'매수 중지 또는 거래 조건 확인 대기',
    'liquidity_or_quantity_step_insufficient':'체결 가능한 수량 부족',
    'insufficient_unreserved_cash':'주문에 사용할 잔액 부족',
    'liquidity_partial':'일부 체결 · 남은 수량 대기',
    'runtime_exit_window_closed':'매도 가능 시간 종료',
    'runtime_sell_quantity_unavailable':'매도 잔여 수량 확인 필요',
}

QUOTE_WAIT_REASONS = {
    'feed_not_ready':'실시간 호가 연결·구독 확인 대기',
    'quote_missing':'아직 사용할 수 있는 호가가 없음',
    'quote_conflict':'같은 시각에 서로 다른 호가 수신',
    'quote_time_invalid':'호가 발생·수신 시각 순서 확인 필요',
    'quote_stale':'호가가 허용 시간보다 오래됨',
    'engine_quote_missing':'매매 엔진에 호가 전달 대기',
    'stream_behind_engine':'수신 호가가 엔진 호가보다 오래됨',
    'post_conflict_not_delivered':'충돌 이후 새 호가의 엔진 반영 대기',
    'generation_not_delivered':'재연결·구독 변경 후 호가 반영 대기',
    'engine_quote_conflict':'수신 호가와 엔진 호가 내용 불일치',
    'evidence_unavailable':'상세 원인 기록 실패',
}


LIVE_LOCAL_REJECTIONS = {
    'live_account_not_ready': '실계좌 준비·매매 시작 확인 필요',
    'outside_fractional_order_window': '소수점 주문 가능 시간 밖',
    'amount_step_unsupported': '주문 금액 단위 불일치',
    'quantity_step_unsupported': '주문 수량 단위 불일치',
    'account_order_state_unknown': '기존 주문 결과 미확인',
    'daily_loss_limit': '하루 손실 한도 도달',
    'below_minimum_order': '최소 주문 금액 미달',
    'insufficient_cash': '주문 가능 금액 부족',
    'pending_buy_exists': '같은 종목의 미체결 매수 존재',
    'exit_pending': '같은 종목의 매도·청산 진행 중',
    'add_not_allowed': '추가매수 허용 조건 불충족',
    'position_exists': '이미 보유한 종목',
    'position_limit': '동시 보유 종목 한도 도달',
    'insufficient_sellable_quantity': '매도 가능한 수량 부족',
}

LIVE_ORDER_WAIT_REASONS = {
    'awaiting_broker_submission': '증권사 주문 전송 대기',
    'awaiting_broker_cancel_confirmation': '증권사 취소 확인 대기',
    'broker_submitting': '증권사 전송 결과 확인 중',
    'broker_pending': '증권사 접수 후 체결 확인 중',
    'broker_partial_filled': '증권사 일부 체결 확인 · 잔량 대기',
    'broker_pending_cancel': '증권사 취소 확인 대기',
    'broker_canceled': '증권사 취소 확인',
    'broker_unknown': '증권사 주문 결과 미확인',
}


def live_order_processing_reason(row):
    """저장된 처리 결과를 고정 문구로 표시하고 응답 원문·비밀값은 노출하지 않는다."""
    status = str(row.get('status', '')).lower()
    if status == 'filled':
        return '—'
    if status == 'unknown':
        return '증권사 주문 결과 미확인'
    code = row.get('unfilled_reason')
    if status == 'rejected':
        local_code = row.get('rejection_reason')
        if isinstance(local_code, str) and local_code in LIVE_LOCAL_REJECTIONS:
            return '주문 거절 · ' + LIVE_LOCAL_REJECTIONS[local_code]
        detail = row.get('broker_rejection')
        if not isinstance(detail, dict):
            history = row.get('lifecycle')
            first = history[0] if isinstance(history, list) and history else None
            audit = first.get('order_audit') if isinstance(first, dict) else None
            detail = audit.get('broker_rejection') if isinstance(audit, dict) else None
        if isinstance(detail, dict) or code == 'broker_rejected':
            from ..live.order_errors import broker_rejection_label
            return broker_rejection_label(detail)
        return '주문 거절 · 상세 사유 기록 없음'
    if isinstance(code, str) and code in LIVE_ORDER_WAIT_REASONS:
        return LIVE_ORDER_WAIT_REASONS[code]
    return '처리 사유 확인 필요' if code else '—'


def fill_timing_label(row):
    if row.get('execution_mode')=='live' or row.get('fill_model_version')=='toss_actual_v1':
        return '증권사 확인 체결'
    history=row.get('lifecycle') or []
    audit=(history[0].get('order_audit') or {}) if history and isinstance(history[0],dict) else {}
    timing=(row.get('buy_fill_timing') or row.get('sell_fill_timing')
            or audit.get('buy_fill_timing') or audit.get('sell_fill_timing'))
    if timing=='submission_quote':return '주문 시점 호가 기준 모의 체결'
    if timing=='next_quote' or row.get('fill_model_version')=='market_v2':return '접수 후 새 호가 기준 모의 체결'
    return '기록 없음'


def order_quote_wait_details(row):
    from .app import timestamp
    history=row.get('lifecycle') or []
    audit=(history[0].get('order_audit') or {}) if history and isinstance(history[0],dict) else {}
    wait=audit.get('quote_wait') or {}
    evidence=wait.get('evidence') or {}
    reason=evidence.get('reason')
    label=QUOTE_WAIT_REASONS.get(reason, '사유 확인 필요' if reason else '기록 없음')
    if reason=='feed_not_ready':
        label={'DISCONNECTED':'실시간 호가 연결 끊김', 'BACKOFF':'연결 재시도 대기',
               'CONNECTING':'실시간 호가 연결 중', 'CHANGING':'구독 종목 변경 중',
               'STOPPING':'실시간 호가 수신 종료 중', 'STOPPED':'실시간 호가 수신 종료'}.get(
                   evidence.get('connection_state'),label)
    return {'호가 대기 원인':label,
            '마지막 호가 대기 시작':timestamp(wait.get('started_at')),
            '호가 사용 재개':timestamp(wait.get('recovered_at')),
            '수신 호가 발생 시각':timestamp(evidence.get('quote_at')),
            '호가 수신 시각':timestamp(evidence.get('quote_received_at')),
            '엔진 호가 발생 시각':timestamp(evidence.get('engine_quote_at')),
            '호가 경과(초)':evidence.get('quote_age_seconds'),
            '허용 경과(초)':evidence.get('max_age_seconds')}


def order_cancellation_details(row):
    from .labels import LABELS
    def text(code):
        if not code or code in {'cancelled','cancel_pending'}:
            return '기록 없음'
        return ORDER_REASONS.get(code, LABELS.get(code, '사유 확인 필요'))
    if row.get('status') not in {'cancelled', 'cancel_pending'}:
        return {'취소 사유':'—', '취소 직전 대기 사유':'—'}
    history = row.get('lifecycle') or []
    audit = (history[0].get('order_audit') or {}) if history and isinstance(history[0], dict) else {}
    return {'취소 사유':text(audit.get('cancel_reason')),
            '취소 직전 대기 사유':text(audit.get('cancel_unfilled_reason'))}


def execution_reasons(rows, *, orders=(), state=None):
    """이전 체결은 이 장부에 있는 정확한 주문 ID·종목·매수매도 구분을 사용할 수 있다."""
    by_order = {}
    stored = ((state or {}).get('broker') or {}).get('orders') or {}
    for order in [*orders, *(stored.values() if isinstance(stored,dict) else [])]:
        intent = order.get('intent') or order
        key = (intent.get('client_id'), intent.get('symbol'), str(intent.get('side')).lower())
        reason = intent.get('reason')
        if key[0] and isinstance(reason,str) and reason.strip():
            by_order.setdefault(key,set()).add(reason.strip())
    result = []
    for row in rows:
        code, text = None, '—'
        if str(row.get('side')).lower() == 'sell':
            own = row.get('reason')
            if isinstance(own,str) and own.strip():
                code = own.strip()
            else:
                matches = by_order.get((row.get('client_id'), row.get('symbol'), 'sell'), set())
                if len(matches) == 1:
                    code = next(iter(matches))
            text = SELL_REASONS.get(code, '기타 사유 · 주문 기록 확인' if code else '기록 없음')
        result.append({**row, 'sell_reason_code':code, '매도 이유':text})
    return result
