"""관리자에게 자금 반영 상태를 보여 준다. 증권사 송금은 실행하지 않는다."""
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


def read_capital_sync_status(path):
    """개인 자금의 작은 상태 한 건만 읽고 거래 이력은 조회하지 않는다."""
    from ..database.repository import Repository
    from ..database.dashboard_read import read_budget
    with closing(Repository(path, initialize=False, dashboard=True)) as repo:
        with read_budget(repo, seconds=2):
            return repo.get_control('live_capital_sync_status')


def render_automatic_capital_status(row):
    import streamlit as st
    from .performance_display import _money
    labels = {
        'BASELINING': '첫 입출금 확인 중입니다. 기존 배정금은 그대로 유지합니다.',
        'CURRENT': '마지막 확인한 내역까지 반영했습니다. 추가로 반영할 달러 입출금은 없습니다.',
        'APPLIED': '확인한 달러 입출금을 전략 운용 자금에 반영했습니다.',
        'PENDING': '입출금 반영을 기다리고 있습니다. 보유·미체결과 계좌 상태를 확인한 뒤 자동 반영합니다.',
        'REVIEW': '입출금 내역을 확인해야 합니다. 금액을 추정해서 반영하지 않습니다.',
        'UNAVAILABLE': '입출금 조회를 완료하지 못했습니다. 마지막 자금 기록을 유지합니다.',
        'WAITING_ACCOUNT': '입출금을 반영하기 전에 실제 계좌와 전략 장부가 일치하는지 확인하고 있습니다.',
    }
    st.caption('토스에서 확인한 새 달러 입출금·환전 내역을 운용 자금에 자동 반영합니다. 금액을 따로 등록하지 않아도 됩니다.')
    status = row.get('status')
    checked_at = timestamp(row.get('checked_at'))
    checked_age = age_seconds(row.get('checked_at'), datetime.now(timezone.utc))
    unknown_times = {'—', '시간대 확인 필요', '시각 확인 필요'}
    if (not isinstance(status, str) or status not in labels or checked_at in unknown_times
            or checked_age is None):
        st.warning('입출금 자동 반영 상태를 확인하지 못했습니다. 확인 완료나 변동 없음으로 판단하지 마세요.')
    elif checked_age > 180:
        st.warning('입출금 확인 결과가 3분 넘게 갱신되지 않았습니다. 현재 반영 상태는 미확인입니다.')
    elif status in {'REVIEW', 'UNAVAILABLE'}:
        st.warning(labels[status])
    elif status == 'APPLIED':
        st.success(labels[status])
    else:
        st.info(labels[status])
    if checked_at not in unknown_times:
        st.caption('마지막 확인: '+checked_at)
    if status == 'PENDING':
        st.caption('반영 대기 중에는 신규 매수를 보류합니다. 기존 보유 종목의 위험 관리 매도는 계속할 수 있습니다.')
        count = row.get('pending_count')
        amount = decimal_value(row.get('pending_amount'))
        details = []
        if type(count) is int and 0 <= count <= 1000000:
            details.append(str(count)+'건')
        if amount is not None and amount.copy_abs() <= Decimal('1000000000'):
            details.append('순변동 '+_money(amount, signed=True))
        if details:
            label = '마지막 대기 기록: ' if checked_age is None or checked_age > 180 else '반영 대기: '
            st.caption(label+' · '.join(details))
    applied_at = timestamp(row.get('last_applied_at'))
    applied_amount = decimal_value(row.get('last_applied_amount'))
    if (applied_at not in unknown_times and applied_amount is not None
            and applied_amount.copy_abs() <= Decimal('1000000000')):
        st.caption('최근 반영: '+_money(applied_amount, signed=True)+' · '+applied_at)
    st.caption('처음 연결할 때 이미 있던 현금과 과거 입출금은 추가하지 않습니다. 기존 전략 배정금을 유지하고 이후 확인한 변동부터 반영합니다.')
    st.caption('수익률은 전략 배정금을 실제로 바꾼 시점을 기준으로 계산합니다. 이후 확인한 달러 출금은 기존 미배정 현금과 관계없이 전략 배정금을 줄입니다.')
    st.caption('원화 입금은 달러로 환전된 내역이 확인된 뒤 반영합니다. 실제 송금·환전이나 매매 시작은 실행하지 않습니다.')
    st.caption('기존 수익률은 유지하며 입출금을 수익으로 계산하지 않습니다. 배정금이 늘면 이후 매수 금액과 위험 예산도 늘 수 있습니다.')


def render_capital_panel(data, view, path):
    import streamlit as st
    from .access import is_admin
    from .overview import live_strategy_view
    from ..dashboard_mode import inspection_mode
    if not is_admin() or not live_strategy_view(data):
        return
    st.subheader('전략 운용 자금')
    render_capital_summary(data.state, view['account'])
    try:
        sync_status = read_capital_sync_status(path)
    except Exception:
        st.warning('입출금 자동 반영 상태를 조회하지 못했습니다. 중복 반영을 막기 위해 금액 입력을 잠시 사용할 수 없습니다. 새로고침 후 다시 확인하세요.')
        return
    if isinstance(sync_status, dict) and sync_status.get('enabled') is True:
        render_automatic_capital_status(sync_status)
        if inspection_mode():
            st.info('점검 화면에는 저장된 확인 결과를 표시합니다. 자동 반영은 실계좌 운영 프로그램이 처리합니다.')
        return
    if sync_status is not None and (not isinstance(sync_status, dict) or sync_status.get('enabled') is not False):
        st.warning('입출금 자동 반영 설정을 확인하지 못했습니다. 확인 전에는 자금 변경을 요청할 수 없습니다.')
        return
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
