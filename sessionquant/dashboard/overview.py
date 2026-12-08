"""08A의 간결한 메인과 읽기 전용 상세 화면. 브로커를 호출하지 않는다."""
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

PAGES=('대시보드','시장·종목','전략·백테스트','매매 내역','뉴스·LLM','시스템·설정')


def style():
    import streamlit as st
    st.markdown('''<style>
    :root {--sq-card-bg:#111e30;--sq-card-border:#26354a;--sq-text:#edf4fc;
      --sq-muted:#9baec4;--sq-accent:#55dec5;
      --sq-content-top:calc(4.5rem + env(safe-area-inset-top, 0px))}
    .stApp {background:#091321;color:var(--sq-text)}
    /* 모든 페이지의 첫 레이블 위에 Streamlit 고정 도구 모음 공간을 확보한다. */
    .stMainBlockContainer {max-width:1440px;padding-top:var(--sq-content-top);padding-bottom:3rem}
    [data-testid="stSidebar"] {background:#0d1a2b;border-right:1px solid #223148}
    [data-testid="stSidebar"] h1 {font-size:1.45rem;letter-spacing:-.04em}
    [data-testid="stMetricValue"] {color:var(--sq-text);font-size:1.8rem;letter-spacing:-.04em}
    [data-testid="stMetricLabel"] {color:var(--sq-muted)}
    [data-testid="stVerticalBlockBorderWrapper"] {border-radius:18px}
    .stButton button, [data-testid="stPopover"] button {border-radius:12px;min-height:44px}
    .sq-hero {display:flex;justify-content:space-between;gap:20px;align-items:center;
      padding:8px 0 20px;border-bottom:1px solid #243449;margin-bottom:12px}
    .sq-eyebrow {font-size:.73rem;letter-spacing:.16em;color:var(--sq-accent);font-weight:650}
    .sq-hero h1 {font-size:clamp(1.65rem,3vw,2.35rem);letter-spacing:-.055em;margin:8px 0;color:var(--sq-text);padding:0}
    .sq-hero p {color:var(--sq-muted);font-size:.9rem;margin:0}
    .sq-session-hours {border:1px solid var(--sq-card-border);border-radius:16px;
      background:var(--sq-card-bg);padding:16px 20px;margin:0 0 16px}
    .sq-session-heading {display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
    .sq-session-heading span {font-size:.85rem;color:var(--sq-accent)}
    .sq-session-hours p {font-size:.8rem;color:var(--sq-muted);margin:6px 0 0;overflow-wrap:anywhere}
    .sq-session-times {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:12px 0}
    .sq-session-times span {display:block;font-size:.8rem;color:var(--sq-muted)}
    .sq-session-times strong {display:block;font-size:1.05rem;color:var(--sq-text)}
    .sq-session-hours .sq-session-warning {color:#f3cb78}
    .sq-pill {display:inline-block;padding:7px 12px;border-radius:100px;background:#183d39;
      border:1px solid #285a50;color:#8eead8;font-size:.8rem;white-space:nowrap}
    .sq-section {display:flex;justify-content:space-between;gap:12px;align-items:baseline;margin:22px 0 10px}
    .sq-section h2 {font-size:1.25rem;letter-spacing:-.035em;margin:0;padding:0}
    .sq-section p {font-size:.8rem;color:var(--sq-muted);margin:0}
    .sq-empty {padding:24px;border:1px dashed #334259;border-radius:16px;color:var(--sq-muted);font-size:.9rem}
    .sq-ai {border:1px solid #365046;background:linear-gradient(115deg,#122c2a,#112132);
      border-radius:18px;padding:22px 24px;margin:8px 0 12px}
    .sq-ai h3 {margin:0 0 8px;font-size:1rem;padding:0;color:#b1f1df}
    .sq-ai p {color:#dde8f1;line-height:1.8;font-size:.92rem;white-space:pre-wrap;overflow-wrap:anywhere}
    .sq-ai-section {padding:16px 0;border-top:1px solid #365046;margin-top:16px;min-width:0}
    .sq-ai-section h4 {color:#b1f1df;font-size:.9rem;padding:0;margin:0 0 12px;font-weight:650}
    .sq-ai-items {padding-left:1.15rem!important;margin:0!important;list-style:disc}
    .sq-ai-items li {color:#dde8f1;font-size:.92rem;line-height:1.75;padding-left:4px;
      margin:0 0 12px;white-space:pre-wrap;overflow-wrap:anywhere;word-break:normal}
    .sq-ai-items li:last-child {margin-bottom:0}
    .sq-ai-items li::marker {color:#6acbb7}
    .sq-ai small {color:var(--sq-muted)}
    .sq-holdings {display:grid;gap:8px}
    .sq-holding {display:flex;gap:16px;justify-content:space-between;padding:14px 18px;
      border:1px solid var(--sq-card-border);border-radius:12px;background:var(--sq-card-bg)}
    .sq-holding span {font-size:.85rem;color:var(--sq-muted)}
    .st-key-home_metrics {padding:18px 20px;border:1px solid var(--sq-card-border);
      border-radius:18px;background:var(--sq-card-bg);margin:8px 0}
    @media(max-width:900px){[data-testid="stHorizontalBlock"]{flex-wrap:wrap}
    [data-testid="stColumn"]{min-width:45%!important}}
    @media(max-width:540px){[data-testid="stColumn"]{min-width:100%!important}
    .stMainBlockContainer{padding:var(--sq-content-top) 1rem 3rem}.sq-hero{align-items:flex-start}
    .sq-hero p{max-width:240px}.sq-section{align-items:flex-start;flex-direction:column;gap:3px}
    .sq-ai{padding:18px}.sq-holding{flex-wrap:wrap}}
    @media(max-width:540px){.st-key-home_metrics [data-testid="stColumn"]{min-width:44%!important;flex:1 1 44%!important}
    .st-key-home_metrics [data-testid="stMetricValue"]{font-size:1.45rem}
    .st-key-home_metrics{padding:14px}.st-key-home_metrics [data-testid="stCaptionContainer"]{font-size:.75rem}
    .st-key-home_controls [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{min-width:44%!important;flex:1 1 44%!important}
    .st-key-home_controls [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:first-child{min-width:100%!important;flex-basis:100%!important}}
    </style>''',unsafe_allow_html=True)


