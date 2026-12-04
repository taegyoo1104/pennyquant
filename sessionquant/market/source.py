"""토스 읽기 전용 API에서 시장 확인용 자료를 수집한다.

StockInfo.status=ACTIVE는 상장 상태만 뜻한다. 공식 응답으로 확인하지 못한
미국 거래정지·소수점 지원·계좌 주문 가능성을 생성하지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from time import monotonic
import logging

import httpx

from ..collectors.toss_market import TossMarketClient
from ..models import Bar, Quote, utc
from .bars import session_bounds
from .scanner import InstrumentEligibility
from ..performance import capture, measure


@dataclass
class MarketBatch:
    bars: list[Bar] = field(default_factory=list)
    quotes: list[Quote] = field(default_factory=list)
    eligibility: list[InstrumentEligibility] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    observed_at: datetime | None = None
    cached_bars: list[Bar] = field(default_factory=list)


class TossSessionSource:
    def __init__(self, client: TossMarketClient | None = None, *, candidates_per_cycle: int = 2, clock=None,
                 watchlist=None, max_api_calls=24, light_refresh_seconds=30, ranking_refresh_seconds=60,
                 max_cycle_seconds=15, history_pages_per_cycle=1, on_priority_batch=None, reference_monitor=None,
                 history_store=None, watchlist_candles_per_cycle=4, warmup=None,
                 include_benchmarks=True, current_session_only=False, quote_feed=None):
        if type(include_benchmarks) is not bool or type(current_session_only) is not bool:
            raise ValueError('시장 참조·당일 수집 설정은 불리언이어야 합니다.')
        self.benchmark_symbols=('SPY','QQQ') if include_benchmarks else ()
        self.current_session_only=current_session_only
        self.quote_feed=quote_feed
        if type(candidates_per_cycle) is not int or not 1 <= candidates_per_cycle <= 10:
            raise ValueError("한 주기에 상세 수집할 종목 수는 1~10개입니다")
        self.client = client or TossMarketClient()
        self.owns_client = client is None
        self.candidates_per_cycle = candidates_per_cycle
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.cursor = 0
        self.watchlist = watchlist
        if watchlist is not None:
            from ..watchlist.toss_capitalization import bind_provider
            bind_provider(watchlist,self.client)
        self.max_cycle_seconds = max_cycle_seconds
        self.history_pages_per_cycle = history_pages_per_cycle
        self.on_priority_batch = on_priority_batch
        self.reference_monitor = reference_monitor
        from .close_display import CloseDisplay
        self.close_display = CloseDisplay(watchlist.repo) if watchlist is not None and reference_monitor is not None else None
        self.history_store = history_store
        self.warmup = warmup
        self.watchlist_candles_per_cycle = watchlist_candles_per_cycle
        if type(watchlist_candles_per_cycle) is not int or not 0 <= watchlist_candles_per_cycle <= 10:
            raise ValueError('감시목록 분봉 조회 수는 0~10개입니다.')
        if type(max_cycle_seconds) is not int or not 5 <= max_cycle_seconds <= 30:
            raise ValueError('후보 조회 마감 예산은 5~30초 정수여야 합니다.')
        if type(history_pages_per_cycle) is not int or not 0 <= history_pages_per_cycle <= 3:
            raise ValueError('주기별 과거 봉 보충은 0~3페이지여야 합니다.')
        self.max_api_calls = max_api_calls
        self.light_refresh_seconds = light_refresh_seconds
        self.ranking_refresh_seconds = ranking_refresh_seconds
        if type(max_api_calls) is not int or not 8 <= max_api_calls <= 100:
            raise ValueError('주기별 시세 조회 예산은 8~100회여야 합니다.')
        self._metadata = {}
        self._metadata_at = {}
        self._slow_cycles = []
        self._seen: dict[str, set[tuple]] = {}
        self._bar_evidence = {}
        self._candle_incidents = None
        self._candle_diagnostic_warning_after = 0.0

    async def _legacy_poll(self, symbols: list[str], now: datetime | None = None, *,
                   priority_symbols: tuple[str, ...] | list[str] = ()) -> MarketBatch:
        now = utc(now or self.clock())
        candidates = list(dict.fromkeys(symbol for symbol in symbols if symbol not in {"SPY", "QQQ"}))
        count = min(self.candidates_per_cycle, len(candidates))
        chosen = [candidates[(self.cursor + i) % len(candidates)] for i in range(count)] if candidates else []
        if candidates:
            self.cursor = (self.cursor + count) % len(candidates)
        selected = list(dict.fromkeys([*self.benchmark_symbols, *priority_symbols, *chosen]))
        batch, metadata = MarketBatch(), {}
        try:
            response = await self.client.stocks(selected)
            rows = response if isinstance(response, list) else response.get("stocks", [])
            metadata = {row["symbol"]: row for row in rows if isinstance(row, dict) and row.get("symbol") in selected}
        except Exception as exc:
            batch.errors.append({"symbol": "*", "source": "toss_stocks", "error_type": type(exc).__name__,
                                 "message": "종목 마스터를 확인하지 못했습니다"})
        bounds = session_bounds(now)
        for symbol in selected:
            try:
                bars, before = await self.client.candles(symbol, count=200)
                # 장중 늦게 시작해도 당일 VWAP에 필요한 개장 이후 봉을 확인한다.
                if bounds and bars and min(b.timestamp for b in bars) > bounds[0] and before:
                    previous, _ = await self.client.candles(symbol, count=200, before=utc(before))
                    bars = previous + bars
                batch.bars.extend(self._new_bar_observations(symbol, bars))
            except Exception as exc:
                batch.errors.append({"symbol": symbol, "source": "toss_candles", "error_type": type(exc).__name__,
                                     "message": "확정봉 수집에 실패했습니다"})
        # 오래 걸릴 수 있는 봉 조회를 마친 뒤 호가를 갱신한다.
        for symbol in selected:
            stock = metadata.get(symbol, {})
            exchange = stock.get("market", "UNKNOWN") if stock.get("currency") == "USD" else "UNKNOWN"
            try:
                batch.quotes.append(await self.client.quote(symbol, exchange=exchange, tradable=False))
            except Exception as exc:
                batch.errors.append({"symbol": symbol, "source": "toss_orderbook", "error_type": type(exc).__name__,
                                     "message": "호가 수집에 실패했습니다"})
            if symbol in chosen:
                batch.eligibility.append(InstrumentEligibility(symbol, utc(self.clock()), "toss:stock_info:incomplete",
                                                               exchange=exchange))
        batch.observed_at = utc(self.clock())
        batch.bars.sort(key=lambda bar: (bar.received_at, bar.timestamp, bar.symbol))
        return batch

    async def poll(self, symbols, now=None, *, priority_symbols=()):
        if self.watchlist is None:
            return await self._legacy_poll(symbols, now, priority_symbols=priority_symbols)
        with capture() as timings:
            batch = await self._managed_poll(now, priority_symbols=priority_symbols)
            latest = {'observed_at':utc(self.clock()).isoformat(), **timings.snapshot()}
        self._slow_cycles = sorted([*self._slow_cycles,latest],
            key=lambda row:row['elapsed_seconds'],reverse=True)[:3]
        self.watchlist.repo.set_control('market_performance_v1',{
            'scope':'collector_task','backend':self.watchlist.repo.backend,
            'latest':latest,'slowest_this_process':self._slow_cycles})
        self._record_candle_incidents(latest, utc(self.clock()), priority_symbols)
        return batch

    def _warn_candle_diagnostics(self):
        current = monotonic()
        if current >= self._candle_diagnostic_warning_after:
            self._candle_diagnostic_warning_after = current + 300
            logging.getLogger(__name__).warning('분봉 진단을 갱신하지 못했습니다. 시세 처리는 계속하며 경고는 5분 간격으로 제한합니다.')

    def _refresh_conflict_diagnostics(self, now, priority=()):
        if self.quote_feed is None:
            return
        state = self.watchlist.state
        try:
            self._publish_conflicts(now, priority)
            state['candle_conflicts_status_v1'] = {'status': 'READY', 'observed_at': now.isoformat()}
        except Exception:
            # 오래된 충돌이나 빈 목록을 현재의 확인 결과로 오해하지 않도록 명시한다.
            state.pop('candle_conflicts_v1', None)
            state['candle_conflicts_status_v1'] = {'status': 'UNKNOWN', 'observed_at': now.isoformat()}
            self._warn_candle_diagnostics()

    def _record_candle_incidents(self, performance, now, priority=()):
        if self.quote_feed is None:
            return
        try:
            # 공통 실행기는 같은 REST 클라이언트로 만든 스트림을 생성 이후에 연결한다.
            # 최초 스트림 폴링에서 한 번만 생성하여 진단의 빈도 제한을 유지한다.
            if self._candle_incidents is None:
                from .candle_incidents import CandleIncidents
                self._candle_incidents = CandleIncidents(self.watchlist.repo)
            self._candle_incidents.observe(self.watchlist.state, performance, now, priority=priority)
        except Exception:
            self._warn_candle_diagnostics()

    def restore_seen(self, bars):
        """수정 확인 수신 시각을 포함한 원래 관측을 복원한다."""
        from .candle_revisions import grouped_minutes
        for symbol, values in bars.items():
            self._bar_evidence[symbol] = grouped_minutes(values[-20000:])
            self._seen[symbol] = {(b.timestamp,b.open,b.high,b.low,b.close,b.volume) for b in values[-20000:]}

    def _new_bar_observations(self, symbol, bars):
        from collections import defaultdict
        from .candle_revisions import retain_observation, ordered_observations
        groups = self._bar_evidence.setdefault(symbol, defaultdict(list))
        accepted = []
        for bar in ordered_observations(groups, bars):
            rows = groups[(bar.symbol, bar.timestamp)]
            if retain_observation(rows, bar):
                rows.append(bar)
                accepted.append(bar)
        if accepted:
            values = sorted((b for rows in groups.values() for b in rows),
                            key=lambda b:(b.timestamp,b.received_at))[-20000:]
            from .candle_revisions import grouped_minutes
            self._bar_evidence[symbol] = grouped_minutes(values)
            self._seen[symbol] = {(b.timestamp,b.open,b.high,b.low,b.close,b.volume) for b in values}
        return accepted

    def _conflict_minutes(self, symbol, now):
        from .candle_revisions import conflict_details
        bounds = session_bounds(now)
        if not bounds:
            return set()
        groups = self._bar_evidence.get(symbol,{})
        return set(conflict_details([b for (_, stamp), rows in groups.items()
            if bounds[0] < stamp <= bounds[1] and len(rows)>1 for b in rows], now))

    def _usable_seen_minutes(self, symbol, now):
        return {row[0] for row in self._seen.get(symbol,set())} - self._conflict_minutes(symbol,now)

    def _pending_confirmations(self, symbol, bars, now):
        """이번 응답에서 다시 받은 정착된 원본 분봉만 제한된 재확인 대상으로 삼는다."""
        from .candle_revisions import SOURCE, SETTLE_SECONDS
        returned = {b.timestamp for b in bars if b.timestamp + timedelta(seconds=SETTLE_SECONDS) <= now}
        groups = self._bar_evidence.get(symbol, {})
        return sorted(stamp for stamp in self._conflict_minutes(symbol, now) & returned
                      if all(b.source == SOURCE and b.price_adjustment == 'raw'
                             for b in groups.get((symbol, stamp), [])))

    def _publish_conflicts(self, now, priority=()):
        from .candle_revisions import revision_diagnostic
        active = set(priority) | {r['ticker'] for r in self.watchlist.state.get('focus',[]) if r.get('ticker')}
        details = {}
        for symbol in active:
            stamps = sorted(self._conflict_minutes(symbol,now))
            if stamps:
                groups = self._bar_evidence.get(symbol, {})
                details[symbol] = {'count':len(stamps),'minutes':[t.isoformat() for t in stamps[:3]],
                    'details':[row for t in stamps[:3]
                               if (row := revision_diagnostic(groups[(symbol,t)], now)) is not None]}
        self.watchlist.state['candle_conflicts_v1'] = details

    async def _managed_poll(self, now=None, *, priority_symbols=()):
        from ..watchlist.budget import ReadCallBudget, ReadBudgetExceeded, retry_budget, provider_retry_until
        from .eligibility import toss_eligibility
        import asyncio
        now = utc(now or self.clock())
        started = monotonic()
        optional_deadline = started + self.max_cycle_seconds
        manager, batch = self.watchlist, MarketBatch()
        state = manager.state
        budget = ReadCallBudget(self.max_api_calls)
        token = retry_budget.set(budget)
        priority = list(dict.fromkeys([*priority_symbols, *self.benchmark_symbols]))
        measurements = []
        updated_history = set()
        latest_quotes = {}

        def skipped(source, symbol, optional, reason):
            measurements.append({'source':source,'symbol':symbol,'priority':not optional,'status':reason,
                'read_attempts':0,'duration_seconds':0.0,'observed_at':utc(self.clock()).isoformat()})

        async def call(source, method, *args, symbol='*', optional=False, reserved=0, reserved_seconds=0, **kwargs):
            budget.reserved = 0
            group = 'MARKET_DATA_CHART' if method.__name__ in {'candles','reference_candles'} else 'STOCK_ALL' if method.__name__ == 'stocks_all' else 'STOCK' if method.__name__ == 'stocks' else 'SECTOR' if method.__name__ in {'sectors','sector_stocks'} else 'MARKET_DATA'
            until = state.get('reference_backoff_groups',{}).get(group)
            if until and utc(self.clock()) < utc(until):
                skipped(source,symbol,optional,'provider_group_backoff')
                return None
            if state.get('backoff_until') and utc(self.clock()) < utc(state['backoff_until']):
                skipped(source,symbol,optional,'provider_backoff')
                return None
            available_seconds = optional_deadline-monotonic()
            remaining = available_seconds-reserved_seconds
            if optional and remaining <= 0:
                reason = 'quote_time_reserved' if available_seconds > 0 and reserved_seconds else 'deadline_skipped'
                if available_seconds <= 0:
                    state['optional_deadline_reached'] = True
                skipped(source,symbol,optional,reason)
                return None
            before, began = budget.used, monotonic()
            request_started_at = utc(self.clock()).isoformat()
            status = 'UNKNOWN'
            try:
                budget.reserved = reserved
                budget.take()
                result = await asyncio.wait_for(method(*args, **kwargs), timeout=min(5,remaining)) if optional else await method(*args, **kwargs)
                status = 'ok'
                return result
            except ReadBudgetExceeded:
                state['budget_exhausted'] = True
                status = 'budget_exhausted'
            except Exception as exc:
                status = type(exc).__name__
                error = {'symbol':symbol,'source':source,'error_type':status,
                         'message':'시세 수집 실패: 미확인 자료는 매수 판단에 사용하지 않습니다.'}
                if isinstance(exc,httpx.HTTPStatusError):
                    error['http_status'] = exc.response.status_code
                    if exc.response.status_code == 429:
                        until = provider_retry_until(exc.response.headers.get('Retry-After'),utc(self.clock())).isoformat()
                        if source.startswith(('market_reference:','market_cap:')):
                            state.setdefault('reference_backoff_groups',{})[group] = until
                        else:
                            state['backoff_until'] = until
                batch.errors.append(error)
            finally:
                budget.reserved = 0
                measurements.append({'source':source,'symbol':symbol,'priority':not optional,'status':status,
                    'read_attempts':budget.used-before,'duration_seconds':round(monotonic()-began,3),
                    'started_at':request_started_at,
                    'observed_at':utc(self.clock()).isoformat()})
            return None

        async def metadata(symbols, *, optional=False, reserved_seconds=0):
            missing = [s for s in symbols if s not in self._metadata_at or (utc(self.clock())-self._metadata_at[s]).total_seconds() >= 86400]
            if not missing:
                return
            result = await call('toss_stocks',self.client.stocks,missing,optional=optional,reserved_seconds=reserved_seconds)
            if result is None:
                return
            values = result if isinstance(result,list) else result.get('stocks') if isinstance(result,dict) else None
            if not isinstance(values,list):
                batch.errors.append({'source':'toss_stocks','symbol':'*','error_type':'DataQualityError','message':'종목 마스터 응답 형식 미확인'})
                return
            duplicates = set()
            for row in values:
                symbol = row.get('symbol') if isinstance(row,dict) else None
                if symbol not in missing:
                    continue
                if symbol in duplicates:
                    self._metadata.pop(symbol,None); self._metadata_at.pop(symbol,None)
                    continue
                duplicates.add(symbol)
                self._metadata[symbol] = row
                self._metadata_at[symbol] = utc(self.clock())

        def eligibility(symbol):
            stamp = self._metadata_at.get(symbol,utc(self.clock()))
            return toss_eligibility(symbol,self._metadata.get(symbol),stamp)

        async def quotes(symbols, *, optional=False, reserved=0, reserved_seconds=0):
            for symbol in symbols:
                evidence = eligibility(symbol)
                if self.quote_feed is not None:
                    # 스트림 전달은 봉 조회 HTTP 작업과 독립적이다. 신선한 스트림 자료가 없는
                    # 위험 관리 종목에만 REST 호가장 호출을 사용한다.
                    if symbol not in self.benchmark_symbols:
                        batch.eligibility.append(evidence)
                    if optional:
                        state.setdefault('last_candidate_stream_visit',{})[symbol]=utc(self.clock()).isoformat()
                    if optional or self.quote_feed.latest(symbol,utc(self.clock())) is not None:
                        continue
                before = budget.used
                quote = await call('toss_orderbook',self.client.quote,symbol,exchange=evidence.exchange,
                    tradable=False,symbol=symbol,optional=optional,reserved=reserved,reserved_seconds=reserved_seconds)
                if optional and budget.used > before:
                    manager.scheduler.mark(symbol,utc(self.clock()))
                    if symbol not in {'SPY','QQQ'}:
                        state.setdefault('last_candidate_quote_attempt',{})[symbol] = utc(self.clock()).isoformat()
                if not optional and budget.used > before:
                    state.setdefault('last_priority_quote_attempt',{})[symbol] = utc(self.clock()).isoformat()
                if quote is not None:
                    batch.quotes.append(quote)
                    latest_quotes[symbol] = quote
                    state.setdefault('last_quote_success',{})[symbol] = utc(self.clock()).isoformat()
                if self.quote_feed is None and symbol not in {'SPY','QQQ'}:
                    batch.eligibility.append(evidence)

        async def deliver(*, priority=True):
            nonlocal optional_deadline
            if self.on_priority_batch and (batch.bars or batch.quotes or batch.cached_bars or (self.quote_feed is not None and batch.eligibility)):
                batch.observed_at = utc(self.clock())
                began = monotonic()
                self.on_priority_batch(batch)
                if not priority:
                    # 동기식 엔진/DB 작업을 거칠 때에는 사용하지 않은 요청 시간 구간만
                    # 보존한다. HTTP 시간, 호출 예산이나 재시도 대기 시간을 초기화하지 않는다.
                    elapsed = monotonic()-began
                    optional_deadline += elapsed
                    state['candidate_delivery_seconds'] = round(
                        state.get('candidate_delivery_seconds',0)+elapsed,3)
                batch.bars, batch.quotes, batch.eligibility = [], [], []
                batch.cached_bars = []
                state['priority_delivered_at' if priority else 'candidate_delivered_at'] = utc(self.clock()).isoformat()

        def accept(symbol,bars, *, cached=False):
            nonlocal optional_deadline
            if self.current_session_only:
                bounds=session_bounds(utc(self.clock()))
                bars=[bar for bar in bars if bounds and bounds[0]<bar.timestamp<=bounds[1]]
            if self.history_store is not None and bars and not cached:
                began = monotonic()
                self.history_store.ingest(bars)
                # 엔진 전달과 마찬가지로 동기식 로컬 저장 작업을 거칠 때에는 사용하지 않은
                # HTTP 시간 구간만 보존한다. 이미 쓴 재시도 횟수와 HTTP 시간은 복구하지 않는다.
                elapsed = monotonic()-began
                optional_deadline += elapsed
                state['history_persistence_seconds'] = round(
                    state.get('history_persistence_seconds',0)+elapsed,3)
                updated_history.add(symbol)
            (batch.cached_bars if cached else batch.bars).extend(self._new_bar_observations(symbol, bars))
            if bars and not cached:
                state.setdefault('last_detail_success',{})[symbol] = utc(self.clock()).isoformat()

        def candle_due(symbol):
            last = state.get('last_bars_fetch',{}).get(symbol)
            # 수신 후 60초가 아니라 분 경계마다 한 번 성공하도록 한다.
            # 이전 분에 늦게 도착한 응답 때문에 다음 봉 조회가 미뤄져서는 안 된다.
            minute = utc(self.clock()).replace(second=0,microsecond=0)
            if not last or utc(last).replace(second=0,microsecond=0) < minute:
                return True
            refresh = state.get('candle_refresh_v1',{}).get(symbol,{})
            return bool(self.quote_feed is not None and refresh.get('target_at') == minute.isoformat()
                and refresh.get('status') in {'AWAITING_PUBLICATION', 'AWAITING_CONFIRMATION'}
                and refresh.get('attempts',0) < 3
                and (utc(self.clock())-utc(refresh['attempted_at'])).total_seconds() >= 10)

        async def candles(symbol, *, optional=False, reserved=0, reserved_seconds=0):
            last = state.setdefault('last_bars_fetch',{})
            stamp = utc(self.clock())
            if not candle_due(symbol):
                return
            before = budget.used
            response = await call('toss_candles',self.client.candles,symbol,count=200,symbol=symbol,
                                  optional=optional,reserved=reserved,reserved_seconds=reserved_seconds)
            if budget.used > before:
                manager.scheduler.mark(symbol,utc(self.clock()))
                state.setdefault('last_candle_attempt',{})[symbol] = utc(self.clock()).isoformat()
                if self.quote_feed is not None:
                    target = stamp.replace(second=0,microsecond=0).isoformat()
                    refresh = state.setdefault('candle_refresh_v1',{}).setdefault(symbol,{})
                    attempts = refresh.get('attempts',0) if refresh.get('target_at') == target else 0
                    refresh.update(target_at=target, attempts=attempts+1, attempted_at=utc(self.clock()).isoformat())
            if response is None:
                return
            bars, cursor = response
            accept(symbol,bars)
            if self.quote_feed is not None:
                from .bars import available_minutes
                known = utc(self.clock())
                bounds = session_bounds(stamp)
                target = stamp.replace(second=0,microsecond=0)
                valid = available_minutes(bars,known,symbol)
                latest = valid[-1].timestamp if valid else None
                waiting = bool(bounds and bounds[0] < target <= bounds[1] and
                               (latest is None or latest < target))
                pending = self._pending_confirmations(symbol, bars, known)
                # 응답 자체가 최신이어도 이전 관측과 값이 다르면 확인은 아직 끝나지 않았다.
                # 공개 지연 재조회와 같은 횟수·간격·공유 요청 예산을 사용한다.
                refresh.update(status='AWAITING_PUBLICATION' if waiting else
                    'AWAITING_CONFIRMATION' if pending else 'RECEIVED' if latest else 'NO_CLOSED_BAR',
                    confirmation_pending_count=len(pending),
                    confirmation_minutes=[stamp.isoformat() for stamp in pending[:3]],
                    latest_closed_at=latest.isoformat() if latest else None,
                    received_at=known.isoformat())
            # HTTP 요청이나 저장 작업은 다음 분이 시작된 뒤에 끝날 수 있다.
            # 갱신된 것은 요청을 시작한 분뿐이다.
            last[symbol] = stamp.isoformat()
            progress = state.setdefault('history_progress',{}).setdefault(symbol,{})
            if not progress.get('started') or (progress.get('status') == 'WAITING_DATA' and cursor):
                progress.update(started=True,cursor=cursor,done=not bool(cursor),pages=progress.get('pages',0),
                                status='PAGING' if cursor else 'EXHAUSTED' if bars else 'WAITING_DATA')
            # 재시작·중단 후 당일 구멍이 있으면 오래된 과거 커서보다 해당 구간 복구를 우선한다.
            bounds = session_bounds(stamp)
            if bounds and bars and cursor:
                oldest = min(b.timestamp for b in bars)
                conflicts = self._conflict_minutes(symbol,utc(self.clock()))
                minutes = self._usable_seen_minutes(symbol,utc(self.clock()))
                elapsed = max(0,int((min(stamp,bounds[1])-bounds[0]).total_seconds()//60))
                gap = next((bounds[0]+timedelta(minutes=i) for i in range(1,elapsed+1)
                            if bounds[0]+timedelta(minutes=i) not in minutes),None)
                if (gap and oldest > gap and (progress.get('current_gap_at') != gap.isoformat() or gap in conflicts)
                        and (not progress.get('cursor') or utc(progress['cursor']) < gap)):
                    progress.update(cursor=cursor,done=False,status='PAGING',current_gap_at=gap.isoformat())

        try:
            state['budget_exhausted'] = False
            state['optional_deadline_reached'] = False
            state['pre_focus_phase_seconds'] = None
            state['focus_phase_seconds'] = None
            state['candidate_delivery_seconds'] = 0.0
            state['history_persistence_seconds'] = 0.0
            # 100개 관찰·공급자 갱신보다 먼저 위험 호가를 전달한다. 청산 시계는 별도 실행된다.
            await metadata(priority)
            quote_attempts = state.setdefault('last_priority_quote_attempt',{})
            priority_order = sorted(priority,key=lambda s:(quote_attempts.get(s,''),priority.index(s)))
            await quotes(priority_order)
            await deliver()
            bounds = session_bounds(utc(self.clock()))
            if bounds and utc(self.clock()) >= bounds[1]:
                # 위험 호가 전달과 청산을 먼저 실행한다. 종가 표시 호출은 기존의 선택 작업용
                # 마감 시각, 재시도/대기 정책과 HTTP 예산을 공유한다.
                if self.close_display is not None:
                    async def close_read(symbol):
                        before = budget.used
                        value = await call('display_close', self.client.reference_candles, symbol,
                                           symbol=symbol, interval='1d', count=5, optional=True)
                        return {'data':value, 'received_at':utc(self.clock()).isoformat()} if value is not None or budget.used > before else None
                    await self.close_display.collect(close_read, utc(self.clock()))
                batch.observed_at = utc(self.clock())
                state['priority_phase_seconds'] = round(monotonic()-started,3)
                return batch
            for symbol in manager.scheduler.choose(priority,len(priority)):
                await candles(symbol)
            await deliver()
            state['priority_phase_seconds'] = round(monotonic()-started,3)
            from ..watchlist.toss_capitalization import TossMarketCapProvider
            if isinstance(manager.provider,TossMarketCapProvider):
                async def cap_read(stream,symbol):
                    method,args = ((self.client.sectors,()) if stream=='sectors' else
                                   (self.client.stocks_all,(symbol,)) if stream=='stocks_all' else
                                   (self.client.sector_stocks,(symbol,)))
                    return await call('market_cap:'+stream,method,*args,symbol=symbol or '*',optional=True)
                try:
                    await manager.provider.advance(cap_read,limit=1)
                except (ValueError,TypeError,KeyError):
                    batch.errors.append({'source':'market_cap','symbol':'*','error_type':'DataQualityError',
                                         'message':'토스 종목 목록·시총 형식 미확인; 확인되지 않은 목록으로 매수하지 않습니다.'})
            current_snapshot=manager.store.at(utc(self.clock())) or {}
            force_cap=isinstance(manager.provider,TossMarketCapProvider) and manager.provider.state.get('complete',False) and current_snapshot.get('contract')!='toss_reported_security_krw_v1'
            if isinstance(manager.provider,TossMarketCapProvider) and manager.provider.us_catalog:
                force_cap = manager.provider.state.get('complete',False) and (
                    current_snapshot.get('session_open_at') != manager.provider.state.get('session'))
            await manager.refresh(utc(self.clock()),force=force_cap)
            if self.warmup is not None:
                async def warmup_read(symbol,cursor):
                    return await call('toss_startup_backfill',self.client.candles,symbol,count=200,
                                      before=cursor,symbol=symbol,optional=True)
                with measure('warmup'):
                    await self.warmup.advance(manager,warmup_read,accept,
                        lambda symbol:self._usable_seen_minutes(symbol,utc(self.clock())),priority=priority_symbols,
                        hydrate=lambda symbol,bars:accept(symbol,bars,cached=True))
                await deliver()
                if not self.warmup.control.get('data_ready'):
                    batch.observed_at = utc(self.clock())
                    return batch
            # 위험 자료 전달과 시작 작업에는 느린 동기식 DB 쓰기가 포함될 수 있다.
            # 공유 요청/재시도 횟수를 초기화하거나 공급자의 Retry-After를 우회하지 않고
            # 준비된 후보에 별도의 제한된 시간 구간을 한 번 제공한다.
            focus_started = monotonic()
            state['pre_focus_phase_seconds'] = round(focus_started-started,3)
            optional_deadline = focus_started + self.max_cycle_seconds
            # 호출 횟수를 예약해도 실제 경과 시간은 예약되지 않는다. 가격/순위/봉 조회에서
            # 시간이 초과되더라도 이 동일한 시간 구간의 마지막 부분은 매매 가능한 후보의
            # 호가 조회를 위해 남긴다. 추가 재시도 예산은 부여하지 않는다.
            quote_seconds = 0. if self.quote_feed is not None else min(5., self.max_cycle_seconds / 2)
            state['candidate_quote_reserved_seconds'] = quote_seconds
            pool = manager.light_symbols(utc(self.clock()))
            current = utc(self.clock())
            light_symbols = list(dict.fromkeys([*pool,*self.benchmark_symbols]))
            if light_symbols and (not state.get('last_light_attempt_at') or (current-utc(state['last_light_attempt_at'])).total_seconds() >= self.light_refresh_seconds):
                before = budget.used
                rows = await call('toss_prices',self.client.prices,light_symbols,optional=True,reserved_seconds=quote_seconds)
                if budget.used > before:
                    state['last_light_attempt_at'] = utc(self.clock()).isoformat()
                if rows is not None:
                    try:
                        manager.observe_prices(rows,utc(self.clock())); state['last_light_at'] = utc(self.clock()).isoformat()
                    except (ValueError,TypeError,KeyError):
                        batch.errors.append({'source':'toss_prices','symbol':'*','error_type':'DataQualityError','message':'현재가 배치 검증 실패'})
            if pool and (not state.get('last_ranking_attempt_at') or (current-utc(state['last_ranking_attempt_at'])).total_seconds() >= self.ranking_refresh_seconds):
                before = budget.used
                rows = await call('toss_rankings',self.client.rankings,ranking_type='MARKET_TRADING_AMOUNT',count=100,optional=True,reserved_seconds=quote_seconds)
                if budget.used > before:
                    state['last_ranking_attempt_at'] = utc(self.clock()).isoformat()
                if rows is not None:
                    try:
                        manager.observe_rankings(rows,utc(self.clock())); state['last_ranking_at'] = utc(self.clock()).isoformat()
                    except (ValueError,TypeError,KeyError):
                        state['rankings'] = {}
                        batch.errors.append({'source':'toss_rankings','symbol':'*','error_type':'DataQualityError','message':'거래대금 랭킹 검증 실패'})
            focus = manager.focus(utc(self.clock()))
            # 백그라운드 봉 수집은 후보 호가 조회나 판단을 위한 방문이 아니다.
            # 해당 scheduler.mark()가 아직 분석하지 않은 후보의 처리를 미뤄서는 안 된다.
            candidate_attempts = state.setdefault('last_candidate_stream_visit' if self.quote_feed is not None
                                                  else 'last_candidate_quote_attempt',{})
            def candidate_order(symbol):
                if self.quote_feed is not None:
                    # HTTP 마감 시각이 지나도 스트림 방문은 수행한다.
                    # 실제 봉 조회 시도를 기준으로 순환하므로 앞선 처리 도중 분 경계를 넘었다는
                    # 이유로 뒤의 종목이 매번 차례를 놓치는 일이 없게 한다.
                    attempted = state.get('last_candle_attempt',{}).get(symbol,
                        state.get('last_bars_fetch',{}).get(symbol,''))
                    return (not candle_due(symbol), attempted, candidate_attempts.get(symbol,''), symbol)
                return (candidate_attempts.get(symbol,''), symbol)
            chosen = sorted([s for s in focus if s not in priority],
                            key=candidate_order)[:self.candidates_per_cycle]
            await metadata(chosen,optional=True,reserved_seconds=quote_seconds)
            # 실제 판단에 쓸 후보 호가를 가져오기 전에 해당 후보의 봉을 조회하고 저장한다.
            # 호가를 먼저 전달하면 이전 봉 집합으로 평가하게 되며 이후의 봉/백그라운드
            # 자료 전달 시점에는 이미 오래된 호가일 수 있다. 위의 원래 위험 호가 전달은
            # 유지하며 후보 호가 조회용 호출을 확보한다.
            for symbol in chosen:
                await candles(symbol,optional=True,reserved=0 if self.quote_feed is not None else len(chosen),reserved_seconds=quote_seconds)
            if chosen:
                # 시작/DB 작업 중에 최초 시장 국면용 호가가 오래되었을 수 있다. 동일한 재시도/
                # 마감 예산 안에서 만료가 임박한 관측을 갱신한다. 타임스탬프와 엔진의
                # 30초 제한은 모두 변경하지 않는다.
                current = utc(self.clock())
                refresh_age = 30-min(15,len(chosen)+3)
                references = [s for s in self.benchmark_symbols if s not in latest_quotes or
                    any((current-t).total_seconds() >= refresh_age for t in
                        (latest_quotes[s].timestamp,latest_quotes[s].received_at))]
                for symbol in references:
                    if budget.limit-budget.used <= len(chosen):
                        break
                    await quotes([symbol],optional=True,reserved=len(chosen),reserved_seconds=quote_seconds)
            await quotes(chosen,optional=True)
            # 신선한 호가와 그 판단 사이에 전체 백그라운드 감시 목록을 넣지 않는다.
            # 해당 갱신은 아래에서 별도의 묶음으로 전달한다.
            await deliver(priority=False)
            if self.history_store is not None:
                # 선택적인 참조 자료 작업이 감시 목록의 모든 처리 자리를 차지하지 않도록 한다.
                # 최근 집중 대상 조회가 제한된 백그라운드 처리 자리를 차지해서는 안 된다.
                attempts = state.setdefault('last_candle_attempt',{})
                remaining_symbols = [s for s in pool if s not in priority and s not in chosen and candle_due(s)]
                remaining_symbols.sort(key=lambda s:(attempts.get(s,state.get('last_bars_fetch',{}).get(s,'')),s))
                # 제한된 참조 자료 처리 기회를 한 번 남긴다. 주기 예산을 늘리거나 처리 기한이
                # 된 대기열이 가득 찼다는 이유로 참조 자료 수집을 계속 밀어내지 않는다.
                reference_reserve = int(self.reference_monitor is not None)
                if reference_reserve:
                    optional_deadline -= 2
                try:
                    for symbol in remaining_symbols[:self.watchlist_candles_per_cycle]:
                        if budget.used >= budget.limit-reference_reserve-self.history_pages_per_cycle or monotonic() >= optional_deadline:
                            break
                        before = budget.used
                        await candles(symbol,optional=True)
                        if budget.used > before:
                            state.setdefault('last_watchlist_candle_attempt',{})[symbol] = utc(self.clock()).isoformat()
                finally:
                    if reference_reserve:
                        optional_deadline += 2
            # 백그라운드 봉 갱신을 하나의 엔진 트랜잭션으로 처리한다.
            await deliver(priority=False)
            state['focus_phase_seconds'] = round(monotonic()-focus_started,3)
            if self.reference_monitor is not None:
                async def reference_read(stream,symbol):
                    reference_symbols=list(self.reference_monitor.symbols)
                    methods = {'stocks':(self.client.stocks,(reference_symbols,),{}),
                               'prices':(self.client.prices,(reference_symbols,),{}),
                               'orderbook':(self.client.orderbook,(symbol,),{}),
                               'candle':(self.client.reference_candles,(symbol,),{}),
                               'daily':(self.client.reference_candles,(symbol,),{'interval':'1d','count':5})}
                    method,args,kwargs = methods[stream]
                    before_errors = len(batch.errors)
                    value = await call('market_reference:'+stream,method,*args,symbol=symbol,optional=True,**kwargs)
                    error = None
                    if value is None:
                        last_error = batch.errors[-1] if len(batch.errors)>before_errors else {}
                        error = 'http_'+str(last_error['http_status']) if last_error.get('http_status') else last_error.get('error_type','budget_or_backoff_or_deadline')
                    return {'data':value,'error':error,'received_at':utc(self.clock()).isoformat()}
                # 참조 자료는 후보/감시 목록 자료 처리 후 남은 용량을 사용한다.
                allowance = max(0,budget.limit-budget.used-self.history_pages_per_cycle)
                await self.reference_monitor.poll(reference_read,limit=allowance)
            history = state.setdefault('history_progress',{})
            history_targets = [*priority,*focus,*(pool if self.history_store is not None else [])]
            order = sorted([s for s in dict.fromkeys(history_targets) if history.get(s,{}).get('cursor') and not history[s].get('done')],
                           key=lambda s:(history[s].get('last_attempt_at',''),s))
            bounds = session_bounds(utc(self.clock()))
            if self.current_session_only and not bounds:
                order=[]
            if bounds:
                # SPY/QQQ의 시장 국면/VWAP에는 주식 RVOL용 이전 20거래일이 아니라
                # 현재 거래 세션이 필요하다. 페이지 조회가 개장 시점을 넘어가면 중단한다.
                # 이는 검색 범위를 기록할 뿐 검증된 분봉 확보율을 기록하는 것은 아니다.
                # candles()는 늦은 재시작 후 현재 거래 세션의 공백을 다시 조회 대상으로 설정한다.
                for symbol in order[:]:
                    if (self.current_session_only or symbol in {'SPY','QQQ'}) and utc(history[symbol]['cursor']) <= bounds[0]:
                        history[symbol].update(done=True,status='SESSION_WINDOW_REACHED')
                        order.remove(symbol)
            for symbol in order[:self.history_pages_per_cycle]:
                progress = history[symbol]
                cursor = progress['cursor']
                bounds = session_bounds(utc(self.clock()))
                if (self.history_store is not None and utc(cursor) <= (bounds[0] if bounds else utc(self.clock()))
                        and self.history_store.ready(symbol,utc(self.clock()))):
                    progress.update(done=True,status='WINDOW_CACHED')
                    continue
                progress['last_attempt_at'] = utc(self.clock()).isoformat()
                response = await call('toss_history_backfill',self.client.candles,symbol,count=200,before=utc(cursor),symbol=symbol,optional=True)
                if response is None:
                    continue
                bars, following = response
                accept(symbol,bars)
                progress['pages'] += 1
                progress['last_received_at'] = utc(self.clock()).isoformat()
                if bars:
                    progress['oldest_at'] = min(b.timestamp for b in bars).isoformat()
                stalled = bool(following and utc(following) >= utc(cursor))
                reached = bool(bars and min(b.timestamp for b in bars) < utc(self.clock())-timedelta(days=45))
                progress['status'] = 'CURSOR_STALLED' if stalled else 'EXHAUSTED' if not following else 'WINDOW_REACHED' if reached else 'PAGING'
                progress['done'] = not following or stalled or reached
                progress['cursor'] = following
            batch.observed_at = utc(self.clock())
            if self.history_store is not None:
                self.history_store.publish(pool,batch.observed_at,updated=updated_history)
            batch.bars.sort(key=lambda bar:(bar.received_at,bar.timestamp,bar.symbol))
            return batch
        finally:
            retry_budget.reset(token)
            state.update(last_cycle_at=utc(self.clock()).isoformat(),last_cycle_calls=budget.used,
                cycle_call_budget=budget.limit,last_cycle_duration_seconds=round(monotonic()-started,3),
                auth_calls_in_budget=False,read_measurements=measurements,
                provider_read_observations=getattr(self.client,'read_observations',{}),
                candle_observations=getattr(self.client,'candle_observations',{}))
            with measure('watchlist_publish'):
                current = utc(self.clock())
                # 기존 제어 저장 직전에 갱신하므로 추가 쓰기나 한 주기 늦은 충돌 상태를 만들지 않는다.
                self._refresh_conflict_diagnostics(current, priority_symbols)
                manager.publish(current,priority_symbols=priority_symbols)
            if self.close_display is not None:
                current = utc(self.clock())
                captured = self.close_display.state.get('captured_at')
                if not captured or (current - utc(captured)).total_seconds() >= 60:
                    self.close_display.capture(manager.repo.get_control('watchlist_dashboard_v1', {}) or {}, current)

    async def aclose(self):
        if self.owns_client:
            await self.client.aclose()
