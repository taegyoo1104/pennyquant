"""실주문 거절은 공개 오류 코드만 보관하고 응답 원문은 남기지 않는다."""
from __future__ import annotations

import json


MAX_ERROR_BODY_BYTES = 64 * 1024
UNKNOWN_ERROR_CODE = 'unknown_error_code'
# 토스 공식 OpenAPI 1.2.32의 주문 생성·공통 인증 오류 코드다.
# https://openapi.tossinvest.com/openapi-docs/latest/openapi.json
# 정규식만 통과한 임의 문자열도 비밀값일 수 있으므로 고정 목록만 허용한다.
BROKER_ERROR_LABELS = {
    'invalid-request': '주문 형식 또는 조건 확인 필요',
    'confirm-high-value-required': '고액 주문 확인 필요',
    'account-header-required': '계좌 선택 정보 확인 필요',
    'invalid-token': '인증 정보 확인 필요',
    'expired-token': '인증 유효시간 만료',
    'token-revoked': '인증 정보가 갱신되어 재확인 필요',
    'login-user-not-found': '로그인 정보 확인 필요',
    'insufficient-buying-power': '증권사 주문 가능 금액 부족',
    'order-hours-closed': '주문 접수 시간이 아님',
    'stock-restricted': '해당 종목 주문 제한',
    'price-out-of-range': '주문 가격 허용 범위 초과',
    'order-type-not-allowed': '현재 사용할 수 없는 주문 방식',
    'prerequisite-required': '계좌 거래 사전 요건 확인 필요',
    'market-not-supported-for-stock': '해당 종목을 거래할 수 없는 시장',
    'investor-exchange-not-integrated': '거래소 선택 설정 확인 필요',
    'amount-order-outside-regular-hours': '금액 주문 접수 시간 경과 또는 시작 전',
    'fractional-quantity-outside-regular-hours': '소수점 수량 주문 접수 시간 경과 또는 시작 전',
    'account-restricted': '계좌 거래 제한',
    'max-order-amount-exceeded': '증권사 최대 주문 금액 초과',
    'idempotency-key-conflict': '같은 주문 식별자의 주문 내용 불일치',
    'rate-limit-exceeded': '증권사 주문 요청 한도 초과',
}


def sanitize_rejection_details(value):
    """저장된 진단도 허용된 필드와 값으로만 복사한다."""
    if (not isinstance(value, dict) or not isinstance(value.get('stage'), str)
            or value['stage'] not in {'submission', 'order_status'}):
        return None
    code = value.get('code')
    result = {'stage': value['stage'],
              'code': code if isinstance(code, str) and code in BROKER_ERROR_LABELS else UNKNOWN_ERROR_CODE}
    status = value.get('http_status')
    if type(status) is int and 400 <= status <= 599:
        result['http_status'] = status
    return result


def capture_rejection_details(response):
    """이미 받은 HTTP 응답에서 코드만 추출하며 거래나 재시도를 수행하지 않는다."""
    value = {'stage': 'submission', 'http_status': response.status_code}
    try:
        body = response.content
        if len(body) <= MAX_ERROR_BODY_BYTES:
            payload = json.loads(body)
            error = payload.get('error') if isinstance(payload, dict) else None
            if isinstance(error, dict):
                value['code'] = error.get('code')
    except (ValueError, TypeError, RecursionError):
        # HTML·잘못된 JSON·너무 깊은 JSON 때문에 기존 주문 상태 처리가 바뀌면 안 된다.
        pass
    return sanitize_rejection_details(value)


def broker_rejection_label(detail=None):
    """고정 안내만 반환한다. 외부 오류 메시지를 화면에 전달하지 않는다."""
    detail = sanitize_rejection_details(detail)
    if detail is None:
        return '증권사 주문 거절 · 상세 사유 기록 없음'
    if detail['stage'] == 'order_status':
        return '증권사 접수 후 주문 거절 · 상세 사유 제공 없음'
    label = BROKER_ERROR_LABELS.get(detail['code'])
    if label:
        return '증권사 주문 거절 · ' + label
    status = detail.get('http_status')
    category = {400: '주문 형식 확인 필요', 401: '인증 확인 필요', 403: '주문 접근 권한 확인 필요',
                404: '주문 요청 경로 또는 대상 확인 필요', 422: '증권사 주문 조건 확인 필요',
                429: '증권사 요청 한도 확인 필요'}.get(status)
    return ('증권사 주문 거절 · ' + category + ' · 상세 사유 미확인'
            if category else '증권사 주문 거절 · 상세 사유 미확인')