def go(page, panel=None):
    import streamlit as st
    # 전체 재실행에서는 사이드바를 구성하기 전에 위젯 상태를 적용한다.
    st.session_state['_dashboard_navigation'] = {'page':page, 'panel':panel}


def link(label,page,panel=None):
    import streamlit as st
    if st.button(label,on_click=go,args=(page,panel),key='go-'+label):
        # 조각만 갱신하면 캡처한 페이지가 그대로 유지된다. 페이지 이동에는
        # 앱 재실행이 필요하며, 재실행이 동작하지 않는 콜백 밖에서 수행한다.
        st.rerun(scope='app')


def live_strategy_view(data):
    """표시 구분일 뿐 주문 권한을 부여하지 않는다. 권한은 명령 처리 시 다시 검사한다."""
    return (data.context.get('environment') == 'LIVE_LOCAL'
        and data.context.get('execution_mode') == 'live'
        and data.context.get('strategy') == 'pullback_simple')


def main_news(data,view,now):
    from .news_panel import current_company_news
    # 활성 장부만 보유 내역을 제공한다. 실제 포지션과 모의 포지션은 합치지 않는다.
    actual=view['environment']=='LIVE_LOCAL' and not live_strategy_view(data)
    scoped=SimpleNamespace(actual_account=data.actual_account if actual else None,watchlist_state=data.watchlist_state)
    scoped_view={**view,'positions':[] if actual else view['positions']}
    originals={r.get('id'):r for r in data.tables['news_events'] if r.get('id')}
    rows=[]
    for row in data.tables['news_analysis']:
        event=row.get('event') or originals.get(row.get('article_id') or row.get('event_id'))
        if event:rows.append({**row,'event':event})
    if not rows:rows=list(originals.values())
    selected=current_company_news(rows,scoped,scoped_view,now)
    seen=set();result=[]
    held={r['종목'] for r in scoped_view['positions']}
    if actual:
        from .session_app import decimal_value
        held={r['symbol'] for r in (data.actual_account or {}).get('items',[]) if decimal_value(r.get('quantity'),Decimal(0))>0}
    for row in selected:
        event=row.get('event',row);key=event.get('id')
        if key in seen:continue
        seen.add(key)
        tickers=set(event.get('symbols',[]))
        from .watchlist_panel import current_status, focus_is_monitored
        status,active=current_status(data.watchlist_state,now)
        from ..models import utc
        focus=set()
        if active and status=='VALID':
            for item in data.watchlist_state.get('items',[]):
                try:
                    if focus_is_monitored(item,now):focus.add(item['ticker'])
                except (KeyError,TypeError,ValueError,AttributeError):pass
        labels=[('보유 ' if t in held else '집중 ')+t for t in sorted(tickers & (held|focus))]
        result.append({**row,'labels':', '.join(labels)})
    return result[:5]


