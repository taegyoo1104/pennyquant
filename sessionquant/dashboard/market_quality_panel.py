"""현재 확보율과 부족 입력을 보여 주며 과거 조회 성공을 실시간으로 표시하지 않는다."""
from ..market.reporting import current_report


def quality_observation_fields(item, now):
    """과거 진단 전용이다. 보관된 값은 매매 입력으로 사용하지 않는다."""
    from ..models import utc
    from .session_app import timestamp
    received, quote, lag, age = None, None, None, None
    try:
        quote, received = utc(item.get('quote_at')), utc(item.get('quote_received_at'))
        if not quote <= received <= now:
            raise ValueError('quote time order')
        lag, age = round((received-quote).total_seconds(),1), round((now-received).total_seconds(),1)
    except (TypeError, ValueError, AttributeError):
        lag, age = None, None
    status = ('시각 미확인' if lag is None else '수신 당시 호가 시각 오래됨' if lag > 30
              else '새 호가 수신 대기' if age > 30 else '호가 시각 갱신 대기' if lag+age > 30 else '최신')
    saved = item.get('last_evaluation') or {}
    try:
        if saved.get('observed_at') != item.get('observed_at') or utc(saved['observed_at']) > now:
            saved = {}
    except (TypeError,ValueError,KeyError):
        saved = {}
    def coverage(key):
        value = saved.get(key)
        return '미확인' if value is None else '확보' if value == 1 else '부족'
    return {'평가 후 경과(초)':item.get('evaluation_age_seconds'),
        '호가 수신 시각':timestamp(item.get('quote_received_at')), '호가 갱신 상태':status,
        '수신 당시 호가 경과(초)':lag, '호가 수신 후 경과(초)':age,
        '평가 당시 5분봉':coverage('five_coverage'), '평가 당시 15분봉':coverage('fifteen_coverage'),
        '평가 당시 RVOL·참고':saved.get('rvol_calculated_value'),
        '참고 RVOL 기준 시각':timestamp(saved.get('rvol_cutoff_at'))}


def coverage_display(report, key):
    """미평가/만료를 확보 실패 0으로 표시하지 않는다. 매매 판정은 바꾸지 않는다."""
    if key == 'strategy_rvol' and report['items'] and all(row.get('rvol_required') is False for row in report['items']):
        return '참고 · 진입 필수 아님'
    if key == 'strategy_rvol':
        from .session_app import decimal_value
        values = [decimal_value(row.get('strategy_rvol')) for row in report['items']]
        metric = {'required': len(values), 'verified': sum(value is not None and value >= 0 for value in values)}
    else:
        metric = report['required_data_coverage'][key]
    required = metric['required']
    if not required:
        return '미평가'
    waiting = sum(any(reason in row.get('blockers', []) for reason in
                      ('quality_observation_stale', 'symbol_not_yet_evaluated'))
                  for row in report['items'])
    if waiting == required:
        return f'— / {required}'
    return f"{metric['verified']} / {required}"


