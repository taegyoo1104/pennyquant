"""입출금과 투자 성과를 구분하는 표시용 값. 저장 장부나 배정 자금을 바꾸지 않는다."""
from .session_app import decimal_value


CAPITAL_FIELDS = (
    'initial_capital', 'net_contributions', 'net_pnl', 'total_return',
    'daily_return', 'daily_pnl', 'return_index', 'capital_revision',
)


def capital_record(state, account):
    """작은 계좌 투영과 전체 장부 모두에서 동일한 자금 요약을 선택한다."""
    broker = state.get('broker') or {}
    for row in (account, broker):
        if isinstance(row, dict) and (row.get('version') == 3 or 'capital' in row
                or any(key in row for key in CAPITAL_FIELDS)):
            return row
    return None


def capital_amounts(state, account):
    row = capital_record(state, account)
    if row is not None:
        # 새 자금 기록이 불완전하면 입출금을 수익으로 계산하는 예전 식으로 돌아가지 않는다.
        return {name: decimal_value(row.get(name)) for name in ('initial_capital', 'net_contributions', 'net_pnl')}
    initial = decimal_value(((state.get('broker') or {}).get('settings') or {}).get('initial_cash'))
    equity = decimal_value(account.get('equity'))
    return {'initial_capital': initial, 'net_contributions': initial,
            'net_pnl': equity-initial if equity is not None and initial is not None else None}


def render_capital_summary(state, account):
    import streamlit as st
    from .performance_display import _money
    values = capital_amounts(state, account)
    st.caption('최초 배정금 '+_money(values['initial_capital'])+' · 순투입 자금 '+_money(values['net_contributions'])+' · 입출금 제외 투자손익 '+
               _money(values['net_pnl'], signed=True))
    st.caption('순투입 자금은 최초 배정금 + 추가 배정 − 회수입니다. 총자산에는 입출금이 반영되지만 수익률에는 반영하지 않습니다.')