def recent_trades(rows,now):
    from .session_app import timestamp,usd
    from ..models import utc
    result=[]
    for row in rows:
        try:
            if utc(row['timestamp'])>now:continue
        except (KeyError,ValueError,TypeError):continue
        result.append(row)
    result.sort(key=lambda r:utc(r['timestamp']),reverse=True)
    return [{'시각':timestamp(r['timestamp']),'종목':r.get('symbol'),'매수/매도':'매수' if str(r.get('side')).lower()=='buy' else '매도',
        '수수료':usd(r.get('fee')),'매도 순실현손익':usd(r.get('realized_pnl')) if str(r.get('side')).lower()=='sell' else '—'} for r in result[:5]]


def render_overview(data,view,path,usage_path=None,usage_environment=None):
    import streamlit as st
    from .storage_health import render_storage_health
    render_storage_health(st)
    if view['environment']=='PAPER_LOCAL' or live_strategy_view(data):
        from .operations_overview import render_operations
        return render_operations(data,view,path)
    return render_account_overview(data,view,path,usage_path,usage_environment)


def render_account_overview(data,view,path,usage_path=None,usage_environment=None):
    import streamlit as st
    from .session_app import usd,timestamp,_table,age_seconds
    from ..database.repository import Repository
    from ..trading_controls import render_controls
    now=datetime.now(timezone.utc)
    strategy_live = live_strategy_view(data)
    if strategy_live:
        st.markdown('**SESSIONQUANT · 실계좌 전략 매매**')
        st.caption('주문 접수와 체결을 구분합니다. 보유 수량과 매매 기록은 증권사 확인 결과로 반영합니다.')
    repo=None
    if data.connected:
        try:
            repo=Repository(path, initialize=False)
            broker=data.state.get('broker',{})
            positions=[{'symbol':symbol,**r} for symbol,r in broker.get('positions',{}).items()] if isinstance(broker.get('positions'),dict) else []
            render_controls(repo,positions=positions,environment=view['environment'],readonly=data.context.get('mode')=='account_readonly',compact=True,ledger_state=data.state)
        except Exception:st.warning('거래 제어 연결 미확인 · 시스템·설정에서 확인하세요.')
        finally:
            if repo:repo.close()
    if not data.connected:
        st.button('매매 시작',disabled=True,key='offline-start')
        st.button('일괄 매매 종료·청산',disabled=True,key='offline-stop')
    from .labels import market_hours_label
    st.caption(market_hours_label(now))
    warmup=data.warmup
    if warmup:
        if warmup.get('status') in {'READY','PARTIAL'}:
            st.caption(f"자료 검사 완료 · 과거 분봉 준비 {warmup.get('history_ready_count',0)}종목 · 제외 {warmup.get('history_excluded_count',0)}종목"+
                       (' · 일부 누락은 상세 확인' if warmup.get('status')=='PARTIAL' else ''))
        else:
            stage='당일 분봉' if warmup.get('phase')=='CURRENT_SESSION' else '과거 분봉'
            st.info(f"자료 준비 중 · {stage} 확인 · {warmup.get('completed_tasks',0)}/{warmup.get('required_tasks',0)}개 구간 확인 · 신규 매수 대기")
        if warmup.get('reused_history_tasks'):
            st.caption(f"완료된 과거 검사 재사용 {warmup['reused_history_tasks']}개 구간")
        if warmup.get('deferred_history_tasks'):
            st.caption(f"최근 조회한 누락 구간 {warmup['deferred_history_tasks']}개 재조회 생략 · 해당 종목은 계속 제외 · 마지막 검사 후 6시간 대기")
        with st.expander('자료 준비 자세히'):
            st.caption(warmup.get('message','')+' · 마지막 확인 '+timestamp(warmup.get('updated_at')))
            st.caption('검사 기준 '+timestamp(warmup.get('cutoff_at'))+' · '+str(warmup.get('current_symbol',''))+' '+str(warmup.get('current_session','')))
            _table(warmup.get('issues',[]),'보충 후에도 남은 누락 기록이 없습니다.')
    if view['lag'] is None or view['lag']>60:st.caption('최신 시세 대기 중 · 마지막 저장값을 표시합니다.')
    cols=st.columns(4)
    actual=view['environment']=='LIVE_LOCAL'
    snapshot=data.actual_account or {}
    account=view['account']
    if strategy_live:
        from .session_app import decimal_value
        cash=decimal_value(account.get('cash'));reserved=decimal_value(account.get('reserved_cash'))
        cols[0].metric('전략 운용 총자산 · 실계좌',usd(account.get('equity')))
        cols[1].metric('전략 매수 가능 금액',usd(cash-reserved) if cash is not None and reserved is not None else '—')
        cols[2].metric('전략 누적 실현손익',usd(account.get('realized_pnl')))
        st.caption('이 전략의 배정 자금과 확인된 체결 기준입니다. 계좌 전체 자산과 구분하며, 미체결 매수 예약금은 사용 가능 금액에서 제외합니다.')
        from .capital_display import render_capital_summary
        render_capital_summary(data.state, account)
    elif actual:
        market=((snapshot.get('summary') or {}).get('marketValue') or {}).get('amount') or {}
        cols[0].metric('미국 주식 평가금액 · 실제 계좌',usd(market.get('usd')))
        cols[1].metric('USD 매수 가능 금액 · 실제 계좌',usd((snapshot.get('buying_power') or {}).get('USD')))
        cols[2].metric('오늘 순실현손익 · 실제 계좌','—')
        if age_seconds(snapshot.get('received_at'),now) is None or age_seconds(snapshot.get('received_at'),now)>60 or data.account_status.get('status')=='error':st.caption('⚠ 실제 계좌 조회 미확인/과거 값 · '+timestamp(snapshot.get('received_at')))
    else:
        cols[0].metric('모의 총자산',usd(account.get('equity')))
        from .session_app import decimal_value
        cash=decimal_value(account.get('cash'));reserved=decimal_value(account.get('reserved_cash'))
        cols[1].metric('모의 주문 가능 금액',usd(cash-reserved) if cash is not None and reserved is not None else '—')
        # 범위가 제한된 최근 체결 조회만으로 하루 전체 손익을 확정할 수 없다.
        cols[2].metric('오늘 매매 손익','—',help='하루 전체 체결을 확인할 수 없어 비워 둡니다. 누적 손익은 매매 내역에서 확인하세요.')
    from .summary_panels import open_cost_repository
    cost_repo=None
    try:
        cost_repo=open_cost_repository(usage_path or path,environment=usage_environment)
        summary=compact_cost(cost_repo,now) if cost_repo else {}
    except Exception:summary={}
    finally:
        if cost_repo:cost_repo.close()
    cols[3].metric('이번 달 AI 비용 / 월 한도액',usd(summary.get('month'))+' / '+usd(summary.get('monthly_hard_budget_usd')),
        help='이번 달 추정 사용액과 프로그램의 월 사용 한도입니다. OpenAI 실제 잔액이 아닙니다.')
    cols[3].caption('총 충전액(수동 입력): '+usd(summary.get('deposited')))
    if strategy_live:
        st.subheader('집중 종목 · 실계좌 전략 진행')
        if 'watchlist_state' in data.unavailable:
            st.info('집중 종목 목록 조회 미완료 · 다음 갱신을 기다립니다.')
        else:
            from .home_cards import render_focus_cards
            render_focus_cards(data.watchlist_state, data.context.get('strategy_lab'),
                quotes=view['quotes'], now=now, execution_mode='live')
    st.subheader('보유 종목')
    if actual and not strategy_live:st.info('실계좌 관리 포지션 연결은 미확인입니다. 전체 계좌 보유와 자동 합산하지 않습니다.')
    else:_table([{k:r[k] for k in ('종목','보유 수량','평균 매수가','평가액','평가 손익','평가 수익률')} for r in view['positions'][:5]],'보유 종목이 없습니다.')
    link('보유 전체 보기','매매 내역')
    st.subheader('최근 거래')
    _table(recent_trades(data.tables['executions'],now))
    link('매매 전체 보기','매매 내역')
    st.subheader('뉴스와 AI 분석')
    flow=data.news_flow
    if flow:
        counts=flow['counts']
        st.write(f"기사 수신 **{counts['news_receipts']}건** · AI 요청 **{counts['llm_request_attempts']}건** · 분석 완료 **{counts['validated_responses']}건**")
        st.caption('최근 24시간 기록 중 최대 300건 기준 · 마지막 수신 '+timestamp(flow['last_news_received_at']))
        if counts['failed_or_rejected']:st.caption(f"AI 요청·검증 실패 {counts['failed_or_rejected']}건 · 뉴스 전체 보기에서 확인하세요.")
        if flow['llm_health'].get('code') in {'NO_KEY','NO_CREDIT','AUTH_ERROR'}:
            from .labels import label
            st.caption('AI 상태: '+label(flow['llm_health']['code']))
    news=main_news(data,view,now)
    for row in news:
        event=row.get('event',row)
        from .labels import label
        st.write(f"[{row['labels']}] [{label(row.get('sentiment','UNKNOWN'))}] {event.get('title','')}")
        st.caption(f"{event.get('source','미확인')} · {timestamp(event.get('published_at'))}")
    if not news:st.info('보유·집중 종목의 최근 뉴스가 없습니다.')
    link('뉴스 전체 보기','뉴스·LLM')