def render_quality(state, *, performance=None, details=True, show_benchmarks=True, execution_mode='paper'):
    import streamlit as st
    from datetime import datetime, timezone
    from ..models import utc
    from .session_app import _table, timestamp
    now = datetime.now(timezone.utc)
    report = current_report(state, now)
    from ..market.bars import session_bounds
    bounds = session_bounds(now)
    preopen = bool(bounds and now < bounds[0] and not report['synthetic'])
    st.subheader('시세·거래 적격성·RVOL 데이터 품질')
    if preopen:
        st.info('개장 대기 · '+timestamp(bounds[0])+'부터 당일 정규장 분봉을 모읍니다. 장전 호가 수신과 연결 상태는 아래에서 별도로 확인합니다.')
    times = sorted({utc(row['observed_at']) for row in report['items'] if row.get('evaluation_age_seconds') is not None})
    evaluated = timestamp(times[0]) if times else '—'
    if len(times)>1:evaluated += ' ~ '+timestamp(times[-1])
    st.caption('종목 평가 시각: '+evaluated+' · 대상: 집중·보유·미체결 종목.'+
               (' SPY·QQQ는 별도 참조입니다.' if show_benchmarks else ''))
    st.caption('현재 확인 수입니다. 마지막 평가와 실제 매수 판단은 각각 상세 표와 ‘매수 판단’에서 확인하세요.')
    stale_count = sum(any(reason in row.get('blockers',[]) for reason in
                          ('quality_observation_stale', 'symbol_not_yet_evaluated')) for row in report['items'])
    if stale_count:
        st.info(f'{stale_count}종목은 평가 갱신 대기입니다. 전부 대기 중이면 —로 표시합니다. ‘평가 당시’ 값은 참고 기록입니다.')
    if report['synthetic']:
        st.warning('합성 입력의 데이터 품질 검사입니다. 실제 계좌 자격·시장 확보율이 아닙니다.')
    columns = st.columns(6)
    labels = {'eligibility':'실계좌 확인','quote':'최신 호가','minute_history':'1분봉 연속성',
              'five_bars':'5분봉 확보','fifteen_bars':'15분봉 확보','strategy_rvol':'전략 RVOL'}
    for column,(key,label) in zip(columns,labels.items()):
        help_text = ('현재 전략에 전달할 수 있는 RVOL이 있는 종목 수입니다. 매수 승인 수나 RVOL 배수가 아닙니다.'
                     if key == 'strategy_rvol' else ('이 시세 기록에 포함된 계좌 자격 확인 수입니다. 실제 주문 직전 계좌·허용 종목·수수료를 다시 검사합니다.'
                         if execution_mode == 'live' else '실제 계좌 권한 확인 수입니다. 모의매매 허용 여부와 다릅니다.')
                     if key == 'eligibility' else None)
        pending = preopen and key in {'minute_history', 'five_bars', 'fifteen_bars'}
        column.metric(label, '개장 대기' if pending else coverage_display(report, key), help=help_text)
    st.caption('전략 RVOL은 계산값·시세·확정봉 조건을 확인한 수입니다. 분할 비교 근거 검증은 아래 표에서 별도로 표시합니다.')
    _table([{'차단 사유':code,'종목 수':count} for code,count in report['blocker_counts'].items()],
           '기록된 입력 차단 사유가 없습니다. 매수 승인은 별도입니다.' if report['items'] else
           '아직 평가한 종목이 없습니다. 입력 미확인은 매수 허가가 아닙니다.')
    rows = []
    for item in report['items']:
        bars, volume = item['bars'], item['rvol']
        strategy_bars=item.get('strategy_bars',{})
        rows.append({'종목':item['symbol'],'당일 분봉 수집':bars['status'],
            '전략 확정봉 상태':strategy_bars.get('status','UNKNOWN'),
            '전략 기준 시각':timestamp(strategy_bars.get('cutoff_at')),'제공처':', '.join(bars.get('source',[])),
            '평가 시각':timestamp(item.get('observed_at')),'호가 시각':timestamp(item.get('quote_at')),
            **quality_observation_fields(item, now),
            '누락 분':bars.get('missing_minutes'),'누락률':bars.get('missing_rate'),
            '정정 충돌 분':bars.get('conflicting_minutes'),
            '전략 입력 충돌 분':bars.get('strategy_conflicting_minutes'),
            '명시적 거래량 0분':bars.get('explicit_zero_volume_minutes'),
            '값 충돌 분봉 시각':', '.join(timestamp(t) for t in bars.get('conflicting_examples',[])),
            '평가 당시 분봉 지연(초)':bars.get('age_seconds'),'분봉 수신 지연(초)':bars.get('latest_receipt_lag_seconds'),
            'RVOL(비교 근거 검증값)':volume.get('value'),'RVOL(계산값·비교 근거 미확인 가능)':volume.get('calculated_value'),
            ('시세 입력 조건' if execution_mode == 'live' else 'Paper 거래 조건'):(item.get('paper_eligibility') or {}).get('status','strict'),
            ('시세 입력 가정 · 주문 자격과 별개' if execution_mode == 'live' else 'Paper 가정'):', '.join((item.get('paper_eligibility') or {}).get('assumptions',[])),
            '전략에 전달한 RVOL':item.get('strategy_rvol'),'전략 RVOL 근거 상태':item.get('strategy_rvol_status'),
            '완전한 과거 거래일':volume.get('complete_sessions'),
            '필요 거래일':volume.get('required_sessions',20),'RVOL 부족 입력':', '.join(volume.get('reasons',[])),
            '계좌 검증 범위':(item.get('eligibility') or {}).get('account_scope','UNKNOWN'),
            '제한 사유':', '.join(item.get('blockers',[]))})
    _table(rows)
    if details:
        render_quality_details(report, performance, show_benchmarks=show_benchmarks)
    st.caption('시세 입력 조건만으로 실주문을 허용하지 않습니다. 실제 주문 직전에 허용 종목·계좌 자격·수수료·호가를 별도로 검사합니다. 누락·충돌 봉은 보간하지 않습니다.'
        if execution_mode == 'live' else '실제 계좌 자격과 거래량 비교 근거는 별도로 표시합니다. 관측 시세 기반 모의거래 정책에서는 상장 상태와 시세 품질을 확인한 뒤 가상의 소수점 거래를 허용하고, 완전한 20거래일의 계산 RVOL을 비교 근거 미검증 상태로 사용합니다. 누락·충돌 봉은 보간하지 않습니다.')


