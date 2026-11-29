"""읽기 전용 수집기의 재시도 횟수와 호출 간격을 제한하며 주문 재시도 도구가 아니다."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic

import httpx
from ..performance import measure


class CapabilityUnavailable(RuntimeError):
    pass


class DataQualityError(ValueError):
    pass


class RateLimiter:
    """재시도를 포함한 시작 시점을 직렬화한다. 공급자 하나당 인스턴스 하나를 공유한다."""
    def __init__(self, requests_per_second: float = 5.0):
        if not 0 < requests_per_second <= 20:
            raise ValueError("invalid request rate")
        self.interval = 1 / requests_per_second
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            await asyncio.sleep(max(0.0, self._next - monotonic()))
            self._next = monotonic() + self.interval


def retry_after(value: str | None, fallback: float) -> float:
    if value:
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError):
                return fallback
        # 서버가 지정한 긴 대기 시간은 알리며 임의로 줄이지 않는다.
        if delay > 60:
            raise CapabilityUnavailable("Provider requested a retry after more than 60 seconds; retry later")
        return max(0, delay)
    return fallback


async def get_readonly(client: httpx.AsyncClient, url: str, *, limiter: RateLimiter,
                       attempts: int = 3, allow_not_modified=False, **kwargs) -> httpx.Response:
    """GET 전용이다. 인증 실패 시 인증정보를 반복 교체하지 않고 즉시 실패한다."""
    if not 1 <= attempts <= 5:
        raise ValueError("attempts must be 1..5")
    for attempt in range(attempts):
        if attempt:
            # 읽기 수집기가 설정한 예산을 재시도에도 적용한다. 주문 경로는 사용하지 않는다.
            from ..watchlist.budget import retry_budget
            budget = retry_budget.get()
            if budget is not None:
                budget.take()
        with measure('api_pacing'):
            await limiter.wait()
        try:
            with measure('api_http'):
                response = await client.get(url, **kwargs)
        except (httpx.TimeoutException, httpx.NetworkError):
            if attempt + 1 == attempts:
                raise
            with measure('api_retry_wait'):
                await asyncio.sleep(0.25 * 2**attempt)
            continue
        if response.status_code == 429:
            from ..watchlist.budget import retry_budget
            if retry_budget.get() is not None:
                # 관리형 감시 수집기는 전체 주기를 대기시킨다. 같은 주기에서 재호출하지 않는다.
                response.raise_for_status()
        if response.status_code in {429, 500, 502, 503, 504} and attempt + 1 < attempts:
            with measure('api_retry_wait'):
                await asyncio.sleep(retry_after(response.headers.get("Retry-After"), 0.25 * 2**attempt))
            continue
        if response.status_code==304 and allow_not_modified:return response
        response.raise_for_status()
        return response
    raise AssertionError("unreachable")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
