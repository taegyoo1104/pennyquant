"""단 한 번 전송하는 소수점 주문과 브로커 누적 체결 원장.

서버의 10분 중복 방지 기간 이후에도 로컬 ID를 재사용하지 않는다.
접수 결과가 불명확하면 새로운 ID로도 재매수하지 않고 운영자를 기다린다.
"""
from __future__ import annotations
import asyncio
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import re

import httpx

from ..collectors.common import CapabilityUnavailable, DataQualityError
from ..collectors.toss_market import BASE_URL
from ..models import symbol_valid, utc
from ..portfolio.models import decimal
from .order_errors import BROKER_ERROR_LABELS, capture_rejection_details, sanitize_rejection_details

TERMINAL={'FILLED','CANCELED','REJECTED'}
ACTIVE={'SUBMITTING','PENDING','PARTIAL_FILLED','PENDING_CANCEL'}
CANCEL_ISSUES={'unknown_cancel','cancel_confirmation_rejected','cancel_confirmation_unresolved'}
MINIMUM_BUY_AMOUNT = Decimal('1.00')
SYMBOL_ELIGIBILITY_REJECTIONS = {'stock-restricted', 'market-not-supported-for-stock'}
ACCOUNT_ELIGIBILITY_REJECTIONS = {'account-restricted', 'prerequisite-required'}

@dataclass(frozen=True)
class FractionalRequest:
    client_order_id: str
    symbol: str
    side: str
    amount: Decimal | None = None
    quantity: Decimal | None = None

    def __post_init__(self):
        symbol_valid(self.symbol)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,36}',self.client_order_id):
            raise ValueError('주문 ID는 영문·숫자·밑줄·하이픈 1~36자여야 합니다.')
        if self.side not in {'BUY','SELL'}: raise ValueError('주문 방향 오류')
        name='amount' if self.side=='BUY' else 'quantity'
        other='quantity' if name=='amount' else 'amount'
        if getattr(self,other) is not None or getattr(self,name) is None:
            raise ValueError('매수는 금액, 매도는 수량 하나만 지정합니다.')
        value=decimal(getattr(self,name),name,positive=True)
        if name=='amount' and value<MINIMUM_BUY_AMOUNT:
            raise ValueError('실계좌 매수 금액은 최소 1.00달러여야 합니다.')
        if len(format(value,'f'))>30: raise ValueError('주문 숫자는 30자 이하여야 합니다.')
        step=Decimal('0.01') if name=='amount' else Decimal('0.000001')
        if value!=value.quantize(step): raise ValueError('금액은 센트, 수량은 소수점 6자리 이하여야 합니다.')
        object.__setattr__(self,name,value)

    def payload(self):
        amount = format(self.amount.quantize(Decimal('0.01')),'f') if self.amount is not None else None
        quantity = format(self.quantity.quantize(Decimal('0.000001')),'f').rstrip('0').rstrip('.') if self.quantity is not None else None
        return {'clientOrderId':self.client_order_id,'symbol':self.symbol,'side':self.side,
                'orderType':'MARKET','timeInForce':'DAY',
                **({'orderAmount':amount} if amount is not None else {'quantity':quantity})}

