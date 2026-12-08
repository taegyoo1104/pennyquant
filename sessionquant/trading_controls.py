"""화면의 요청을 엔진에 전달한다. 화면은 브로커 API를 호출하지 않는다."""
from datetime import datetime,timezone
from uuid import uuid4
from .models import utc,symbol_valid

ACTIONS={'start','sell_symbol','stop_all','adjust_capital'}
KEY='trade_control_state'


def can_start(state):
    """엔진이 운영자 요청 청산의 완료를 보고한 뒤 모의매매를 재개할 수 있다."""
    if state.get('mode') == 'live':
        from .live.cd_gate import maintenance_blocked
        if maintenance_blocked():
            return False
    if state.get('data_ready') is False or state.get('completed'):
        return False
    if state.get('status')=='WAITING' and not state.get('draining'):
        return True
    return (state.get('mode')=='paper' and state.get('status')=='STOPPED'
            and state.get('draining') is True and not state.get('running'))


def begin_session(repo,*,mode,account_seq=None,now=None,armed=True):
    now=utc(now or datetime.now(timezone.utc))
    state={'run_id':uuid4().hex,'mode':mode,'account_seq':account_seq,'armed':armed,
        'running':False,'draining':False,'status':'WAITING','heartbeat':now.isoformat(),
        'started_at':now.isoformat(),'message':'매매 시작을 기다리고 있습니다.'}
    repo.set_control(KEY,state)
    return state


def enqueue(repo,action,*,run_id,account_seq=None,symbol=None,now=None,command_id=None):
    from .dashboard_mode import require_writable_dashboard
    require_writable_dashboard()
    if action == 'adjust_capital':
        raise ValueError('전략 자금 변경은 금액·현재 장부를 확인하는 전용 요청을 사용하세요.')
    from .dashboard.access import protected
    if action == 'start' and protected():
        from .market.bars import session_bounds
        clock = utc(now or datetime.now(timezone.utc))
        bounds = session_bounds(clock)
        if not bounds or not bounds[0] <= clock < bounds[1]:
            raise ValueError('정규장 운영 시간이 아닙니다. 매매를 시작할 수 없습니다.')
    if action not in ACTIONS: raise ValueError('지원하지 않는 거래 제어 요청입니다.')
    if action=='sell_symbol': symbol_valid(symbol)
    now=utc(now or datetime.now(timezone.utc))
    state=repo.get_control(KEY,{})
    if action == 'start' and state.get('mode') == 'live':
        from .live.cd_gate import maintenance_blocked, MAINTENANCE_MESSAGE
        if maintenance_blocked():
            raise ValueError(MAINTENANCE_MESSAGE)
    if state.get('run_id')!=run_id or state.get('account_seq')!=account_seq:
        raise ValueError('실행 중인 엔진과 계좌를 다시 확인하세요.')
    if not state.get('armed') or not 0<=(now-utc(state['heartbeat'])).total_seconds()<=60:
        raise ValueError('엔진이 연결되지 않았거나 거래 제어가 비활성화돼 있습니다.')
    cid=command_id or 'ui-'+uuid4().hex
    previous=repo.get_record('order_intents',cid)
    if previous: return previous
    value={'id':cid,'kind':'dashboard_command','action':action,'run_id':run_id,
        'account_seq':account_seq,'symbol':symbol,'requested_at':now.isoformat(),'status':'pending'}
    value['requested_by'] = 'dashboard_admin' if protected() else 'local_operator'
    repo.record('order_intents',value)
    return value


def command_is_pending(item, now):
    """만료된 원장 행은 화면·중복 검사에서 진행 중 요청으로 취급하지 않는다."""
    try:
        return (item.get('kind') == 'dashboard_command' and item.get('status') == 'pending'
            and item.get('action') in ACTIONS
            and 0 <= (utc(now) - utc(item['requested_at'])).total_seconds() <= 60)
    except (KeyError, TypeError, ValueError):
        return False


def pending(repo,state,now):
    result=[]
    for item in repo.pending_dashboard_commands(now):
        try:
            valid=(item.get('run_id')==state['run_id'] and item.get('account_seq')==state['account_seq']
                and command_is_pending(item, now))
        except (KeyError,TypeError,ValueError): valid=False
        if not valid:
            repo.record('order_intents',{**item,'status':'expired','message':'만료되었거나 이전 실행의 요청입니다.'})
        else: result.append(item)
    # 종료는 같은 갱신 주기의 시작보다 우선한다.
    return sorted(result,key=lambda r:r['action']!='stop_all')