def render_quality_details(report, performance=None, *, show_benchmarks=True):
    import streamlit as st
    from .session_app import _table, timestamp
    with st.expander('우선 조회·요청 지연·과거 봉 보충 근거'):
        source = report.get('source_state') or {}
        st.caption('토스 호가 시각은 마지막 호가 변동 시각입니다. 오래된 시각만으로 통신 지연·중단을 확정할 수 없습니다.')
        st.caption('위험 호가 전달: '+timestamp(source.get('priority_delivered_at'))+' · 후보보다 먼저 엔진에 전달합니다. 네트워크 오류·거래소 지연까지 성공을 보장하지 않습니다.')
        hidden = set() if show_benchmarks else {'SPY', 'QQQ'}
        _table([r for r in source.get('read_measurements',[]) if r.get('symbol') not in hidden],
               '수집 주기 계측 자료가 없습니다.')
        _table(history_progress_rows({s:r for s,r in source.get('history_progress',{}).items() if s not in hidden}),
               '과거 봉 보충 이력이 없습니다.')
        reference_rows = [{'종목':s,**row} for s,row in report.get('market_reference_quality',{}).items() if s not in hidden]
        if reference_rows:
            _table(reference_rows)
    with st.expander('처리 속도 확인'):
        latest = (performance or {}).get('latest',{})
        st.caption('마지막 수집: '+timestamp(latest.get('observed_at'))+
            f" · 전체 {latest.get('elapsed_seconds','—')}초 · 프로세스 CPU {latest.get('process_cpu_seconds','—')}초")
        _table(performance_rows(latest),'새 버전으로 수집을 실행하면 측정 결과가 나옵니다.')
        st.caption('DB 작업별 내역 · 느린 작업부터 표시합니다. SQL 원문·접속 정보는 저장하지 않습니다.')
        _table(database_rows(latest),'DB 작업별 측정 결과가 아직 없습니다.')
        st.caption('아래 작업 시간은 서로 포함될 수 있어 합산하지 않습니다. API 시간에는 호출 간격·재시도를 분리하며, HTTP 응답 대기 중 다른 작업에 밀린 시간은 포함될 수 있습니다. DB 요청 시간은 MySQL에서 측정합니다. CPU 시간은 같은 프로세스의 뉴스 작업 등도 포함합니다.')
        slow = (performance or {}).get('slowest_this_process',[])
        _table([{'확인 시각':timestamp(r.get('observed_at')),'전체 시간(초)':r['elapsed_seconds'],
            '프로세스 CPU(초)':r['process_cpu_seconds']} for r in slow], '느린 수집 기록이 없습니다.')


