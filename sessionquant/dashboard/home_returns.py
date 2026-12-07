"""저장된 전략 자금 기준으로 수익률을 표시하며 표시 과정에서 장부를 초기화하지 않는다."""
from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

from .performance_display import two_decimals
from .session_app import decimal_value
from .capital_display import capital_record

COLORS = {'gain':'#f87171', 'loss':'#60a5fa', 'flat':'#9baec4'}


def account_returns(state, account, now, *, execution_mode='paper'):
    broker = state.get('broker') or {}
    equity = decimal_value(account.get('equity'))
    initial = decimal_value((broker.get('settings') or {}).get('initial_cash'))
    daily = decimal_value(account.get('day_start_equity'))
    capital = capital_record(state, account)
    current_day = False
    try:
        current_day = date.fromisoformat(str(broker.get('session_date'))) == now.astimezone(ZoneInfo('America/New_York')).date()
        if not current_day:
            daily = None
    except (ValueError, TypeError):
        daily = None
    rows = []
    live = execution_mode == 'live'
    for key, label, base, caption, help_text in (
        ('daily','일간 수익률',daily,'미국 거래일 기준',
         ('오늘의 전략 기준 자산 대비 현재 전략 총자산 변화입니다.' if live else '오늘의 기준 자산 대비 현재 모의 총자산 변화입니다.')+
         ' 미국 날짜 기준이며 같은 날 재시작해도 기준을 유지합니다.'),
        ('total','총 수익률',initial,'최초 전략 배정 자금 기준' if live else '최초 모의 자금 기준',
         ('이 전략의 최초 배정 자금 대비 현재 전략 총자산 변화입니다. 계좌 전체 수익률과 다릅니다.' if live else
          '이 모의 장부의 최초 자금 대비 현재 총자산 변화입니다.')+' 날짜 변경·재시작으로 초기화하지 않습니다.'),
    ):
        text, tone = '—', 'flat'
        change = None
        if capital is not None:
            ratio = decimal_value(capital.get('daily_return' if key == 'daily' else 'total_return'))
            if equity is not None and ratio is not None and (key != 'daily' or current_day):
                try:
                    change = ratio*100
                except ArithmeticError:
                    pass
            caption = '입출금 제외 · 미국 거래일 기준' if key == 'daily' else '입출금 제외 · 시간가중수익률'
            help_text = ('자금을 넣거나 뺀 직전과 직후의 성과를 이어 계산하여 입출금을 수익으로 잡지 않습니다. '+
                         ('계좌 전체 수익률과 다릅니다. ' if live else '')+
                         '투자한 금액의 크기보다 전략의 운용 성과를 나타내며 재시작해도 유지합니다.')
        elif equity is not None and base is not None and base > 0:
            try:
                change = (equity-base)/base*100
            except ArithmeticError:
                pass
        if change is not None:
            try:
                cut = two_decimals(change)
                if cut != '—':
                    shown = Decimal(cut)
                    tone = 'gain' if shown > 0 else 'loss' if shown < 0 else 'flat'
                    text = ('+' if shown > 0 else '') + cut + '%'
            except ArithmeticError:
                pass
        rows.append({'key':key,'label':label,'value':text,'tone':tone,'caption':caption,
                     'help':help_text+' 이미 낸 수수료와 보유 종목의 평가손익을 포함한 마지막 저장 장부 기준입니다. 소수점 둘째 자리까지 표시합니다.'})
    return rows


def render_account_returns(columns, state, account, now, *, execution_mode='paper'):
    import streamlit as st
    for column, row in zip(columns, account_returns(state,account,now,execution_mode=execution_mode)):
        key = 'home_return_'+row['key']
        with column.container(key=key):
            st.markdown('<style>.st-key-home_metrics .st-key-'+key+
                        ' [data-testid="stMetricValue"]{color:'+COLORS[row['tone']]+'}</style>',unsafe_allow_html=True)
            st.metric(row['label'],row['value'],help=row['help'])
            st.caption(row['caption'])