def acknowledge(repo,item,*,ok=True,message='요청을 접수했습니다.'):
    repo.record('order_intents',{**item,'status':'accepted' if ok else 'rejected','message':message})


def heartbeat(repo,state,*,now,flat=False):
    if state['draining']:
        state['status']='STOPPED' if flat else 'LIQUIDATING'
    elif state.get('pending_manual_sells'): state['status']='LIQUIDATING'
    elif state.get('completed'): state['status']='STOPPED'
    elif state.get('data_ready') is False: state['status']='WARMING'
    elif state['running']: state['status']='RUNNING'
    else: state['status']='WAITING'
    state['heartbeat']=utc(now).isoformat()
    repo.set_control(KEY,state)


def _live_strategy_identity(repo, state, ledger):
    """화면의 모드 표시에 의존하지 않고 현재 실행과 실제 장부의 계좌를 맞춘다."""
    identity = repo.get_control('live_strategy_identity_v1', {}) or {}
    account = state.get('account_seq')
    broker = ledger.get('broker') or {}
    return (repo.get_control('runtime_kind') == 'live_strategy'
        and ledger.get('environment') == 'LIVE_LOCAL'
        and broker.get('mode') == 'live'
        and identity.get('version') == 1
        and type(account) is int and account > 0
        and identity.get('account_seq') == account
        and broker.get('account_seq') == account)


def request_command(repo,action,*,run_id,environment,symbol=None,now=None):
    """동일 제어 행을 잠가 복수 화면의 요청을 직렬화하고 현재 실행을 재검증한다."""
    from .dashboard_mode import require_writable_dashboard
    require_writable_dashboard()
    from hashlib import sha256
    now=utc(now or datetime.now(timezone.utc))
    result=[]
    def locked(state):
        mode='live' if environment=='LIVE_LOCAL' else 'paper' if environment=='PAPER_LOCAL' else None
        if mode is None or state.get('mode')!=mode or state.get('run_id')!=run_id:
            raise ValueError('화면과 엔진 실행 환경이 다릅니다.')
        if not state.get('armed') or not 0<=(now-utc(state['heartbeat'])).total_seconds()<=60:
            raise ValueError('엔진 연결이 만료됐습니다.')
        ledger = repo.load_state() or {}
        live_strategy = mode == 'live' and repo.get_control('runtime_kind') == 'live_strategy'
        if live_strategy and not _live_strategy_identity(repo, state, ledger):
            raise ValueError('실계좌 실행과 저장된 장부의 계좌가 다릅니다.')
        if action=='start' and not can_start(state):
            raise ValueError('현재 엔진 상태에서 시작할 수 없습니다.')
        for row in repo.pending_dashboard_commands(now):
            if (command_is_pending(row, now) and row.get('run_id') == run_id
                    and row.get('account_seq') == state.get('account_seq')
                    and row.get('action') == 'adjust_capital'):
                raise ValueError('전략 자금 변경 요청 처리 후 매매 조작을 다시 확인하세요.')
            if (command_is_pending(row, now) and row.get('run_id')==run_id
                and row.get('account_seq')==state.get('account_seq')
                and row.get('action')==action and row.get('symbol')==symbol):
                result.append(row);return state
        if action=='sell_symbol':
            from .portfolio.models import decimal
            broker = ledger.get('broker') or {}
            if live_strategy:
                # 체결 확인 작업이 전략 체크포인트보다 먼저 커밋될 수 있다.
                # 실제 수량과 진행 중 청산 의도는 전용 장부를 다시 읽는다.
                broker = repo.get_control('live_portfolio_v1', {}) or {}
                if broker.get('mode') != 'live' or broker.get('account_seq') != state.get('account_seq'):
                    raise ValueError('실계좌 관리 수량의 출처를 확인하지 못했습니다.')
            position=(broker.get('positions') or {}).get(symbol,{})
            if (mode!='paper' and not live_strategy) or decimal(position.get('qty','0'))<=0:
                raise ValueError('전략 관리 수량을 검증할 수 없습니다.')
            if symbol in (broker.get('exit_intents') or {}):
                raise ValueError('이미 매도 처리 중입니다. 남은 수량을 확인하세요.')
            orders=repo.recent('orders',10000)
            if any(r.get('symbol')==symbol and str(r.get('side')).lower()=='sell' and str(r.get('status')).lower() not in {'filled','cancelled','canceled','rejected'} for r in orders):
                raise ValueError('매도 주문이 진행 중입니다.')
        cid='ui-'+sha256(f"{run_id}:{state.get('heartbeat')}:{action}:{symbol}".encode()).hexdigest()
        result.append(enqueue(repo,action,run_id=run_id,account_seq=state.get('account_seq'),symbol=symbol,now=now,command_id=cid))
        return state
    repo.update_control(KEY,locked,{})
    return result[0]