def render_strategies(data,view):
    import streamlit as st
    st.subheader('전략·백테스트 · 저장된 결과만 표시')
    render_research_report()
    st.caption('Momentum / Pullback / Gap Breakout / VWAP · 합성 데모와 실제 외표본 검증을 구분합니다.')
    render_daily_performance(data)
    risk=data.context.get('macro_reference_risk') or {}
    st.write('시장 참고 위험 필터: '+str(risk.get('mode','미확인')))
    st.caption('필터 ON/OFF 성과 비교·표본 수·외표본 기간은 연구 보고서가 없으면 N/A입니다.')


def render_system(data,view,path=None):
    import streamlit as st
    from .session_app import _table,timestamp
    st.subheader('시스템·설정')
    if path is not None:
        from .capital_panel import render_capital_panel
        render_capital_panel(data, view, path)
    from .storage_health import render_storage_health
    render_storage_health(st, detailed=True)
    from .retention_panel import render_retention, render_auxiliary_storage
    render_retention(st, data.retention)
    render_auxiliary_storage(st, data.auxiliary_storage)
    from .operations_overview import render_warmup_details
    render_warmup_details(data.warmup)
    st.caption('엔진 마지막 수신: '+view['last_event']+' · API 연결 정상 여부는 저장 기록만으로 확정하지 않습니다.')
    st.subheader('알림')
    _table(data.tables['alerts'])
    from .system_panel import pipeline_rows
    st.subheader('처리 기록')
    st.caption('종목 선정과 매수 검사 당시의 기록입니다. 시각은 한국시간이며 현재 연결 상태를 뜻하지 않습니다.')
    _table(pipeline_rows(data.tables['pipeline_status']))
    st.caption('최근 최대 100건의 처리 요약입니다. 큰 원본 진단 자료는 화면으로 전송하지 않습니다.')
    from .reference_panel import reference_rows, reference_benchmarks_visible
    st.subheader('시장 참고 지표')
    _table(reference_rows(data.market_reference,
                          show_benchmarks=reference_benchmarks_visible(data.context),stream=data.benchmark_stream))
    from .news_panel import provider_rows
    st.subheader('뉴스 수집 상태')
    _table(provider_rows(data.news_status))
    st.caption('reference/event-LLM 설정은 실행 설정에서 확인합니다. 이 화면에서 위험 한도나 실주문 권한을 변경하지 않습니다.')
    st.caption('뉴스 마지막 작업: '+timestamp(data.news_status.get('updated_at')))