class FractionalLiveBroker:
    """실제 체결·수수료만 저장하며 시세로 체결을 생성하지 않는다."""
    def __init__(self,market,repository,*,armed=False,clock=None,multi_strategy=False,max_positions=3,eligibility_checked_at=None):
        if type(market.account_seq) is not int or market.account_seq<1: raise ValueError("유효한 계좌 선택이 필요합니다.")
        if type(armed) is not bool: raise ValueError("실주문 활성화 값은 불리언이어야 합니다.")
        if type(multi_strategy) is not bool or type(max_positions) is not int or not 1<=max_positions<=5:
            raise ValueError('실거래 전략·보유 한도 설정 오류')
        self.multi_strategy,self.max_positions=multi_strategy,max_positions
        self.state_key='fractional_strategy_v1' if multi_strategy else 'fractional_live_v1'
        self.market,self.repo,self.armed=market,repository,armed
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.eligibility_checked_at=eligibility_checked_at
        self._eligibility_rejections={}
        self.min_entry_to_exit_minutes=30
        self.failed=False
        self.lock=asyncio.Lock()
        self.state=self.repo.get_control(self.state_key) or {
            'version':1,'account_seq':market.account_seq,'orders':{},'baseline':None,'halt_reasons':[]}
        if self.state['account_seq']!=market.account_seq:
            raise ValueError('실거래 장부의 계좌가 현재 선택한 계좌와 다릅니다.')
        for item in self.state['orders'].values():
            self._remember_eligibility_rejection(item)
            if item['status']=='SUBMITTING': item['status']='UNKNOWN'
            # 이전 장부의 전역 취소 차단도 해당 주문의 확인 상태에 연결한다.
            if item.get('cancel_requested') and not item.get('cancel_resolved') and not item.get('cancel_issue'):
                if not item.get('cancel_id'):
                    item['cancel_issue']='unknown_cancel'
                elif item.get('cancel_status') in {'REJECTED','CANCEL_REJECTED'}:
                    item['cancel_issue']='cancel_confirmation_rejected'
                elif item.get('cancel_status')=='UNKNOWN':
                    item['cancel_issue']='cancel_confirmation_unresolved'
            if item.get('cancel_requested') and not item.get('cancel_resolved'):
                prior=set(item.get('cancel_issues',[]))
                if item.get('cancel_issue') in CANCEL_ISSUES:
                    prior.add(item['cancel_issue'])
                if 'cancel_issues' not in item:
                    prior.update(set(self.state['halt_reasons']) & CANCEL_ISSUES)
                item['cancel_issues']=sorted(prior)
        self.reconciled=False
        self.observed_at=None
        self.positions={}
        self.position_currencies={}
        self.cash=Decimal(0)
        self._final_cursor=0
        self._saved_strategy_state=None
        self._conditional_task=None
        self._conditional_checked_at=None
        self._conditional_attempted_at=None

    @property
    def orders(self): return self.state['orders']

    @property
    def entry_blockers(self):
        blockers=list(self.state.get('entry_blockers',[]))
        if self.multi_strategy and (self._conditional_checked_at is None
                or not 0 <= (self.clock()-self._conditional_checked_at).total_seconds() < 30):
            return list(dict.fromkeys([*blockers,'conditional_orders_unverified']))
        return blockers

    def _remember_eligibility_rejection(self,item):
        """기존 주문 장부에서 명시적 자격 제한만 색인한다. 별도 DB 조회는 하지 않는다."""
        detail=sanitize_rejection_details(item.get('rejection'))
        if item.get('status')!='REJECTED' or not detail or detail['stage']!='submission':
            return
        code=detail['code']
        if code in ACCOUNT_ELIGIBILITY_REJECTIONS:
            scope='*'
        elif code in SYMBOL_ELIGIBILITY_REJECTIONS:
            scope=item['request']['symbol']
        else:
            return
        # 과거 장부에 응답 시각이 없으면 주문 생성 시각을 재확인 기준으로 추측하지 않는다.
        # 처음 제한을 발견한 시각을 장부에 보관하여 이후 재시작에서도 기준을 유지한다.
        if 'rejected_at' not in item:
            item.setdefault('eligibility_restriction_observed_at',self.clock().isoformat())
        try:
            rejected_at=utc(item.get('rejected_at',item.get('eligibility_restriction_observed_at')))
        except (ValueError,TypeError,KeyError,AttributeError):
            rejected_at=None
        previous=self._eligibility_rejections.get(scope)
        if (previous is None or rejected_at is None
                or (previous[0] is not None and rejected_at>=previous[0])):
            self._eligibility_rejections[scope]=(rejected_at,code)

    def eligibility_reconfirmation(self,now=None):
        """거절 이후 확인 근거가 없는 범위만 반환한다. 날짜 경과로 만료시키지 않는다."""
        now=utc(now or self.clock())
        try:
            checked=utc(self.eligibility_checked_at)
        except (ValueError,TypeError,AttributeError):
            checked=None
        return {scope: code for scope,(rejected_at,code) in self._eligibility_rejections.items()
                if checked is None or rejected_at is None or not rejected_at<checked<=now}

    def verify_eligibility(self,symbol,now=None):
        restrictions=self.eligibility_reconfirmation(now)
        code=restrictions.get('*') or restrictions.get(symbol)
        if code:
            raise CapabilityUnavailable('신규 매수 자격 재확인 필요 · '+BROKER_ERROR_LABELS[code])
        return True

    @contextmanager
    def _transaction(self):
        try:
            with self.repo.transaction(): yield
        except BaseException:
            self.failed=True; self.armed=False; self.reconciled=False
            raise

    def _save(self):
        if self.failed: raise RuntimeError('DB 저장 실패 후 재시작과 장부 확인이 필요합니다.')
        try:
            with self._transaction():
                if not self.multi_strategy or self._saved_strategy_state!=self.state:
                    self.repo.set_control(self.state_key,self.state)
                self.repo.set_control('live_adapter_status' if self.multi_strategy else 'broker_state',{'mode':'live','environment':'LIVE_LOCAL',
                    'live_orders_enabled':False,'activation':'invocation_only','reconciled':self.reconciled,
                    'halt_reasons':self.state['halt_reasons'],'observed_at':self.observed_at,
                    'entry_blockers':self.entry_blockers,
                    'eligibility_reconfirmation':self.eligibility_reconfirmation(),
                    'positions':{k:str(v) for k,v in self.positions.items()},'cash_buying_power':str(self.cash)})
                if self.multi_strategy:
                    self._saved_strategy_state=deepcopy(self.state)
                    return
                managed={}
                for symbol,qty in self.owned_quantities().items():
                    buys=[i for i in self.orders.values() if i['request']['symbol']==symbol and i['request']['side']=='BUY']
                    bought=sum((decimal(i.get('filled_quantity','0')) for i in buys),Decimal(0))
                    amount=sum((decimal(i.get('filled_amount','0')) for i in buys),Decimal(0))
                    managed[symbol]={'symbol':symbol,'qty':str(qty),'avg_price':str(amount/bought),
                        'execution_mode':'live','opened_at':buys[0]['created_at']}
                self.repo.replace_positions(managed)
                for cid,item in self.orders.items():
                    request=item['request']
                    self.repo.record('orders',{'client_id':cid,'symbol':request['symbol'],'side':request['side'].lower(),
                        'status':item['status'].lower(),'amount':request.get('orderAmount'),'qty':request.get('quantity'),
                        'filled_qty':item.get('filled_quantity','0'),'filled_notional':item.get('filled_amount','0'),
                        'fee':item.get('commission'),'tax':item.get('tax'),'broker_order_id':item.get('order_id'),
                        'created_at':item['created_at'],'execution_mode':'live',
                        'broker_rejection':sanitize_rejection_details(item.get('rejection'))})
        except BaseException:
            self.failed=True
            self.armed=False
            raise

    def _block(self,reason):
        if reason not in self.state['halt_reasons']: self.state['halt_reasons'].append(reason)
        self.reconciled=False

    def owned_quantities(self):
        result={}
        for item in self.orders.values():
            if item.get('ownership')=='external': continue
            req=item['request']; sign=1 if req['side']=='BUY' else -1
            result[req['symbol']]=result.get(req['symbol'],Decimal(0))+sign*decimal(item.get('filled_quantity','0'),nonnegative=True)
        if any(v<0 for v in result.values()): raise DataQualityError('실거래 원장의 보유 수량이 음수입니다.')
        return {k:v for k,v in result.items() if v}

    async def get_order(self,cid):
        item=self.orders[cid]
        if not item.get('order_id'): raise CapabilityUnavailable('접수 ID 미확인: 자동 재전송하지 않습니다.')
        raw=await self.market._get('/api/v1/orders/'+item['order_id'],account=True)
        req=item['request']
        if (raw.get('orderId')!=item['order_id'] or raw.get('symbol')!=req['symbol'] or raw.get('side')!=req['side']
                or raw.get('currency')!='USD' or raw.get('orderType')!='MARKET' or raw.get('timeInForce')!='DAY'
                or raw.get('status') not in TERMINAL|ACTIVE-{'SUBMITTING'}):
            self._block('order_detail_mismatch'); self._save()
            raise DataQualityError('브로커 주문 상세와 저장된 의도가 다릅니다.')
        if req['side']=='BUY':
            if decimal(raw.get('orderAmount'),positive=True)!=decimal(req['orderAmount']):
                raise DataQualityError('금액 주문 상세 불일치')
        elif decimal(raw['quantity'],positive=True)!=decimal(req['quantity']):
            raise DataQualityError('수량 주문 상세 불일치')
        if item['status'] in TERMINAL and raw['status']!=item['status']:
            raise DataQualityError('종료 주문 상태가 진행 상태로 되돌아갔습니다.')
        execution=raw['execution']
        qty=decimal(execution['filledQuantity'],nonnegative=True)
        amount=decimal(execution.get('filledAmount') or '0',nonnegative=True)
        old_qty=decimal(item.get('filled_quantity','0'))
        old_amount=decimal(item.get('filled_amount','0'))
        if qty<old_qty or amount<old_amount or (qty==old_qty and amount!=old_amount):
            raise DataQualityError('누적 체결 수량·금액이 이전 기록과 모순됩니다.')
        if req['side']=='SELL' and qty>decimal(req['quantity']): raise DataQualityError('초과 매도 체결')
        if req['side']=='BUY' and amount>decimal(req['orderAmount']): raise DataQualityError('금액 주문 초과 체결')
        if qty:
            avg=decimal(execution['averageFilledPrice'],positive=True)
            if abs(avg*qty-amount)>Decimal('0.02'): raise DataQualityError('체결 가격·금액 불일치')
            filled_at=utc(execution['filledAt'])
            if filled_at>self.clock() or filled_at<utc(item['created_at']): raise DataQualityError('체결 시각 오류')
        elif amount: raise DataQualityError('수량 없는 체결 금액')
        if raw['status']=='FILLED' and (not qty or (req['side']=='SELL' and qty!=decimal(req['quantity']))):
            raise DataQualityError('전량 체결 상태와 실제 수량 불일치')
        commission=execution.get('commission'); tax=execution.get('tax')
        for value in (commission,tax):
            if value is not None: decimal(value,nonnegative=True)
        with self._transaction():
            item.update(status=raw['status'],filled_quantity=str(qty),filled_amount=str(amount),
                commission=commission,tax=tax,filled_at=execution.get('filledAt'))
            if raw['status'] == 'REJECTED' and not item.get('rejection'):
                # 주문 상세 명세에는 거절 사유 필드가 없어 원인을 추정하지 않는다.
                item['rejection'] = sanitize_rejection_details({'stage': 'order_status'})
            if qty and not self.multi_strategy:
                # 누적 확인을 upsert한다. 재조회·수수료 확정은 체결을 추가 생성하지 않는다.
                self.repo.record('executions',{'id':'toss:'+item['order_id'],'client_id':cid,
                    'symbol':req['symbol'],'side':req['side'].lower(),'qty':str(qty),'price':str(avg),
                    'amount':str(amount),'fee':commission,'tax':tax,'timestamp':execution['filledAt'],
                    'execution_mode':'live','aggregation':'broker_cumulative','fees_final':commission is not None and tax is not None})
            self._save()
        return dict(item)

    async def get_account(self):
        accounts=await self.market.accounts()
        if not any(x.get('accountSeq')==self.market.account_seq and x.get('accountType')=='BROKERAGE' for x in accounts):
            raise CapabilityUnavailable('선택한 종합매매 계좌를 확인하지 못했습니다.')
        return {'account_seq':self.market.account_seq,'account_verified':True}

    async def get_available_cash(self):
        value=await self.market._get('/api/v1/buying-power',params={'currency':'USD'},account=True)
        if value.get('currency')!='USD': raise DataQualityError('달러 매수 가능 금액 필요')
        self.cash=decimal(value['cashBuyingPower'],nonnegative=True)
        return self.cash

    async def get_positions(self):
        raw=await self.market.holdings()
        if not isinstance(raw,dict) or not isinstance(raw.get('items'),list):
            raise DataQualityError('보유 종목 목록의 형식을 확인하지 못했습니다.')
        positions={}
        for row in raw['items']:
            symbol=row['symbol']; symbol_valid(symbol)
            if (row.get('marketCountry'),row.get('currency')) not in {('US','USD'),('KR','KRW')}:
                raise CapabilityUnavailable('보유 종목의 시장·통화를 확인하지 못했습니다.')
            self.position_currencies[symbol]=row['currency']
            if symbol in positions: raise DataQualityError('중복 보유 종목')
            positions[symbol]=decimal(row['quantity'],nonnegative=True)
        self.positions={s:q for s,q in positions.items() if q}
        return self.positions

    async def get_open_orders(self):
        result=await self.market.orders('OPEN')
        if (not isinstance(result,dict) or result.get('hasNext') is not False
                or not isinstance(result.get('orders'),list)
                or any(not isinstance(row,dict) or not isinstance(row.get('orderId'),str)
                       or not row['orderId'] for row in result['orders'])):
            raise DataQualityError('미체결 목록의 형식·완전성 미확인')
        return result['orders']

    async def _check_conditional_orders(self):
        """외부 조건주문은 취소하지 않고 신규 매수만 막는다. 빈 목록만 확인 완료다."""
        if not self.multi_strategy:
            return
        result_status='UNVERIFIED'
        cursor=None
        visited=set()
        try:
            for _ in range(5):
                page=await self.market.conditional_orders('OPEN',cursor=cursor,limit=100)
                if (not isinstance(page,dict) or not isinstance(page.get('conditionalOrders'),list)
                        or type(page.get('hasNext')) is not bool):
                    raise DataQualityError('조건주문 목록의 형식을 확인하지 못했습니다.')
                rows=page['conditionalOrders']
                if any(not isinstance(row,dict) or not isinstance(row.get('conditionalOrderId'),str)
                       or not row['conditionalOrderId'] for row in rows):
                    raise DataQualityError('조건주문 식별자를 확인하지 못했습니다.')
                if rows:
                    # 하나라도 있으면 더 많은 행을 읽지 않아도 신규 매수 보류가 확정된다.
                    self.state['entry_blockers']=['external_conditional_order']
                    result_status='PRESENT'
                    break
                if page['hasNext'] is False:
                    if page.get('nextCursor') is not None:
                        raise DataQualityError('조건주문 마지막 페이지가 일치하지 않습니다.')
                    self.state['entry_blockers']=[]
                    result_status='CLEAR'
                    break
                cursor=page.get('nextCursor')
                if not isinstance(cursor,str) or not cursor or cursor in visited:
                    raise DataQualityError('조건주문 다음 페이지를 확인하지 못했습니다.')
                visited.add(cursor)
        except Exception:
            # 주문 자격 조회 실패는 보유량 대사가 끝난 위험 축소 매도를 막지 않는다.
            pass
        if result_status=='UNVERIFIED':
            self.state['entry_blockers']=['conditional_orders_unverified']
        self.state['conditional_orders_check']={'status':result_status,'checked_at':self.clock().isoformat()}
        self._conditional_checked_at=self.clock()

    async def refresh_entry_constraints(self,*,wait=False):
        """신규 매수 자격 조회를 기다리는 동안 실제 체결·매도 확인을 멈추지 않는다."""
        if not self.multi_strategy:
            return
        if self._conditional_task is not None and self._conditional_task.done():
            await self._conditional_task
            self._conditional_task=None
        now=self.clock()
        due=(self._conditional_attempted_at is None
             or not 0 <= (now-self._conditional_attempted_at).total_seconds() < 15)
        if self._conditional_task is None and due:
            self._conditional_attempted_at=now
            self._conditional_task=asyncio.create_task(self._bounded_conditional_check())
        if self._conditional_task is not None:
            if wait:
                await self._conditional_task
                self._conditional_task=None
            else:
                # 즉시 끝나는 조회 결과만 반영하고 느린 네트워크 작업은 다음 순회에 확인한다.
                await asyncio.sleep(0)

    async def _bounded_conditional_check(self):
        try:
            async with asyncio.timeout(10):
                await self._check_conditional_orders()
        except TimeoutError:
            self.state['entry_blockers']=['conditional_orders_unverified']
            self.state['conditional_orders_check']={'status':'UNVERIFIED','checked_at':self.clock().isoformat()}
            self._conditional_checked_at=None

    async def close_entry_checks(self):
        task=self._conditional_task
        self._conditional_task=None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task,return_exceptions=True)

    def _record_cancel_issue(self,item,reason):
        issues=set(item.get('cancel_issues',[]))
        if item.get('cancel_issue') in CANCEL_ISSUES:
            issues.add(item['cancel_issue'])
        issues.add(reason)
        item['cancel_issue']=reason
        item['cancel_issues']=sorted(issues)

    async def reconcile(self):
        """주문 전송과 대사를 같은 잠금으로 직렬화한다."""
        async with self.lock:
            return await self._reconcile()

    async def _check_cancel(self,item):
        """취소 작업의 거절을 확인하되 원주문의 취소 완료로 추측하지 않는다."""
        if not self.multi_strategy or not item.get('cancel_id') or item['status'] in TERMINAL:
            return
        try:
            raw=await self.market._get('/api/v1/orders/'+item['cancel_id'],account=True)
            req=item['request']
            if (raw.get('orderId')!=item['cancel_id'] or raw.get('symbol')!=req['symbol']
                    or raw.get('side')!=req['side'] or raw.get('currency')!='USD'
                    or raw.get('orderType')!='MARKET' or raw.get('timeInForce')!='DAY'
                    or raw.get('status') not in TERMINAL|ACTIVE|{'CANCEL_REJECTED'}):
                raise DataQualityError('취소 작업 상세를 확인하지 못했습니다.')
            item['cancel_status']=raw['status']
            if raw['status'] in {'REJECTED','CANCEL_REJECTED'}:
                self._record_cancel_issue(item,'cancel_confirmation_rejected')
                self._block('cancel_confirmation_rejected')
        except (httpx.HTTPError,DataQualityError,ValueError,KeyError,TypeError):
            item['cancel_status']='UNKNOWN'
            self._record_cancel_issue(item,'cancel_confirmation_unresolved')
            self._block('cancel_confirmation_unresolved')
        self._save()

    def _resolve_confirmed_cancellations(self):
        """원주문 종료와 실제 보유량 대사가 끝난 취소 불확실성만 해제한다."""
        if not self.multi_strategy:
            return
        def issues(item):
            return ({item.get('cancel_issue')} | set(item.get('cancel_issues',[]))) & CANCEL_ISSUES
        tracked=set().union(*(issues(item) for item in self.orders.values()))
        for item in self.orders.values():
            if (issues(item) and item.get('order_id')
                    and item['status'] in TERMINAL):
                item.pop('cancel_issue',None)
                item['cancel_issues']=[]
                item['cancel_resolved']=True
                item['cancel_resolution_status']=item['status']
        unresolved=set().union(*(issues(item) for item in self.orders.values()))
        for reason in tracked - unresolved:
            if reason in self.state['halt_reasons']:
                self.state['halt_reasons'].remove(reason)

    async def _reconcile(self):
        """기존 외부 보유는 고정 기준으로 보존하며 전략 체결분만 더한다."""
        self.reconciled=False
        await self.get_account()
        def settled(item):
            return item['status'] in TERMINAL and (decimal(item.get('filled_quantity','0'))==0
                or (item.get('commission') is not None and item.get('tax') is not None))
        finals=[cid for cid,item in self.orders.items() if settled(item) and item.get('order_id')]
        audit_final=finals[self._final_cursor % len(finals)] if self.multi_strategy and finals else None
        if audit_final is not None: self._final_cursor+=1
        for cid,item in self.orders.items():
            if item['status']=='UNKNOWN' and not item.get('order_id'):
                self._block('unknown_order'); self._save()
                if self.multi_strategy: continue
                return False
            final = settled(item)
            if item.get('order_id') and (not self.multi_strategy or not final or cid==audit_final): await self.get_order(cid)
            await self._check_cancel(item)
            if item.get('cancel_requested') and not item.get('cancel_id') and item['status'] not in TERMINAL:
                self._record_cancel_issue(item,'unknown_cancel')
                self._block('unknown_cancel'); self._save()
                if not self.multi_strategy: return False
        positions=await self.get_positions()
        opened=await self.get_open_orders()
        known={i.get('order_id') for i in self.orders.values()}
        if self.multi_strategy:
            known.update(i['cancel_id'] for i in self.orders.values() if i.get('cancel_id'))
        if any(o.get('orderId') not in known for o in opened):
            self._block('external_open_order')
        if self.state['baseline'] is None:
            if self.orders: raise DataQualityError('기준 잔고 없는 주문 이력')
            self.state['baseline']={s:str(q) for s,q in positions.items()}
        expected={s:decimal(q) for s,q in self.state['baseline'].items()}
        for item in self.orders.values():
            if item.get('ownership')=='external':
                symbol=item['request']['symbol']
                expected[symbol]=expected.get(symbol,Decimal(0))-decimal(item.get('filled_quantity','0'))
        for s,q in self.owned_quantities().items(): expected[s]=expected.get(s,Decimal(0))+q
        holdings_match={s:q for s,q in expected.items() if q}==positions
        if not holdings_match:
            self._block('holdings_mismatch')
        elif self.multi_strategy and 'holdings_mismatch' in self.state['halt_reasons']:
            # 주문 상세 조회 뒤 보유 조회 전에 체결될 수 있다. 이후 완전한 대사가
            # 일치한 경우에만 이 원인을 해제하고 불명확한 주문·취소 차단은 보존한다.
            self.state['halt_reasons'].remove('holdings_mismatch')
        if holdings_match:
            self._resolve_confirmed_cancellations()
        await self.refresh_entry_constraints()
        await self.get_available_cash()
        self.observed_at=self.clock().isoformat()
        self.reconciled=not self.state['halt_reasons']
        self._save()
        if not self.multi_strategy:
            self.repo.record('reconciliations',{'id':self.observed_at,'timestamp':self.observed_at,
                'mode':'live','ok':self.reconciled,'issues':self.state['halt_reasons']})
        return self.reconciled

    def _require_write(self,*,for_exit=False,cancellation=False):
        if not self.armed or self.failed: raise CapabilityUnavailable('실제 주문은 이번 실행의 명시적 활성화가 필요합니다.')
        if not self.reconciled or not self.observed_at or (self.clock()-utc(self.observed_at)).total_seconds()>30:
            raise CapabilityUnavailable('최신 계좌 대사가 필요합니다.')
        from ..market.bars import session_bounds
        bounds=session_bounds(self.clock())
        from datetime import timedelta
        if not (cancellation and self.multi_strategy) and (not bounds or not bounds[0]<=self.clock()<bounds[1]-timedelta(hours=1)):
            raise CapabilityUnavailable('소수점 주문 접수 시간이 아닙니다.')
        if not for_exit and self.repo.get_control('manual_halt',False) is True:
            raise CapabilityUnavailable('사용자 거래 중단 상태입니다.')
        if not for_exit and self.entry_blockers:
            raise CapabilityUnavailable('조건주문 확인이 신규 매수를 허용하지 않습니다: '+', '.join(self.entry_blockers))

    def _check_dashboard_buy_gate(self,symbol):
        from .cd_gate import maintenance_blocked, MAINTENANCE_MESSAGE
        if maintenance_blocked():
            raise CapabilityUnavailable(MAINTENANCE_MESSAGE)
        gate=self.repo.get_control('trade_control_state')
        if not gate: return
        if not gate.get('running') or gate.get('draining'):
            raise CapabilityUnavailable('대시보드에서 신규 매수가 중단되어 있습니다.')
        for row in self.repo.pending_dashboard_commands(self.clock()):
            if (row.get('kind')=='dashboard_command' and row.get('status')=='pending'
                    and row.get('run_id')==gate['run_id'] and row.get('account_seq')==gate.get('account_seq')
                    and (row.get('action')=='stop_all' or (row.get('action')=='sell_symbol' and row.get('symbol')==symbol))):
                try: valid=0<=(self.clock()-utc(row['requested_at'])).total_seconds()<=60
                except (ValueError,KeyError,TypeError): valid=False
                if valid: raise CapabilityUnavailable('종료·매도 요청이 먼저 도착하여 신규 매수를 차단했습니다.')

    async def submit_order(self,request,*,buy_cap,eligibility_verified=False,external_position=False,before_submit=None):
        async with self.lock:
            previous=self.orders.get(request.client_order_id)
            if previous:
                if previous['request']!=request.payload(): raise ValueError('주문 ID 재사용 충돌')
                return dict(previous)
            self._require_write(for_exit=request.side=='SELL')
            if request.side=='BUY':
                if eligibility_verified is not True: raise CapabilityUnavailable('계좌별 소수점 거래 자격 확인이 필요합니다.')
                self.verify_eligibility(request.symbol)
                from ..session_window import permits_new_entry
                if not permits_new_entry(self.clock(),min_entry_to_exit_minutes=self.min_entry_to_exit_minutes): raise CapabilityUnavailable('청산 전 신규 매수 금지 구간입니다.')
                self._check_dashboard_buy_gate(request.symbol)
                if not self.multi_strategy and any(i['request']['side']=='BUY' for i in self.orders.values()): raise CapabilityUnavailable('초기 검증의 추가 매수는 금지됩니다. 새 ID로 재시도하지 마세요.')
                exposed=set(self.positions)|{i['request']['symbol'] for i in self.orders.values() if i['request']['side']=='BUY' and i['status'] not in TERMINAL}
                if ((not self.multi_strategy and request.symbol in self.positions)
                        or (request.symbol not in exposed and len(exposed)>=(self.max_positions if self.multi_strategy else 5))):
                    raise CapabilityUnavailable('기존 보유 종목 또는 노출 한도')
                if request.amount>decimal(buy_cap,positive=True) or request.amount>self.cash:
                    raise CapabilityUnavailable('소액 검증 한도 또는 달러 현금 부족')
            else:
                if not self.multi_strategy and sum(i['request']['side']=='SELL' and i['request']['symbol']==request.symbol for i in self.orders.values())>=3:
                    raise CapabilityUnavailable('매도 시도 3회 한도: 토스 앱에서 잔량을 확인하세요.')
                if self.position_currencies.get(request.symbol)!='USD':
                    raise CapabilityUnavailable('현재 수동 시장가 매도는 미국 주식만 지원합니다.')
                owned=self.owned_quantities().get(request.symbol,Decimal(0))
                if external_position:
                    if owned: raise CapabilityUnavailable('전략 보유와 외부 보유를 혼합 매도할 수 없습니다.')
                    disposed=sum((decimal(i.get('filled_quantity','0')) for i in self.orders.values() if i.get('ownership')=='external' and i['request']['symbol']==request.symbol),Decimal(0))
                    owned=decimal((self.state['baseline'] or {}).get(request.symbol,'0'))-disposed
                reserved=sum((decimal(i['request']['quantity'])-decimal(i.get('filled_quantity','0'))
                    for i in self.orders.values() if i['request']['side']=='SELL' and i['request']['symbol']==request.symbol and i['status'] not in TERMINAL),Decimal(0))
                available=await self.market._get('/api/v1/sellable-quantity',params={'symbol':request.symbol},account=True)
                if request.quantity>min(owned-reserved,decimal(available['sellableQuantity'],nonnegative=True)):
                    raise CapabilityUnavailable('전략 보유 또는 실제 매도 가능 수량 초과')
            token=await self.market.access_token(); await self.market.limiter.wait()
            self._require_write(for_exit=request.side=='SELL')
            if before_submit is not None: before_submit()
            if request.side=='BUY':
                if not permits_new_entry(self.clock(),min_entry_to_exit_minutes=self.min_entry_to_exit_minutes): raise CapabilityUnavailable('신규 매수 마감 시각을 지났습니다.')
                self._check_dashboard_buy_gate(request.symbol)
                self.verify_eligibility(request.symbol)
            item={'request':request.payload(),'status':'SUBMITTING','order_id':None,
                'ownership':'external' if external_position else 'managed',
                'created_at':self.clock().isoformat(),'filled_quantity':'0','filled_amount':'0','commission':None,'tax':None}
            self.orders[request.client_order_id]=item
            self._save()
            self.reconciled=False
            if request.side=='BUY':
                try:
                    if not permits_new_entry(self.clock(),min_entry_to_exit_minutes=self.min_entry_to_exit_minutes):
                        raise CapabilityUnavailable('마감 시각 경과')
                    self._check_dashboard_buy_gate(request.symbol)
                    self.verify_eligibility(request.symbol)
                    if before_submit is not None: before_submit()
                except CapabilityUnavailable:
                    item.update(status='CANCELED',local_cancel_before_submit=True)
                    self._save(); return dict(item)
            try:
                response=await self.market.client.post(BASE_URL+'/api/v1/orders',json=request.payload(),
                    headers={'Authorization':'Bearer '+token,'X-Tossinvest-Account':str(self.market.account_seq)})
                # 불명확한 응답을 거절로 추측하지 않는다.
                if response.status_code in {400,401,403,404,422,429}:
                    item.update(status='REJECTED',http_status=response.status_code,
                                rejected_at=self.clock().isoformat(),rejection=capture_rejection_details(response))
                    self._remember_eligibility_rejection(item)
                else:
                    response.raise_for_status(); result=response.json()['result']
                    if (result.get('clientOrderId')!=request.client_order_id or not isinstance(result.get('orderId'),str)
                            or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',result['orderId'])): raise ValueError('접수 응답 오류')
                    item.update(status='PENDING',order_id=result['orderId'])
                self._save(); return dict(item)
            except BaseException:
                item['status']='UNKNOWN'; self._block('unknown_order')
                if not self.failed: self._save()
                raise

    async def cancel_order(self,cid):
        async with self.lock:
            item=self.orders[cid]
            if item['status'] in TERMINAL or item.get('cancel_requested'): return dict(item)
            self._require_write(for_exit=True,cancellation=True)
            if not item.get('order_id'): raise CapabilityUnavailable('접수 ID 없는 주문은 자동 취소하지 않습니다.')
            token=await self.market.access_token(); await self.market.limiter.wait()
            self._require_write(for_exit=True,cancellation=True)
            item['cancel_requested']=True
            self._record_cancel_issue(item,'unknown_cancel')
            self._save(); self.reconciled=False
            try:
                response=await self.market.client.post(BASE_URL+'/api/v1/orders/'+item['order_id']+'/cancel',json={},
                    headers={'Authorization':'Bearer '+token,'X-Tossinvest-Account':str(self.market.account_seq)})
                response.raise_for_status(); cancel_id=response.json()['result']['orderId']
                if (not isinstance(cancel_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',cancel_id)
                        or cancel_id in {row.get('order_id') for row in self.orders.values()}):
                    raise ValueError('취소 응답 오류: 원주문과 다른 새 작업 식별자가 필요합니다.')
                item.pop('cancel_issue',None)
                item['cancel_issues']=[]
                item.update(status='PENDING_CANCEL',cancel_id=cancel_id); self._save(); return dict(item)
            except BaseException:
                self._block('unknown_cancel')
                if not self.failed: self._save()
                raise