def render_controls(repo,*,positions,now=None,environment=None,readonly=False,compact=False,ledger_state=None):
    """실행별 확인 상태를 보존하고 최종 버튼 클릭에서만 기존 큐를 사용한다."""
    import streamlit as st
    from .dashboard.access import is_admin
    if not is_admin():
        st.caption('공개 조회 · 매매 조작은 관리자만 할 수 있습니다.')
        return
    from .dashboard_mode import inspection_mode, inspection_start_message
    if inspection_mode():
        st.markdown('**자동매매 꺼짐 · 기록 조회 중**')
        st.caption(inspection_start_message(now))
        if st.button('매매 시작', key='trading-start'):
            st.info(inspection_start_message(now))
        st.button('일괄 매매 종료·청산', disabled=True, key='trading-stop')
        return
    now=utc(now or datetime.now(timezone.utc));state=repo.get_control(KEY,{})
    if not compact:st.subheader('실행 상태')
    if not state:
        st.caption('프로그램 연결 확인 필요')
        if compact:
            st.button('매매 시작',disabled=True,key='trading-start')
            st.button('일괄 매매 종료·청산',disabled=True,key='trading-stop')
        return
    environment=environment or ('LIVE_LOCAL' if state.get('mode')=='live' else 'PAPER_LOCAL')
    try:active=state.get('armed') and 0<=(now-utc(state['heartbeat'])).total_seconds()<=60
    except (KeyError,ValueError,TypeError):active=False
    expected='live' if environment=='LIVE_LOCAL' else 'paper' if environment=='PAPER_LOCAL' else None
    active=bool(active and expected==state.get('mode') and not readonly)
    # 화면용 스냅샷으로 표시하되 최종 요청에서는 현재 장부를 다시 검사한다.
    ledger = ledger_state if ledger_state is not None else repo.load_state() or {}
    live_strategy = expected == 'live' and _live_strategy_identity(repo, state, ledger)
    if expected == 'live' and repo.get_control('runtime_kind') == 'live_strategy' and not live_strategy:
        active = False
    from .dashboard.labels import label
    status=label(state.get('status','UNKNOWN')) if active else '연결 확인 필요 · 조회만 가능'
    if compact:
        if active:status={'WAITING':'자동매매 꺼짐','RUNNING':'자동매매 켜짐'}.get(state.get('status'),status)
        columns=st.columns([2,1,1])
        columns[0].markdown('**'+status+'**')
        if state.get('status')=='WAITING' and active:columns[0].caption('매매 시작 버튼 대기')
        if state.get('status')=='RUNNING' and active:
            columns[0].caption('조건이 맞을 때 실제 주문을 전송합니다. 접수와 체결은 별도로 확인합니다.'
                if expected=='live' else '조건이 맞을 때만 모의 주문을 냅니다.')
    else:st.write('**실행 상태 · '+status+'**')
    run=state['run_id']
    requests=[r for r in repo.recent('order_intents',200) if r.get('kind')=='dashboard_command' and r.get('run_id')==run]
    selling=set((ledger.get('broker') or {}).get('exit_intents') or {})
    unresolved=[r for r in repo.pending_dashboard_commands(now) if command_is_pending(r, now)
        and r.get('run_id')==run and r.get('account_seq')==state.get('account_seq')]
    def submit(action,symbol=None):
        try:
            request_command(repo,action,run_id=run,environment=environment,symbol=symbol,now=now)
            st.rerun()
        except Exception:st.error('요청을 전달하지 못했습니다. 현재 실행·관리 수량·미체결을 확인하세요.')
    if expected == 'live':
        from .live.cd_gate import maintenance_blocked, MAINTENANCE_MESSAGE
        if maintenance_blocked():
            st.info(MAINTENANCE_MESSAGE+' 보유 관리와 청산은 계속 사용할 수 있습니다.')
    resume=state.get('mode')=='paper' and state.get('status')=='STOPPED' and state.get('draining') is True
    start_label='매매 재개' if resume else '매매 시작'
    with columns[1].popover(start_label,width='stretch',type='primary') if compact else st.expander(start_label+' 확인'):
        if resume:st.caption('청산이 끝난 모의매매를 재개합니다. 기존 자금·손익·거래 기록과 위험 제한은 유지됩니다.')
        confirm=st.checkbox('표시된 계좌와 모드를 확인했습니다.',key=('confirm-resume-' if resume else 'confirm-start-')+run)
        if st.button(start_label,disabled=not active or bool(unresolved) or not can_start(state) or not confirm,key='trading-start'):submit('start')
    with columns[2].popover('전체 매도',width='stretch') if compact else st.expander('일괄 매매 종료·청산 확인'):
        st.caption('신규 매수 차단 → 미체결 매수 취소 → 전략 관리 포지션 시장가 청산. 시장 시간·유동성에 따라 부분체결/미체결될 수 있습니다.')
        if expected=='paper':st.caption('보유 수량과 미체결 주문이 모두 정리되면 매매 재개를 누를 수 있습니다.')
        st.caption('대상: '+(', '.join(str(r.get('symbol'))+' '+str(r.get('qty'))+'주' for r in positions) or '관리 포지션 없음/미확인'))
        confirm=st.checkbox('시스템 관리 포지션 전량 청산 위험을 확인했습니다.',key='confirm-stop-'+run)
        live_ok=st.checkbox('실제 계좌의 청산 요청임을 추가 확인했습니다.',key='confirm-live-'+run) if expected=='live' else True
        if st.button('일괄 매매 종료·청산 요청',disabled=not active or not confirm or not live_ok or any(r.get('action')=='stop_all' for r in unresolved),key='trading-stop'):submit('stop_all')
    from .portfolio.models import decimal
    from .dashboard.instrument_names import korean_name
    for row in [] if compact else positions:
        symbol=row.get('symbol');qty=row.get('qty')
        if not symbol:continue
        try:positive=decimal(qty)>0
        except (ValueError,TypeError):positive=False
        name = korean_name(symbol, row)
        display_name = f'{name}({symbol})' if name else symbol
        sell_label = f'{display_name} {qty}주 전량 매도'
        with st.expander(sell_label):
            if expected=='paper':st.caption('주 단위의 모의 보유 수량입니다. 금액에 맞춰 매수하므로 1주보다 적을 수 있어요.')
            st.caption(label(environment)+' · 시장가 위험/미체결 수량은 엔진에서 다시 확인합니다.')
            confirm=st.checkbox(f'{sell_label}를 확인합니다.',key='confirm-sell-'+symbol+'-'+run)
            if expected=='live':st.caption('증권사가 확인한 전략 관리 수량만 매도 요청합니다. 체결 전까지 보유 수량은 남습니다.')
            if st.button(sell_label,key='sell-'+symbol,disabled=not active or (expected=='live' and not live_strategy) or not positive or not confirm or symbol in selling or any(r.get('symbol')==symbol for r in unresolved)):
                submit('sell_symbol',symbol)
    if not compact:
        st.caption('주문 처리와 남은 수량은 매매 내역에서 확인하세요.')
        for row in requests[-5:]:st.caption(str(row.get('action'))+': '+str(row.get('status')))


def finish_session(repo,state):
    try:
        state.update(armed=False,running=False,status='OFFLINE')
        if state.get('mode') == 'live':
            # 종료 중 새 실행이 시작돼도 이전 프로세스가 새 실행 상태를 덮어쓰지 않는다.
            def finish_current(current):
                if all(current.get(key) == state.get(key) for key in ('mode', 'account_seq', 'run_id')):
                    return {**current, 'armed': False, 'running': False, 'status': 'OFFLINE'}
                return current
            repo.update_control(KEY, finish_current, {})
        else:
            repo.set_control(KEY,state)
    except Exception: pass
