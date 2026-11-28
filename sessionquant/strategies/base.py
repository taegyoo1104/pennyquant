"""네 가지 실험 규칙이 공유하는 인과성을 지킨 확정 봉 전략 입력."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from hashlib import sha256
from typing import Protocol
from zoneinfo import ZoneInfo

from ..config.settings import Settings
from ..models import Bar, NewsEvent, Signal, StockSnapshot, utc
from ..news.event_filter import positive_event
from ..scanners.stock_scanner import scan


NEW_YORK = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class StrategyContext:
    bars: list[Bar]
    snapshot: StockSnapshot
    news: list[NewsEvent]
    now: datetime
    settings: Settings
    analyses: dict | None = None


class Strategy(Protocol):
    name: str

    def evaluate(self, context: StrategyContext) -> Signal | None: ...


def session_vwap(bars: list[Bar]) -> float | None:
    """사용 가능한 해당 거래일의 봉만으로 계산한 거래량 가중 대표 가격."""
    volume = sum(bar.volume for bar in bars)
    if volume <= 0:
        return None
    return sum((bar.high + bar.low + bar.close) / 3 * bar.volume for bar in bars) / volume


def prepare(context: StrategyContext, minimum_bars: int) -> tuple[list[Bar], NewsEvent] | None:
    """오래되거나 일관되지 않은 입력은 차단하며 미래 관측값은 노출하지 않는다.

    1분 봉은 명시된 종료 시각과 수신 시각이 모두 지난 뒤에만 사용할 수 있다.
    누락된 봉을 재구성하지 않으며 다른 거래일·종목의 자료를 섞지 않는다.
    """
    now = utc(context.now)
    if not scan(context.snapshot, now, context.settings)[0]:
        return None
    symbol = context.snapshot.quote.symbol
    day = now.astimezone(NEW_YORK).date()
    observed: dict[datetime, Bar] = {}
    for bar in context.bars:
        if bar.symbol != symbol:
            continue
        timestamp, received = utc(bar.timestamp), utc(bar.received_at)
        if timestamp > now or received > now or received < timestamp:
            continue
        local = timestamp.astimezone(NEW_YORK)
        if local.date() != day or not time(9, 30) < local.time().replace(tzinfo=None) <= time(16):
            continue
        # 최초 관측을 사용한다. 이후 수정본에는 사후 정보가 포함될 수 있으므로
        # 과거 판단에서 원래 확정 봉을 대체해서는 안 된다.
        observed.setdefault(timestamp, bar)
    bars = [observed[key] for key in sorted(observed)]
    if len(bars) < minimum_bars:
        return None
    if (now - utc(bars[-1].timestamp)).total_seconds() > 60 + context.settings.max_quote_age_seconds:
        return None
    # 전략은 인접한 1분 봉을 비교하며 임의로 누락된 구간을 건너뛰지 않는다.
    recent = bars[-minimum_bars:]
    if any((utc(right.timestamp) - utc(left.timestamp)).total_seconds() != 60 for left, right in zip(recent, recent[1:])):
        return None
    news = positive_event(context.news, symbol, now, context.settings, analyses=context.analyses)
    if news is None:
        return None
    # 촉매를 수신하기 전에 완료된 추세는 해당 촉매에 대한
    # 시장 반응의 증거가 아니다.
    if utc(bars[-1].timestamp) <= utc(news.received_at):
        return None
    return bars, news


def signal(name: str, context: StrategyContext, bar: Bar, news: NewsEvent, reason: str) -> Signal:
    event_time = utc(context.now)
    key = f"{name}:{bar.symbol}:{utc(bar.timestamp).isoformat()}:{news.id}"
    return Signal(
        id=sha256(key.encode()).hexdigest()[:32],
        symbol=bar.symbol,
        strategy=name,
        timestamp=event_time,
        reference_price=bar.close,
        reason=reason,
        news_id=news.id,
    )