def compact_cost(repo,now):
    """5초 메인 갱신은 전체 호출 원장을 훑지 않고 월별 제어 집계만 읽는다."""
    from ..database.dashboard_read import read_budget
    with read_budget(repo, seconds=3):
        return _compact_cost(repo,now)


def _compact_cost(repo,now):
    from ..portfolio.models import decimal
    month=(repo.get_control('session_llm_budget_v1',{}) or {}).get(now.strftime('%Y-%m'))
    limits=repo.get_control('session_llm_limits_v1',{}) or {}
    spent=decimal(month['spent']) if month and month.get('spent') is not None else None
    hard=decimal(limits['monthly_hard_budget_usd']) if limits.get('monthly_hard_budget_usd') is not None else None
    funding=repo.get_control('openai_funding_note',{}) or {}
    deposited=decimal(funding['total_usd'],nonnegative=True) if funding.get('total_usd') is not None else None
    return {'month':spent,'monthly_hard_budget_usd':hard,'deposited':deposited}


def filter_trades(data):
    import streamlit as st
    import pandas as pd
    from ..models import utc
    from .trade_reasons import execution_reasons
    # 나중에 발생한 체결에 날짜 필터를 적용하기 전에 이전 주문을 확인한다.
    data.tables['executions'] = execution_reasons(data.tables['executions'],
        orders=data.tables['orders'], state=data.state)
    symbol=st.text_input('종목 필터',key='trade_symbol').strip().upper()
    strategy=st.text_input('전략 필터',key='trade_strategy').strip()
    days=st.selectbox('기간',[0,1,7,30,365],format_func=lambda d:f'최근 {d}일' if d else '전체 기간',key='trade_period_v2')
    source_counts = {kind: len(data.tables[kind]) for kind in ('orders', 'executions')}
    now=datetime.now(timezone.utc)
    def matches(r):
        if symbol and r.get('symbol')!=symbol:return False
        if strategy and strategy!=r.get('strategy'):return False
        if days:
            try:
                if not 0<=(now-utc(r.get('timestamp') or r.get('created_at'))).total_seconds()<=days*86400:return False
            except (ValueError,TypeError,AttributeError):return False
        return True
    for kind in ('orders','executions'):
        data.tables[kind]=[r for r in data.tables[kind] if matches(r)]
    st.download_button('체결 CSV 내보내기',pd.DataFrame(data.tables['executions']).to_csv(index=False).encode('utf-8-sig'),file_name='sessionquant-executions.csv',mime='text/csv')
    st.caption('현재 장부의 최근 최대 2,000건에서 조회합니다. 화면은 필터에 맞는 최신 75건을 15건씩 최대 5페이지로 표시하며, 체결 CSV는 페이지 제한 없이 내보냅니다.')
    return source_counts


