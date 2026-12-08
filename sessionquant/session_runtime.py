"""로컬 모의 운영, 기록 재생, 뉴스 배경 작업 및 대시보드 실행."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .database.repository import Repository
from .locking import exclusive_lock
from .market.source import TossSessionSource
from .market.universe import UniverseStore
from .models import jsonable, utc
from .notifications import DesktopNotifier, dashboard_environment
from .portfolio.models import PortfolioSettings
from .session_config import SessionConfig
from .session_engine import SessionEngine, event_time


def bind_runtime(repo, *, source: str, identity: str, synthetic: bool = False, environment='PAPER_LOCAL'):
    expected = {"version": 2, "environment": environment, "source": source,
                "identity": identity, "synthetic": synthetic, "live_orders_enabled": False}
    previous = repo.get_control("sq_runtime")
    if previous is not None and previous != expected:
        raise ValueError("저장된 실행 자료 또는 모드가 다릅니다. 별도 DB를 사용하세요.")
    if repo.load_state() and previous is None:
        raise ValueError("기존 장부를 새 실행으로 덮어쓸 수 없습니다.")
    repo.set_control("sq_runtime", expected)


def _open(repo_path, backend=None):
    """DB 연결보다 먼저 파일 잠금을 잡고 종료 시 역순으로 해제한다."""
    stack = ExitStack()
    try:
        stack.enter_context(exclusive_lock(str(repo_path) + ".engine.lock", message="다른 엔진이 이 실행 공간을 사용 중입니다."))
        repo = Repository(repo_path, backend=backend)
        stack.callback(repo.close)
        stack.enter_context(repo.engine_lease())
        return stack, repo
    except BaseException:
        stack.close()
        raise


def replay_session(input_path: Path, db_path: Path, universe_path: Path, *, strategy="pullback", resume=False,
                   synthetic=False, backend=None, settings=None, use_news=True, use_market_filter=True, watchlist_history=None, exit_policy=None,
                   capital_flows=None):
    tape = input_path.read_bytes()
    identity = sha256(tape + b"\x00" + universe_path.read_bytes()).hexdigest()
    records = [json.loads(line) for line in tape.splitlines() if line.strip()]
    previous = None
    for raw in records:
        available = event_time(raw)
        if previous and available < previous:
            raise ValueError("재생 자료는 실제 수신 시각 순서로 정렬되어야 합니다.")
        previous = available
    if not records:
        raise ValueError("재생할 이벤트가 없습니다.")
    from .backtest.capital_flows import normalize_flows, flow_document
    from .portfolio.models import serialize
    flows = normalize_flows(capital_flows, starts_at=event_time(records[0]), ends_at=event_time(records[-1]))
    if flows:
        # 입출금 일정 변경을 같은 장부의 재개로 오인하지 않도록 입력 식별에 포함한다.
        identity = sha256(identity.encode() + b'\x00capital-flows-v1\x00' +
                          json.dumps(flow_document(flows), sort_keys=True).encode()).hexdigest()
    universe = UniverseStore(universe_path)
    if not universe.members(event_time(records[0])):
        raise ValueError("첫 이벤트 당시 확인 가능한 구성 종목 이력이 없습니다. 현재 목록을 과거에 적용하지 않습니다.")
    stack, repo = _open(db_path, backend)
    with stack:
        if repo.load_state() and not resume:
            raise ValueError("기존 장부를 복구하려면 --resume 또는 새로운 --db를 지정하세요.")
        bind_runtime(repo, source="replay", identity=identity, synthetic=synthetic)
        watchlist_policy = None
        if watchlist_history is not None:
            from .watchlist.selection import HistoricalWatchlistPolicy
            history = json.loads(Path(watchlist_history).read_text(encoding='utf-8-sig'))
            watchlist_policy = HistoricalWatchlistPolicy(history, universe, allow_synthetic=synthetic)
            digest = sha256(Path(watchlist_history).read_bytes()).hexdigest()
            previous_digest = repo.get_control('watchlist_replay_history_digest')
            if previous_digest is not None and previous_digest != digest:
                raise ValueError('감시목록 재생 이력이 변경됐습니다. 별도 실행 공간을 사용하세요.')
            repo.set_control('watchlist_replay_history_digest', digest)
        elif repo.get_control('watchlist_replay_history_digest'):
            raise ValueError('복구할 때 이전 감시목록 이력을 다시 지정하세요.')
        engine = SessionEngine(repo, universe, strategy=strategy, restore=resume, synthetic=synthetic,
                               settings=settings, use_news=use_news, use_market_filter=use_market_filter, watchlist_policy=watchlist_policy,exit_policy=exit_policy)
        index = engine.cursor
        if type(index) is not int or not 0 <= index <= len(records):
            raise ValueError("저장된 재생 커서가 올바르지 않습니다.")
        flow_index = repo.get_control('replay_capital_flow_cursor', 0)
        if type(flow_index) is not int or not 0 <= flow_index <= len(flows):
            raise ValueError('저장된 입출금 재생 커서가 올바르지 않습니다.')
        expected_flows = sum(flow['occurred_at'] <= event_time(records[index-1]) for flow in flows) if index else 0
        if flow_index != expected_flows or engine.broker.capital.capital_revision != flow_index:
            raise ValueError('입출금 장부와 시장 자료 재생 커서가 일치하지 않습니다.')
        for flow in flows[:flow_index]:
            if engine.broker.capital.existing(flow['event_id'], flow['amount'], flow['occurred_at']) is None:
                raise ValueError('이미 적용한 입출금의 확인 기록이 없습니다.')
        while index < len(records):
            now = event_time(records[index])
            end = index + 1
            while end < len(records) and event_time(records[end]) == now:
                end += 1
            # 입출금·성과 관측·시장 입력 커서를 함께 커밋한다. 재개 때 같은 입금이
            # 다시 적용되지 않으며, 입출금만으로 가상의 시세·전략 판단을 만들지 않는다.
            with repo.transaction():
                while flow_index < len(flows) and flows[flow_index]['occurred_at'] <= now:
                    flow = flows[flow_index]
                    engine.broker.apply_capital_flow(flow['event_id'], flow['amount'], flow['occurred_at'])
                    repo.record('account_snapshots', {'id': 'capital:' + flow['event_id'],
                        'timestamp': flow['occurred_at'], 'capital_flow_id': flow['event_id'],
                        **serialize(engine.broker.get_account())})
                    flow_index += 1
                engine.apply_batch(records[index:end], now, cursor=end)
                if flows:
                    repo.set_control('replay_capital_flow_cursor', flow_index)
            index = end
        return {"state": engine.broker.to_state(), "context": repo.get_control("sessionquant_context"),
                "fills": jsonable(engine.broker.fills), "orders": jsonable(list(engine.broker.orders.values())),
                "curve": repo.all("account_snapshots"), "regimes": repo.all("market_regimes"),
                'capital_flows': flow_document(flows),
                'risk_decisions':[row for row in repo.all('pipeline_status') if row.get('kind') == 'risk_decision']}


def batch_events(batch, *, delivered_at: datetime | None = None,
                 last_time: datetime | None = None, delayed_quotes: bool = False) -> list[dict]:
    """늦게 도착한 봉·상장 근거의 원본 시각을 갱신하지 않고 보관한다.

    REST는 기존 처리 기준 시각 동작을 유지한다. 스트림 모드는 전달 시점에
    늦은 호가를 명시적으로 수용하되 체결은 원래 시각과 호가장 ID를 검사한다."""
    result = [{"kind": "bar", "data": jsonable(x)} for x in batch.bars]
    result += [{"kind":"bar","data":jsonable(x),"restored_at":jsonable(batch.observed_at)}
               for x in getattr(batch,'cached_bars',())]
    result += [{"kind": "quote", "data": jsonable(x)} for x in batch.quotes]
    result += [{"kind": "eligibility", "data": jsonable(x)} for x in batch.eligibility]
    if last_time is not None:
        retained = []
        for raw in result:
            if event_time(raw) < last_time:
                if raw['kind'] not in {'bar', 'eligibility'} and not (delayed_quotes and raw['kind']=='quote'):
                    continue
                if delivered_at is None:
                    raise ValueError('지연 자료에는 실제 전달 시각이 필요합니다.')
                raw = {**raw, 'delivered_at': utc(delivered_at).isoformat()}
            retained.append(raw)
        result = retained
    return sorted(result, key=event_time)


async def run_session(config: SessionConfig, *, no_dashboard=False, port=8501, max_cycles=None,
                      desktop_notifications=True, live_context=None):
    from .market_shutdown import with_graceful_sigterm
    return await with_graceful_sigterm(lambda: _run_session(config, no_dashboard=no_dashboard,
        port=port, max_cycles=max_cycles, desktop_notifications=desktop_notifications, live_context=live_context))


async def _run_session(config: SessionConfig, *, no_dashboard=False, port=8501, max_cycles=None,
                       desktop_notifications=True, live_context=None):
    live = live_context is not None
    if live:
        from .live.strategy_config import LiveStrategyConfig
        if not isinstance(config, LiveStrategyConfig) or not live_context.acknowledged:
            raise ValueError('실계좌 전용 설정과 명시적 주문 활성화가 필요합니다.')
    elif config.environment != 'PAPER_LOCAL':
        raise ValueError('일반 실행은 모의매매만 허용합니다.')
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        raise ValueError("max_cycles는 1 이상이어야 합니다.")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("대시보드 포트는 1024~65535여야 합니다.")
    os.environ["SQ_DB_BACKEND"] = config.database_backend
    os.environ["SQ_ENVIRONMENT"] = config.environment
    universe = UniverseStore(config.universe_path)
    now = datetime.now(timezone.utc)
    if config.universe_source == 'sp500' and not universe.members(now):
        if config.source == "file":
            raise ValueError("유효한 S&P 500 구성 이력이 없습니다. universe-refresh 또는 출처가 있는 이력을 준비하세요.")
        await universe.refresh_public()
    stack, repo = _open(config.db_path, config.database_backend)
    market = news = market_task = news_task = account_task = dashboard = None
    explainer = explanation_task = explanation_owner = None
    quote_feed = quote_task = quote_delivery = None
    benchmark_feed = benchmark_task = None
    order_worker = order_task = order_stop = None
    live_residual = False
    quote_batch_seconds=0.
    notifier = DesktopNotifier(enabled=desktop_notifications)
    engine = None
    watchlist = None
    with stack:
        try:
            identity = str(config.input_path.resolve()) if config.input_path else ("toss-readonly-websocket-v1" if config.quote_transport=="websocket" else "toss-readonly")
            execution_broker = None
            if live:
                from .live.strategy_runtime import account_lease, bind_live_identity
                from .live.portfolio import LivePortfolioBroker
                stack.enter_context(account_lease(repo, live_context.account_seq))
                bind_live_identity(repo, config, live_context.account_seq)
                execution_broker = LivePortfolioBroker(PortfolioSettings(**config.portfolio), repo, live_context.account_seq)
            bind_runtime(repo, source=config.source, identity=identity, environment=config.environment)
            if config.news_enabled:
                from .macro.models import LLMSettings
                from .macro.service import NewsPipeline
                news = NewsPipeline(repo, companies=config.companies, settings=LLMSettings.from_dict(config.llm),
                                    include_alpaca=config.include_alpaca,
                                    macro_refresh_seconds=config.macro_news_refresh_seconds,
                                    company_refresh_seconds=config.company_news_refresh_seconds,
                                    calendar_refresh_seconds=config.economic_calendar_refresh_seconds,
                                    company_max_age_hours=config.company_new_analysis_max_age_hours,
                                    macro_max_age_hours=config.macro_new_analysis_max_age_hours,
                                    calendar_enabled=True,enrichment_policies=config.news_enrichment.get('publishers',{}),
                                    weekend_slowdown=config.news_weekend_slowdown,
                                    enrichment_min_chars=config.news_enrichment.get('min_chars',300),
                                    enrichment_min_sentences=config.news_enrichment.get('min_sentences',3),
                                    audit_settings=config.llm_debug_audit,macro_context_llm=config.macro_context_llm,
                                    environment=config.environment,regular_session_analysis=True)
            from .trading_controls import begin_session
            control_state=begin_session(repo,mode='live' if live else 'paper',
                **({'account_seq':live_context.account_seq, 'armed':True} if live else {}))
            from .trading_controls import finish_session
            stack.callback(finish_session,repo,control_state)
            if config.watchlist_enabled:
                from .watchlist.selection import WatchlistManager
                from .watchlist.history_selection import DailyHistorySelection
                if config.source == 'toss' and config.strategy != 'pullback_simple':control_state['data_ready'] = False
                watchlist = WatchlistManager(repo, universe, config,
                    history_selection=DailyHistorySelection(repo,startup_pending=True) if config.source == 'toss' and config.strategy != 'pullback_simple' else None)
            from .market_reference.risk import MacroReferenceRiskMonitor
            from .market_reference.settings import reference_settings
            reference_config = reference_settings(config.market_reference)
            # 정보 카드는 선택적 참고 자료 수집기를 사용하며
            # 우선 매매 데이터 경로나 시장 방향 진입 필터를 사용하지 않는다.
            include_benchmarks = config.market_filter_enabled or config.focus_selection!='turnover'
            reference_risk = MacroReferenceRiskMonitor(repo,config.macro_reference_filter)
            engine = SessionEngine(repo, universe, strategy=config.strategy, settings=PortfolioSettings(**config.portfolio),
                                   restore=bool(repo.load_state()), risk_provider=news,control_state=control_state, watchlist_policy=watchlist,
                                   strict_market_data=True, use_market_filter=config.market_filter_enabled, macro_reference_risk=reference_risk, record_inputs=config.recording_enabled,
                                   candidate_settings=config.candidate_selection,paper_data_policy=config.paper_data_policy,
                                   benchmark_collection_enabled=include_benchmarks if config.source=='toss' else None,
                                   market_reference_symbols=(reference_config['symbols'] if reference_config['enabled'] else [])
                                   if config.source=='toss' else None,
                                   execution_clock=(lambda: datetime.now(timezone.utc)) if config.source=='toss' else None,
                                   quote_recovery_wait=config.quote_transport=='websocket',
                                   submission_quote_buys=config.submission_quote_buys,
                                   submission_quote_sells=config.submission_quote_sells,auxiliary_storage=config.auxiliary_storage,
                                   execution_broker=execution_broker,
                                   live_entry_check=live_context.eligibility_verifier if live else None)
            if config.recording_enabled:
                from .research.journal import start,stop
                start(repo,engine,source=config.source)
                stack.callback(stop,repo)
            for snapshot in universe.snapshots:
                repo.record("universe_history", snapshot)
            if config.source == "toss":
                from .market.history import HistoryStore
                history_store = HistoryStore(repo) if watchlist is not None and config.strategy != "pullback_simple" else None
                warmup = None
                if history_store is not None:
                    from .market.warmup import StartupWarmup
                    warmup = StartupWarmup(repo,history_store,watchlist.history_selection,control_state)
                    engine.market.history_provider = lambda symbol,stamp: history_store.load(symbol,stamp,record=config.recording_enabled)
                def receive_priority(batch):
                    # 위험 자료는 후보 탐색 완료를 기다리지 않고 단일 작성자 엔진에 전달한다.
                    observed_at = datetime.now(timezone.utc)
                    raw = batch_events(batch, delivered_at=observed_at, last_time=engine.last_time,
                        delayed_quotes=config.quote_transport=="websocket")
                    engine.apply_batch(raw,observed_at)
                from .market_reference.collector import MarketReferenceMonitor
                reference = MarketReferenceMonitor(repo,clock=lambda:datetime.now(timezone.utc),
                    price_seconds=reference_config['price_seconds'],candle_seconds=reference_config['candle_seconds'],
                    calls_per_cycle=reference_config['calls_per_cycle'],symbols=reference_config['symbols'],
                    display_only=reference_config['display_only'],stream_prices=reference_config['websocket_chart']) if reference_config['enabled'] else None
                market = TossSessionSource(candidates_per_cycle=config.symbols_per_cycle, watchlist=watchlist,
                    max_api_calls=config.max_api_calls_per_cycle, light_refresh_seconds=config.light_refresh_seconds,
                    ranking_refresh_seconds=config.ranking_refresh_seconds,max_cycle_seconds=config.max_cycle_seconds,
                    history_pages_per_cycle=config.history_pages_per_cycle,on_priority_batch=receive_priority,reference_monitor=reference,
                    history_store=history_store,watchlist_candles_per_cycle=config.watchlist_candles_per_cycle,warmup=warmup,
                    include_benchmarks=include_benchmarks,
                    current_session_only=config.strategy=='pullback_simple')
                if config.quote_transport == 'websocket':
                    from .collectors.toss_quote_feed import TossQuoteFeed
                    from .market.live_quotes import LiveQuoteDelivery
                    quote_feed=TossQuoteFeed(market.client,max_age_seconds=min(
                        engine.broker.settings.max_quote_age_seconds,engine.market.max_quote_age_seconds))
                    quote_delivery=LiveQuoteDelivery(quote_feed)
                    market.quote_feed=quote_feed
                    engine.quote_entry_guard=lambda symbol,stamp: quote_delivery.entry_allowed(
                        symbol,stamp,known_quotes=engine.market.quotes)
                    engine.quote_entry_evidence=quote_delivery.entry_evidence
                    quote_task=asyncio.create_task(quote_feed.run())
                    if reference_config['websocket_chart']:
                        from .market_reference.trade_feed import BenchmarkTradeFeed, VIEW as BENCHMARK_VIEW
                        benchmark_feed=BenchmarkTradeFeed(market.client,symbols=reference_config['symbols'],
                            restored=repo.get_control(BENCHMARK_VIEW,{}))
                        benchmark_task=asyncio.create_task(benchmark_feed.run())
                if not benchmark_feed:
                    from .market_reference.trade_feed import VIEW as BENCHMARK_VIEW
                    repo.set_control(BENCHMARK_VIEW,{'enabled':False})
                if hasattr(market, 'restore_seen'):
                    market.restore_seen(engine.market.bars)
            if live:
                from .live.strategy_session import prepare_execution
                order_worker = await prepare_execution(engine, market.client, live_context)
                order_stop = asyncio.Event()
                order_task = asyncio.create_task(order_worker.run(order_stop))
            if not no_dashboard:
                app = Path(__file__).parent / "dashboard" / "session_app.py"
                dashboard = subprocess.Popen([sys.executable, "-m", "streamlit", "run", str(app),
                    "--server.address", "127.0.0.1", "--server.port", str(port), "--server.headless", "true",
                    "--", "--db", str(config.db_path)], env=dashboard_environment(database=True))
                print(f"SessionQuant {'실계좌' if live else '모의매매'} 대시보드: http://127.0.0.1:{port}", flush=True)
            if config.strategy_explanation.get('enabled'):
                from .strategy_explanation import StrategyExplainer
                if news is None:
                    from .macro.analysis import BudgetedAnalyzer
                    from .macro.models import LLMSettings
                    explanation_owner=BudgetedAnalyzer(repo,LLMSettings.from_dict(config.llm))
                    explanation_owner.regular_session_only = True
                explainer=StrategyExplainer(repo,news.analyzer if news else explanation_owner,
                    {**config.strategy_explanation, 'regular_session_only': True})
            print('LIVE_LOCAL 실계좌 실행 · 관리자 매매 시작 대기' if live else
                  'PAPER_LOCAL 실행 중입니다. 실제 주문은 비활성화되어 있습니다.', flush=True)
            next_account=0.
            cycles, next_market, next_news, next_tick, next_universe = 0, 0., 0., 0., time.monotonic() + 86400
            next_explanation=0.
            next_quotes=next_quote_status=0.
            next_benchmarks=0.
            while max_cycles is None or cycles < max_cycles:
                current, monotonic = datetime.now(timezone.utc), time.monotonic()
                if order_task and order_task.done():
                    order_task.result()
                    raise RuntimeError('실계좌 주문 확인 작업이 종료됐습니다. 실제 주문·잔고 확인이 필요합니다.')
                if quote_delivery and monotonic >= next_quotes:
                    if quote_task.done():
                        quote_task.result()
                        raise RuntimeError('웹소켓 수신 작업이 예기치 않게 종료됐습니다.')
                    selected=quote_delivery.synchronize(watchlist,engine.broker,current)
                    raw=quote_delivery.events(selected,current,known_quotes=engine.market.quotes)
                    if raw:
                        began=time.monotonic()
                        engine.apply_batch(raw,current)
                        quote_batch_seconds=round(time.monotonic()-began,4)
                    if monotonic >= next_quote_status:
                        from .market.live_quotes import VIEW
                        repo.set_control(VIEW,{**quote_feed.snapshot(),'delivery_batches':quote_delivery.batches,
                            'delivered_quotes':quote_delivery.quotes,'engine_batch_seconds':quote_batch_seconds,
                            'selected_symbols':selected,'selected_fresh_count':sum(quote_feed.latest(s) is not None for s in selected),
                            'transport':'websocket','rest_role':'bootstrap_and_risk_fallback'})
                        next_quote_status=time.monotonic()+10
                    next_quotes=time.monotonic()+2
                if benchmark_feed and monotonic >= next_benchmarks:
                    # 우선 매매 호가 뒤에 발행한다. 보관량을 제한한 표시용 캐시이며
                    # ETF 체결 데이터를 전략 엔진에 주입하지 않는다.
                    repo.set_control(BENCHMARK_VIEW,benchmark_feed.snapshot())
                    next_benchmarks=time.monotonic()+2
                if market and market_task is None and monotonic >= next_market:
                    priority = list(dict.fromkeys([*engine.broker.positions, *engine.broker.exit_intents,
                        *(o.intent.symbol for o in engine.broker.get_open_orders())]))
                    market_task = asyncio.create_task(market.poll(list(universe.members(current)), priority_symbols=priority))
                if config.actual_account_monitor_enabled and market and account_task is None and monotonic>=next_account:
                    from .account_monitor import fetch_account_snapshot
                    account_task=asyncio.create_task(fetch_account_snapshot(market.client))
                    next_account=monotonic+30
                if account_task and account_task.done():
                    try:
                        actual=account_task.result()
                        repo.set_control('actual_account_snapshot',actual)
                        repo.set_control('account_monitor_status',{'status':'ok','updated_at':actual['received_at']})
                    except Exception as exc:
                        repo.set_control('account_monitor_status',{'status':'error','message':'실계좌 갱신 실패: 이전 조회 기록입니다.','error_type':type(exc).__name__})
                    account_task=None
                if news and news_task is None and monotonic >= next_news:
                    priority = list(dict.fromkeys([*engine.broker.positions, *engine.broker.exit_intents,
                        *(o.intent.symbol for o in engine.broker.get_open_orders())]))
                    if watchlist:
                        contract = watchlist.news_targets(current, priority)
                        repo.set_control('watchlist_news_contract_v1', contract)
                        symbols = contract['analysis_symbols']
                    else:
                        symbols = list(dict.fromkeys([*priority, *engine.market.quotes]))
                    symbols = [s for s in symbols if s not in {"SPY", "QQQ"}][:20]
                    news_task = asyncio.create_task(news.refresh(symbols, held_symbols=tuple(engine.broker.positions),allowlist=contract['company_allowlist'] if watchlist else ()))
                    next_news = monotonic + min(config.company_news_refresh_seconds,config.macro_news_refresh_seconds,config.economic_calendar_refresh_seconds)
                if news_task and news_task.done():
                    try:
                        news_task.result()
                    except Exception as exc:
                        repo.log("WARNING", "뉴스 갱신에 실패했습니다. 시세·청산 관리는 계속합니다.", error_type=type(exc).__name__)
                    news_task = None
                if market_task and market_task.done():
                    batch = market_task.result()
                    observed_at = datetime.now(timezone.utc)
                    raw = batch_events(batch, delivered_at=observed_at, last_time=engine.last_time,
                        delayed_quotes=config.quote_transport=="websocket")
                    engine.apply_batch(raw, observed_at, controls={'sq_market_cycle_at':observed_at.isoformat()})
                    for error in batch.errors:
                        repo.log("WARNING", error["message"], source=error["source"], symbol=error["symbol"],
                                 error_type=error["error_type"])
                    market_task = None
                    cycles += 1
                    next_market = time.monotonic() + config.poll_seconds
                elif config.source == "file" and monotonic >= next_market:
                    input_path = config.input_path
                    if not input_path.exists():
                        raise ValueError("시장 입력 파일이 없습니다.")
                    with input_path.open("rb") as source:
                        consumed = source.read(engine.cursor)
                        expected = repo.get_control("sq_input_prefix")
                        if len(consumed) != engine.cursor or (expected and sha256(consumed).hexdigest() != expected):
                            raise ValueError("이미 처리한 입력 파일이 변경·축소되었습니다.")
                        raw = []
                        position = engine.cursor
                        for _ in range(2000):
                            line = source.readline()
                            if not line.endswith(b"\n"):
                                break
                            position += len(line)
                            consumed += line
                            if line.strip():
                                raw.append(json.loads(line))
                    engine.apply_batch(raw, current, cursor=position,
                                       controls={"sq_input_prefix": sha256(consumed).hexdigest()})
                    cycles += 1
                    next_market = monotonic + config.poll_seconds
                if watchlist and not market:
                    await watchlist.refresh(current)
                    watchlist.publish(current, priority_symbols=list(engine.broker.positions))
                if monotonic >= next_tick:
                    engine.tick(datetime.now(timezone.utc))
                    for alert in engine.broker.alerts:
                        notifier(alert)
                    next_tick = monotonic + 1
                if explanation_task and explanation_task.done():
                    try:explanation_task.result()
                    except Exception as exc:
                        repo.log('WARNING','AI 설명 실패: 규칙 기반 매매는 계속합니다.',error_type=type(exc).__name__)
                    explanation_task=None
                if explainer and explanation_task is None and monotonic>=next_explanation:
                    from .strategy_explanation import snapshot
                    # 수집·저장 뒤의 시각으로 입력을 묶어 방금 평가한 기록이 미래로 판정되지 않게 한다.
                    briefing_now=datetime.now(timezone.utc)
                    explanation_task=asyncio.create_task(explainer.refresh(snapshot(engine,news,briefing_now),briefing_now))
                    next_explanation=monotonic+10
                if config.universe_source == 'sp500' and monotonic >= next_universe:
                    # 갱신은 별도 작업으로 돌려 청산 시계를 막지 않는다.
                    async def refresh_universe():
                        try:
                            await universe.refresh_public()
                            for snapshot in universe.snapshots:
                                repo.record("universe_history", snapshot)
                        except Exception as exc:
                            repo.log("WARNING", "S&P 500 목록 갱신 실패. 만료된 목록으로 신규 진입하지 않습니다.", error_type=type(exc).__name__)
                    task = asyncio.create_task(refresh_universe())
                    stack.callback(task.cancel)
                    next_universe = monotonic + 86400
                await asyncio.sleep(.1)
        except asyncio.CancelledError:
            if not live:
                raise
            # 실계좌는 취소 신호 뒤에도 정리 결과를 반환한다. 일반 SIGTERM 래퍼가
            # 잔량이 있는 종료를 성공 코드 0으로 바꾸지 않도록 이 경로에서 마친다.
        finally:
            if live and engine and engine.control_state is not None:
                engine.control_state.update(running=False, armed=False)
                def stop_live_control(current):
                    if all(current.get(key) == engine.control_state.get(key)
                           for key in ('mode', 'account_seq', 'run_id')):
                        return {**current, 'running': False, 'armed': False}
                    return current
                try:
                    repo.update_control('trade_control_state', stop_live_control, {})
                except Exception:
                    live_residual = True
                    engine.failed = True
            if order_stop:
                order_stop.set()
            if order_task:
                # 중단 시 전송 결과를 성공으로 가정하지 않는다. 전송 중 취소는
                # 실주문 어댑터가 UNKNOWN으로 보존하여 다음 실행에서 확인한다.
                if not order_task.done():
                    order_task.cancel()
                await asyncio.gather(order_task, return_exceptions=True)
            if live and engine and engine.failed:
                live_residual = True
            if live and order_worker:
                if not await order_worker.shutdown_buys(timeout_seconds=10):
                    live_residual = True
            if benchmark_feed:
                benchmark_feed.stop()
            if quote_feed:
                quote_feed.stop()
            for task in (quote_task, benchmark_task, market_task, news_task, account_task, explanation_task):
                if task and not task.done():
                    task.cancel()
                if task:
                    await asyncio.gather(task, return_exceptions=True)
            if market:
                await market.aclose()
            if news:
                await news.aclose()
            if explanation_owner:
                await explanation_owner.aclose()
            if dashboard:
                dashboard.terminate()
                try:
                    dashboard.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    dashboard.kill()
                    dashboard.wait(timeout=5)
            if engine and not engine.failed:
                with repo.transaction():
                    if benchmark_feed:
                        repo.set_control(BENCHMARK_VIEW,benchmark_feed.snapshot())
                    if quote_feed:
                        from .market.live_quotes import VIEW
                        repo.set_control(VIEW,{**repo.get_control(VIEW,{}),**quote_feed.snapshot(),
                            'delivery_batches':quote_delivery.batches,'delivered_quotes':quote_delivery.quotes,
                            'engine_batch_seconds':quote_batch_seconds,'selected_fresh_count':0})
                    for order in engine.broker.get_open_orders():
                        if order.intent.side == "buy":
                            engine.broker.cancel_order(order.client_id)
                    engine.tick(datetime.now(timezone.utc))
                    repo.set_control("engine_status", ('실계좌 엔진 중지: 실제 미체결·잔고를 확인하세요. 자동 청산 완료를 뜻하지 않습니다.'
                        if live else '정지됨: 미청산 모의 포지션은 다음 실행에서 복구됩니다.'))
                    if live and (engine.broker.positions or engine.broker.get_open_orders()):
                        live_residual = True
                        repo.record('alerts', {'id':'live-strategy-stopped-residual',
                            'timestamp':datetime.now(timezone.utc), 'severity':'critical',
                            'code':'live_residual_requires_review',
                            'message':'실계좌 주문 또는 잔량이 남은 상태에서 엔진이 중지됐습니다. 토스 앱에서 확인하세요.'})
                    if live and order_worker and (not order_worker.broker.reconciled
                            or order_worker.broker.state.get('halt_reasons')):
                        live_residual = True
    return 2 if live_residual else 0