def history_progress_rows(progress):
    from .session_app import timestamp
    states={'SESSION_WINDOW_REACHED':'당일 조회 범위 도달','WINDOW_CACHED':'저장 자료 재사용',
            'PAGING':'과거 구간 조회 중','DONE':'조회 종료','EXHAUSTED':'더 이전 자료 없음',
            'WINDOW_REACHED':'필요 조회 범위 도달','CURSOR_STALLED':'다음 조회 위치 확인 필요'}
    return [{'종목':symbol,'보충 상태':states.get(row.get('status'),row.get('status','UNKNOWN')),
             '추가 조회 횟수':row.get('pages',0),'다음 조회 기준':timestamp(row.get('cursor')),
             '마지막 시도':timestamp(row.get('last_attempt_at')),
             '마지막 수신':timestamp(row.get('last_received_at'))}
            for symbol,row in progress.items()]


def performance_rows(snapshot):
    labels = {'api_pacing':'API 호출 간격 대기','api_http':'API 응답 대기','api_retry_wait':'API 재시도 대기',
        'db_query':'DB 요청·응답','db_commit':'DB 저장 확정','json_encode':'DB 자료 변환',
        'engine_batch':'엔진 판단·저장 전체','engine_persist':'엔진 상태 저장','history_save':'분봉 합치기·저장',
        'history_load':'과거 분봉 읽기·기록','indicators':'매매 지표 계산','rvol':'RVOL 계산',
        'bar_quality':'분봉 품질 검사','warmup':'예열 전체','watchlist_publish':'감시 목록 저장'}
    return [{'작업':labels.get(row['phase'],'기타 작업'),'횟수':row['calls'],
             '누적 시간(초)':row['seconds'],'최장 시간(초)':row['max_seconds']}
            for row in snapshot.get('phases',[])]


def database_rows(snapshot):
    operations={'SELECT':'조회','INSERT':'기록','UPDATE':'갱신','DELETE':'삭제',
                'CREATE':'구조 준비','ALTER':'구조 변경','SET':'연결 설정','START':'저장 묶음 시작'}
    tables={'pq_controls':'제어·감시 목록','pq_engine_state':'엔진 복구 상태',
        'pq_market_bars':'분봉','pq_quote_snapshots':'호가','pq_market_history_sessions':'과거 분봉',
        'pq_research_events':'재현용 입력 기록','pq_candidates':'매수 후보',
        'pq_pipeline_status':'처리 과정','pq_news_analysis':'종목 뉴스 분석',
        'pq_macro_analysis':'시장 뉴스 분석','pq_economic_events':'경제 일정',
        'pq_order_intents':'주문·화면 요청','pq_orders':'주문','pq_executions':'체결',
        'pq_positions':'보유 종목','pq_account_snapshots':'자산 기록',
        'pq_reconciliations':'장부 확인','pq_session_state':'거래 상태',
        'pq_daily_performance':'일별 성과','pq_market_regimes':'시장 방향',
        'sq_research_retention_meta':'재현 기록 정리 요약','sq_financial_ledger':'금액 장부','pq_system_logs':'운영 기록'}
    return [{'DB 작업':operations.get(r['operation'],'기타'),
             '자료':tables.get(r['table'],'연결·기타 자료'),'횟수':r['calls'],
             '누적 시간(초)':r['seconds'],'최장 시간(초)':r['max_seconds']}
            for r in sorted(snapshot.get('database',[]),key=lambda r:r['seconds'],reverse=True)]