def render_research_report(*, widget_prefix=''):
    import streamlit as st
    import json
    st.caption('업로드한 05 평가 보고서를 읽기만 합니다. 계산·설정 변경·LLM 호출은 발생하지 않습니다.')
    uploaded=st.file_uploader('evaluate-recording 보고서 JSON',type=['json'],key=widget_prefix+'research_report')
    if uploaded is None:return
    try:
        if uploaded.size>5_000_000:raise ValueError()
        report=json.loads(uploaded.getvalue())
        if report.get('report_version')!=1 or not isinstance(report.get('results'),dict):raise ValueError()
        period=st.selectbox('평가 구간',list(report['results']),key=widget_prefix+'strategy_period')
        rows=report['results'][period]
        if not isinstance(rows,dict):raise ValueError()
        from .session_app import _table
        from .performance_display import performance_rows
        _table(performance_rows([{'전략/정책':name,'검증':r.get('evaluation_status','UNKNOWN'),**(r.get('diagnostic_simulation') or {}),
            '최초 매수 보류 비교':r.get('entry_block_comparison'),'차단/미검증 사유':r.get('blocking_reasons')} for name,r in rows.items()]))
        st.caption('진단 시뮬레이션입니다. 실제 운영 성과로 확정하지 않습니다. 구간: '+period)
        st.caption('실제 외표본 검증: '+str(report.get('actual_out_of_sample_validated',False)))
        with st.expander('표본·자료 품질·분할 계획'):
            st.json({'quality':report.get('quality'),'split_plan':report.get('split_plan')})
    except (ValueError,TypeError,KeyError,AttributeError):st.warning('지원하는 평가 보고서가 아닙니다. 값을 생성하지 않습니다.')


