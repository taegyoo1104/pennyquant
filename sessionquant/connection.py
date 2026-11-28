"""민감정보를 제외한 진단으로 토스 인증과 현재가를 읽기 전용으로 점검한다.

REST 조회 한 번의 성공만 검증한다. 실시간 이용 권한, 통합 호가 범위,
매매 적격성이나 뉴스 기반 모의매매의 실행 준비 상태를 보증하지 않는다.
인증정보·접근 토큰·응답 원문·계좌·주문 데이터는 반환하지 않는다."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import json
import os
import re

import httpx

from .collectors.common import CapabilityUnavailable, DataQualityError, now_utc
from .collectors.toss_market import TossMarketClient
from .models import utc


REQUIRED_ENVIRONMENT = ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET")


def _failure(result: dict, stage: str, code: str, message: str, *, http_status: int | None = None) -> dict:
    result["success"] = False
    if stage == "authentication":
        result["authentication"] = "failed"
    elif stage == "price_read":
        result["price_read"] = "failed"
    result["error"] = {"stage": stage, "code": code, "message": message}
    if http_status is not None:
        result["error"]["http_status"] = http_status
    return result


def _price_summary(payload, symbol: str) -> dict:
    """공식 PriceResponse의 허용된 필드만 반환하고 원본 응답은 반환하지 않는다."""
    if not isinstance(payload, list):
        raise DataQualityError("invalid price response")
    matching = [item for item in payload if isinstance(item, dict) and item.get("symbol") == symbol]
    if len(matching) != 1:
        raise DataQualityError("requested symbol missing or duplicated")
    item = matching[0]
    raw_price = item.get("lastPrice")
    if not isinstance(raw_price, str) or item.get("currency") != "USD":
        raise DataQualityError("USD decimal price required")
    try:
        price = Decimal(raw_price)
    except InvalidOperation:
        raise DataQualityError("invalid price") from None
    if not price.is_finite() or price <= 0:
        raise DataQualityError("positive finite price required")
    timestamp = item.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, str):
        raise DataQualityError("invalid market timestamp")
    # 공식 API는 체결 시각을 알 수 없는 경우 등에서
    # 시각이 null이거나 없을 수 있다. 임의로 채우지 않고 미확인으로 유지한다.
    market_time = utc(timestamp).isoformat() if timestamp is not None else None
    return {"last_price": str(price), "currency": "USD", "market_timestamp": market_time}


async def check_toss(symbol: str = "AAPL", *, client: TossMarketClient | None = None) -> dict:
    """민감정보를 제거한 인증·현재가 조회 보고서를 반환한다.

    주입된 어댑터는 호출자가 계속 관리한다. 어댑터가 주입되지 않으면
    환경변수에서만 인증정보를 읽고 임시 어댑터 하나를 생성한 뒤 닫는다.
    네트워크 호출은 OAuth 인증과 가격 조회에만 사용한다."""
    result = {
        "provider": "toss", "success": False, "symbol": None,
        "authentication": "not_checked", "price_read": "not_checked",
        "last_price": None, "currency": None, "market_timestamp": None,
        "checked_at": now_utc().isoformat(), "price_received_at": None,
        "live_orders_enabled": False, "realtime_feed_verified": False,
        "paper_trading_ready": False,
        "quote_scope": "US feed can cover partial venues; this check does not verify consolidated NBBO or depth",
    }
    if not isinstance(symbol, str):
        return _failure(result, "configuration", "invalid_symbol", "Supply one US ticker, for example AAPL")
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,20}", symbol):
        return _failure(result, "configuration", "invalid_symbol", "Supply one US ticker, for example AAPL")
    result["symbol"] = symbol
    owns_client = client is None
    if owns_client:
        missing = [name for name in REQUIRED_ENVIRONMENT if not os.getenv(name, "").strip()]
        if missing:
            result["missing_environment_variables"] = missing
            return _failure(result, "configuration", "missing_credentials",
                            "Set TOSS_CLIENT_ID and TOSS_CLIENT_SECRET in your local environment; do not paste values into chat")
    stage = "configuration"
    adapter = client
    try:
        if adapter is None:
            adapter = TossMarketClient()
        stage = "authentication"
        token = await adapter.access_token()
        if not isinstance(token, str) or not token.strip():
            return _failure(result, stage, "invalid_auth_response", "The provider did not return a usable authentication response")
        result["authentication"] = "ok"
        # 보고서에 토큰을 저장하거나 표시하지 않는다.
        del token
        stage = "price_read"
        payload = await adapter.prices([symbol])
        result.update(_price_summary(payload, symbol))
        result["price_received_at"] = now_utc().isoformat()
        result["price_read"] = "ok"
        result["success"] = True
        result["message"] = "Authentication and price read succeeded. Real-time feed, quote freshness and paper-trading inputs still require separate verification"
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in {401, 403}:
            message = "The provider rejected access. Check credentials, API permissions and any registered-IP requirements in the provider settings"
        elif status == 429:
            message = "The provider rate limit was reached; retry later"
        else:
            message = "The provider returned an unsuccessful HTTP response; check provider status and API access"
        _failure(result, stage, "http_error", message, http_status=status)
    except httpx.RequestError:
        _failure(result, stage, "network_error", "The connection failed; check your network and provider availability")
    except CapabilityUnavailable:
        _failure(result, stage, "capability_unavailable", "The requested API capability is unavailable; check local configuration and provider access")
    except (ValueError, TypeError, KeyError, AttributeError):
        _failure(result, stage, "invalid_response" if stage != "configuration" else "invalid_configuration",
                 "The response or local configuration could not be validated; no live-feed or trading readiness is established")
    except Exception:
        # 예외에는 응답 본문·토큰·인증정보가 포함될 수 있다.
        # 예상하지 못한 공급자 오류에서도 진단에 이러한 값을 노출하지 않는다.
        _failure(result, stage, "unexpected_error", "The check stopped unexpectedly; no live-feed or trading readiness is established")
    finally:
        if owns_client and adapter is not None:
            try:
                await adapter.aclose()
            except Exception:
                result["cleanup_warning"] = "The temporary API client could not be closed cleanly"
    return result


async def run_check(symbol: str = "AAPL") -> int:
    """민감정보를 제거한 보고서만 출력하고 CLI에서 사용할 종료 코드를 반환한다."""
    result = await check_toss(symbol)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["success"] else 2