def watchlist_rvol_rows(view, now=None):
    """오래된 관측값은 이력으로 계속 표시하며 매매 입력값으로 다시 활성화하지 않는다."""
    from datetime import datetime, timezone
    from ..models import utc
    from ..market.history import current_view
    from .session_app import timestamp, decimal_value
    now=utc(now or datetime.now(timezone.utc))
    saved={r['symbol']:r for r in (view or {}).get('items',[])}
    result=[]
    for row in current_view(view,now).get('items',[]):
        original=saved.get(row['symbol'],{})
        prior=decimal_value(original.get('calculated_value'))
        age=None
        time_known=True
        try:
            cutoff,observed=utc(row['cutoff_at']),utc(row['observed_at'])
            if not cutoff <= observed <= now:raise ValueError('future observation')
            age=int((now-cutoff).total_seconds())
        except (ValueError,TypeError,KeyError,OverflowError):
            prior=None
            time_known=False
        if prior is not None and prior < 0:prior=None
        status=('시각 미확인' if not time_known else '최신' if row.get('fresh') else '이전 계산 · 갱신 대기' if prior is not None
                else '계산 자료 부족')
        result.append({'종목':row['symbol'],'RVOL 계산값':row.get('calculated_value'),
            '마지막 계산값·참고':float(prior) if prior is not None else None,
            '비교 근거 검증값':row.get('value'),'현재성':status,'기준 시각 경과(초)':age,
            '계산 기준 시각':timestamp(row.get('cutoff_at')),'수신·평가 시각':timestamp(row.get('observed_at')),
            '과거 확보 거래일':row.get('complete_sessions'),'현재 누적 거래량':row.get('current_cumulative_volume'),
            '과거 동시간 평균':row.get('historical_mean_cumulative_volume'),
            '확인 필요':', '.join(row.get('reasons',[]))})
    return result


def render_watchlist_rvol(view, backfill, *, paper_policy=None, strategy=None):
    import streamlit as st
    from .session_app import _table
    st.subheader('감시목록 과거 분봉·RVOL')
    if backfill:
        st.caption(f"일괄 수집: {backfill.get('status','미확인')} · 완료 종목×거래일 "
                   f"{backfill.get('complete_symbol_days','—')} / {backfill.get('required_symbol_days','—')}")
    else:
        st.caption('별도 일괄 수집 기록 없음 · 저장된 분봉이 없다는 뜻은 아닙니다. 시작 시 자료 준비는 시스템·설정에서 확인하세요.')
    if strategy == 'pullback_simple':
        st.caption('현재 눌림목 전략은 이 거래량 비교값을 매수 필수 조건으로 사용하지 않습니다. 실제 매수 조건은 ‘매수 판단’에서 확인하세요.')
    elif paper_policy == 'observed_paper_v1':
        st.caption('현재 모의 설정은 주식 분할 전후의 거래량 비교가 확인되지 않아도, 필요한 분봉이 모두 있으면 계산값을 사용할 수 있습니다. 실제 전략 사용 여부는 ‘매수 판단’에서 확인하세요.')
    else:
        st.caption('계산값과 비교 근거까지 검증한 값은 다릅니다. 실제 전략 사용 여부는 ‘매수 판단’에서 확인하세요.')
    st.caption('마지막 계산값은 참고 기록입니다. 오래된 값은 현재 계산값·비교 근거 검증값에서 제외합니다.')
    empty_message = ('아직 거래량 비교 기록이 없습니다. 현재 전략의 진행 상태는 ‘매수 판단’에서 확인하세요.'
        if strategy == 'pullback_simple' else
        '아직 거래량 비교 기록이 없습니다. 과거와 당일 분봉 자료가 준비되면 계산값이 표시됩니다.')
    _table(watchlist_rvol_rows(view), empty_message)
