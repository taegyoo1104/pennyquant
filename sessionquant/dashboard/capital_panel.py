"""관리자가 요청한 전략 배정금 변경만 엔진에 전달한다. 증권사 송금은 실행하지 않는다."""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from .capital_display import capital_record, render_capital_summary
from .session_app import age_seconds, decimal_value, timestamp


def adjustment_amount(value, direction):
    amount = decimal_value(value)
    if amount is None or amount <= 0 or amount > Decimal('1000000000'):
        raise ValueError('변경할 금액을 0보다 큰 달러 금액으로 입력하세요.')
    if amount != amount.quantize(Decimal('0.01')):
        raise ValueError('변경 금액은 센트 단위, 소수점 둘째 자리까지 입력하세요.')
    if direction not in {'추가 배정', '배정 회수'}:
        raise ValueError('자금 변경 방향을 확인하세요.')
    return format(amount if direction == '추가 배정' else -amount, '.2f')


def render_capital_panel(data, view, path):
    import streamlit as st
    from .access import is_admin
    from .overview import live_strategy_view
    from ..dashboard_mode import inspection_mode
    if not is_admin() or not live_strategy_view(data):
        return
    st.subheader('전략 운용 자금')
    render_capital_summary(data.state, view['account'])
    st.caption('토스 계좌의 입출금과 이 전략의 배정금은 별도입니다. 추가 배정은 토스에 입금한 뒤 요청하고, 출금은 먼저 배정금을 회수한 뒤 토스에서 진행하세요.')
    st.caption('추가 배정하면 이후 매수 금액과 위험 예산도 늘 수 있습니다. 기존 체결·손익 기록은 유지하며 매매 시작이나 실제 송금은 실행하지 않습니다.')
    if inspection_mode():
        st.info('점검 화면에서는 자금을 변경하지 않습니다. 실계좌 운영 화면에서 요청하세요.')
        return
    engine = data.engine_state or {}
    row = capital_record(data.state, view['account']) or {}
    revision = row.get('capital_revision')
    run_id = engine.get('run_id')
    age = age_seconds(engine.get('heartbeat'), datetime.now(timezone.utc))
    ready = (data.connected and not data.error and isinstance(run_id, str) and bool(run_id)
        and type(revision) is int and revision >= 0 and engine.get('mode') == 'live'
        and engine.get('armed') is True and engine.get('running') is False
        and (not engine.get('draining') or engine.get('status') == 'STOPPED')
        and not engine.get('pending_manual_sells')
        and age is not None and 0 <= age <= 30 and not view.get('positions'))
    if not ready:
        st.info('연결된 엔진에서 매매를 중지하고 보유·미체결이 없는 상태로 요청하세요. 최신 자금 기록이 없으면 변경할 수 없습니다.')
    form_key = 'capital-adjustment-'+str(run_id)+'-'+str(revision)
    with st.form(form_key):
        direction = st.radio('변경 방향', ('추가 배정', '배정 회수'), horizontal=True)
        value = st.text_input('변경 금액 (USD)', placeholder='예: 900.00', max_chars=24)
        confirmed = st.checkbox('금액과 방향을 확인했으며 전략 배정금을 변경합니다.')
        submitted = st.form_submit_button('자금 변경 요청', disabled=not ready)
    if submitted:
        if not confirmed:
            st.warning('금액과 방향을 확인한 뒤 확인란을 선택하세요.')
        else:
            try:
                amount = adjustment_amount(value, direction)
                signature = (run_id, revision, amount)
                saved = st.session_state.get('_sq_capital_request') or {}
                if saved.get('signature') != signature:
                    saved = {'signature': signature, 'id': 'capital-ui-'+uuid4().hex}
                    st.session_state['_sq_capital_request'] = saved
                st.session_state['_sq_capital_receipt_id'] = saved['id']
                from ..database.repository import Repository
                from ..capital_controls import request_capital_adjustment
                with closing(Repository(path, initialize=False)) as repo:
                    result = request_capital_adjustment(repo, amount=amount, expected_revision=revision,
                        run_id=run_id, environment='LIVE_LOCAL', command_id=saved['id'])
                st.session_state['_sq_capital_receipt_id'] = result['id']
                st.success('자금 변경 요청을 전달했습니다. 아래 처리 결과를 확인하세요. 매매 시작은 별도입니다.')
            except (ValueError, PermissionError) as exc:
                st.warning(str(exc))
            except Exception:
                st.warning('요청 결과를 확인하지 못했습니다. 처리 기록을 새로 확인한 뒤 같은 요청을 다시 확인하세요.')
    receipt_id = st.session_state.get('_sq_capital_receipt_id')
    if isinstance(receipt_id, str) and receipt_id:
        try:
            from ..database.repository import Repository
            from ..database.dashboard_read import read_budget
            with closing(Repository(path, initialize=False)) as repo:
                with read_budget(repo, seconds=2):
                    receipt = repo.get_record('order_intents', receipt_id) or {}
            if receipt.get('run_id') == run_id and receipt.get('action') == 'adjust_capital':
                label = {'pending':'엔진 확인 대기', 'accepted':'자금 변경 완료',
                         'rejected':'변경하지 않음', 'expired':'요청 만료'}.get(receipt.get('status'), '결과 미확인')
                st.caption('최근 요청: '+label+' · '+timestamp(receipt.get('requested_at')))
                if receipt.get('status') in {'rejected', 'expired'}:
                    st.info(receipt.get('message') or '엔진 상태와 자금 기록을 확인한 뒤 다시 요청하세요.')
                    saved = st.session_state.get('_sq_capital_request') or {}
                    if saved.get('id') == receipt_id:
                        # 변경하지 않았다는 확정 기록만 다음 명시적 요청에 새 ID를 허용한다.
                        st.session_state.pop('_sq_capital_request', None)
        except Exception:
            st.caption('최근 자금 요청 결과를 조회하지 못했습니다. 새로고침 후 확인하세요.')
