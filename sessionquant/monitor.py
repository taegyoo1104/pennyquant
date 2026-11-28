"""매매 엔진을 만들지 않고 토스 현재가를 관측한다.

OAuth 토큰과 일괄 가격 조회 경로만 사용한다. 가격 관측은
매수·매도 양방향 호가나 검증된 실시간 시세, 매매 허가를 의미하지 않는다."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import math
import os
from pathlib import Path
import re

import httpx

from .collectors.common import CapabilityUnavailable, DataQualityError, now_utc
from .collectors.toss_market import TossMarketClient
from .connection import REQUIRED_ENVIRONMENT, _price_summary
from .database.repository import KINDS, Repository
from .locking import exclusive_lock


SOURCE = {"synthetic": False, "label": "Toss observed prices, partial venues, not NBBO"}


def _configuration(symbols: list[str], interval_seconds: float, max_cycles: int | None) -> list[str]:
    if not isinstance(symbols, list) or not 1 <= len(symbols) <= 20:
        raise ValueError("Supply between 1 and 20 US ticker symbols")
    normalized = []
    for symbol in symbols:
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9.\-]{1,20}", symbol.strip().upper()):
            raise ValueError("Supply valid US ticker symbols, for example AAPL")
        normalized.append(symbol.strip().upper())
    if (isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float))
            or not math.isfinite(interval_seconds) or interval_seconds < 1):
        raise ValueError("The polling interval must be finite and at least one second")
    if max_cycles is not None and (isinstance(max_cycles, bool) or not isinstance(max_cycles, int) or max_cycles < 1):
        raise ValueError("max_cycles must be a positive integer or None")
    return list(dict.fromkeys(normalized))


def _guard_database(repo: Repository) -> None:
    runtime_kind = repo.get_control("runtime_kind")
    if repo.load_state() is not None or runtime_kind not in (None, "toss_monitor"):
        raise ValueError("This database belongs to a paper or another runtime; use a separate Toss monitor database")
    # 관측 기록은 있지만 용도 표시가 없는 DB는 이전 모의매매·데모 DB일 수 있다.
    # 비어 있고 다른 실행에서 사용하지 않는 DB에만 새 실행 식별자를 지정한다.
    if runtime_kind is None and (repo.get_control("source") is not None or any(repo.all(kind) for kind in KINDS)):
        raise ValueError("This database already contains unclaimed data; use a separate Toss monitor database")


def _save_status(repo: Repository, status: dict) -> None:
    repo.set_control("monitor", status)
    repo.set_control("runtime", {
        "mode": "monitor", "provider": "toss", "strategy": None,
        "last_event": status["last_success"], "halt_reasons": [],
    })


def _error(code: str, message: str, *, stage: str = "price_read", http_status: int | None = None) -> dict:
    result = {"code": code, "stage": stage, "message": message}
    if http_status is not None:
        result["http_status"] = http_status
    return result


def _safe_error(exc: Exception, adapter: TossMarketClient) -> dict:
    # 알려진 요청 경로만 검사하고 요청이나 예외를 직렬화하지 않는다.
    stage = "price_read" if getattr(adapter, "_token", "") else "authentication"
    if isinstance(exc, httpx.HTTPStatusError):
        stage = "authentication" if exc.request.url.path == "/oauth2/token" else "price_read"
        status = exc.response.status_code
        if status in (401, 403):
            message = "The provider rejected access; check credentials, permissions and registered-IP requirements"
        elif status == 429:
            message = "The provider rate limit was reached; retry later"
        else:
            message = "The provider returned an unsuccessful HTTP response; check provider status and API access"
        return _error("http_error", message, stage=stage, http_status=status)
    if isinstance(exc, httpx.RequestError):
        return _error("network_error", "The connection failed; check network and provider availability", stage=stage)
    if isinstance(exc, CapabilityUnavailable):
        return _error("capability_unavailable", "The API capability is unavailable; check local configuration and access", stage=stage)
    if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)):
        return _error("invalid_response", "The provider response could not be validated", stage=stage)
    return _error("unexpected_error", "The price monitor stopped unexpectedly", stage=stage)


def _observations(payload, symbols: list[str], received_at: str) -> tuple[list[dict], list[str], list[str]]:
    if not isinstance(payload, list):
        raise DataQualityError("invalid price response")
    rows, missing, invalid = [], [], []
    for symbol in symbols:
        matches = [item for item in payload if isinstance(item, dict) and item.get("symbol") == symbol]
        if not matches:
            missing.append(symbol)
            continue
        try:
            summary = _price_summary(payload, symbol)
        except (ValueError, TypeError, KeyError, AttributeError):
            invalid.append(symbol)
            continue
        rows.append({
            "id": symbol, "symbol": symbol, "last_price": summary["last_price"],
            "currency": "USD", "timestamp": summary["market_timestamp"],
            "received_at": received_at, "source": "toss",
        })
    return rows, missing, invalid


async def monitor_toss(symbols: list[str], db_path: Path, *, interval_seconds: float = 3,
                       max_cycles: int | None = None, client: TossMarketClient | None = None,
                       on_ready: Callable[[], None] | None = None) -> int:
    """중지할 때까지 관측 가격을 저장하고 정상 종료는 0, 안전하게 처리한 실패는 2를 반환한다.

    주입된 어댑터는 호출자가 계속 관리한다. 임대 잠금은 검증·시작·
    모든 조회·정리 과정에 걸쳐 유지한다. 중지 상태를 기록한 뒤 취소를 전파한다.
    실패로 인해 토큰을 재발급하거나 추가 조회 주기를 시작하지 않는다."""
    symbols = _configuration(symbols, interval_seconds, max_cycles)
    db_path = Path(db_path)
    with exclusive_lock(Path(str(db_path) + ".engine.lock"), message="another engine is already using this database"):
        repo = Repository(db_path)
        adapter = client
        owns_client = client is None
        initialized = failed = False
        status = None
        try:
            _guard_database(repo)
            previous = repo.get_control("monitor", {})
            status = {
                "provider": "toss", "status": "starting", "symbols": symbols,
                "interval_seconds": interval_seconds, "last_success": previous.get("last_success"),
                "error": None, "mode": "monitor", "feed_verified": False, "trading_enabled": False,
                "missing_symbols": [], "invalid_symbols": [],
            }
            with repo.transaction():
                repo.set_control("runtime_kind", "toss_monitor")
                repo.set_control("source", SOURCE)
                _save_status(repo, status)
            initialized = True
            if on_ready is not None:
                on_ready()
            if adapter is None:
                if any(not os.getenv(name, "").strip() for name in REQUIRED_ENVIRONMENT):
                    status.update(status="error", error=_error("missing_credentials",
                        "Set TOSS_CLIENT_ID and TOSS_CLIENT_SECRET in the local environment", stage="configuration"))
                    failed = True
                    with repo.transaction():
                        _save_status(repo, status)
                    return 2
                try:
                    adapter = TossMarketClient()
                except Exception:
                    status.update(status="error", error=_error("invalid_configuration",
                        "The local API configuration could not be validated", stage="configuration"))
                    failed = True
                    with repo.transaction():
                        _save_status(repo, status)
                    return 2
            cycle = 0
            while max_cycles is None or cycle < max_cycles:
                try:
                    # 어댑터는 필요할 때 인증하고 캐시된 토큰을 재사용한다.
                    payload = await adapter.prices(symbols)
                    received_at = now_utc().isoformat()
                    rows, missing, invalid = _observations(payload, symbols, received_at)
                except Exception as exc:
                    status.update(status="error", error=_safe_error(exc, adapter))
                    failed = True
                    with repo.transaction():
                        _save_status(repo, status)
                    return 2
                next_status = {**status, "missing_symbols": missing, "invalid_symbols": invalid}
                if rows:
                    next_status["last_success"] = received_at
                if missing or invalid:
                    code = "invalid_response" if invalid else ("partial_data" if rows else "no_data")
                    next_status.update(status="error", error=_error(code,
                        "Prices are missing or invalid for requested symbols; previous observations were retained"))
                else:
                    next_status.update(status="connected", error=None)
                try:
                    with repo.transaction():
                        for row in rows:
                            repo.record("stocks", row)
                            repo.record("price_samples", {**row, "id": f"{row['symbol']}:{received_at}"})
                        _save_status(repo, next_status)
                except Exception:
                    # 조회가 롤백되면 성공 수신 시각을 갱신하지 않는다.
                    status.update(status="error", error=_error("storage_error",
                        "Price observations could not be saved; the monitor stopped", stage="persistence"))
                    failed = True
                    try:
                        with repo.transaction():
                            _save_status(repo, status)
                    except Exception:
                        # 디스크·연결 오류로 진단 기록 저장도 실패할 수 있다.
                        # 이때도 원본 예외를 노출하지 않는다.
                        pass
                    return 2
                status = next_status
                failed = bool(missing or invalid)
                if failed:
                    return 2
                cycle += 1
                if max_cycles is None or cycle < max_cycles:
                    await asyncio.sleep(interval_seconds)
            return 0
        finally:
            try:
                try:
                    if initialized and not failed:
                        status["status"] = "stopped"
                        with repo.transaction():
                            _save_status(repo, status)
                finally:
                    if owns_client and adapter is not None:
                        try:
                            await adapter.aclose()
                        except Exception:
                            if initialized:
                                status["cleanup_warning"] = "The temporary API client could not be closed cleanly"
                                try:
                                    with repo.transaction():
                                        _save_status(repo, status)
                                except Exception:
                                    pass
            finally:
                repo.close()