def render_daily_performance(data):
    import streamlit as st
    from .session_app import _table
    from .performance_display import daily_performance_points, daily_performance_rows, daily_chart_spec
    points = daily_performance_points(data.tables['daily_performance'], datetime.now(timezone.utc))
    st.subheader('일별 실계좌 전략 성과' if live_strategy_view(data) else '일별 모의매매 성과')
    st.caption('미국 날짜 기준 하루의 마지막 저장값입니다. 오늘 값은 새 기록을 조회할 때 같은 날짜에서 갱신됩니다. 마지막 기록 시각은 한국시간입니다.')
    if points:
        import pandas as pd
        frame = pd.DataFrame(points)
        for field in ('총자산', '일간 수익률'):
            if any(p[field] is not None for p in points):
                st.markdown('**'+('일별 총자산 ($)' if field=='총자산' else '일간 수익률 (%)')+'**')
                st.vega_lite_chart(frame, daily_chart_spec(field), width='stretch')
            else:
                st.caption(field+'을 계산할 기준 자료가 없습니다.')
        if any(p['누적 수익률'] is not None for p in points):
            st.markdown('**입출금 제외 누적 수익률 (%)**')
            st.vega_lite_chart(frame, daily_chart_spec('누적 수익률'), width='stretch')
        _table(daily_performance_rows(points))
        st.caption('총자산 곡선에는 추가 배정과 회수가 반영됩니다. 자금 이동을 투자 수익이나 손실로 해석하지 마세요.')
        st.caption('일간 수익률은 입출금 전후의 성과를 이어 계산합니다. 입출금 없는 기존 기록은 (총자산 ÷ 하루 시작 자산 − 1) × 100입니다. 보유 평가손익과 이미 낸 수수료를 포함하며, 기준이 없으면 —로 표시합니다.')
        st.caption(('누적 실현손익($)은 이 실계좌 전략 장부에서 확인한 매도 손익의 합계입니다. 수수료 미확정분은 이후 정정될 수 있습니다.'
            if live_strategy_view(data) else '누적 실현손익($)은 이 모의 장부에서 매도로 확정된 손익의 합계이며, 하루 손익이나 수익률이 아닙니다.')+
            ' 신규 매수 중지는 손실 한도에 따른 중지 여부입니다.')
        st.caption('표·축·도움말은 소수점 둘째 자리까지 버림 표시합니다. 차트 좌표와 원본 장부는 정밀도를 유지합니다. 최근 최대 2,000일 기록을 표시합니다.')
    else:
        st.info('아직 날짜와 시각이 확인된 일별 성과 기록이 없습니다.')
