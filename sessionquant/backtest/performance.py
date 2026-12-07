from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import math

from ..models import OrderStatus
from ..portfolio.capital import CapitalLedger
from .capital_flows import maximum_drawdown


def summarize(manager, equity_curve: list[dict], initial_cash: float) -> dict:
    trades = manager.closed_trades
    pnl = [float(t.get("net_pnl", t.get("pnl", 0))) for t in trades]
    profit = sum(max(v, 0) for v in pnl)
    loss = -sum(min(v, 0) for v in pnl)
    ledger = getattr(manager, 'capital_ledger', None) or CapitalLedger(Decimal(str(initial_cash)))
    day_start = getattr(manager, 'capital_day_start_equity', Decimal(str(manager.account.day_start_equity)))
    capital = ledger.summary(Decimal(str(manager.account.equity)), day_start)
    mdd = maximum_drawdown(equity_curve, initial_cash, has_flows=bool(capital['capital_revision']),
                          final_index=capital['return_index'])
    streak = max_streak = 0
    for value in pnl:
        streak = streak + 1 if value < 0 else 0
        max_streak = max(max_streak, streak)
    orders = list(manager.orders.values())
    buys = [order for order in orders if order.side == "buy"]
    no_fill = sum(o.filled_qty == 0 for o in buys)
    entries = [f for f in manager.fills if f.side == "buy"]
    slippages = []
    for fill in entries:
        order = manager.orders[fill.client_id]
        # 지정가는 상한이며 거래 직전 도착 호가가 아니다. 지정가와 체결가의 차이를 슬리피지라고 부르지 않는다.
        if hasattr(manager, "fill_slippage_bps"):
            slippages.extend(manager.fill_slippage_bps)
            break
    return {
        "trades": len(pnl), "net_pnl": round(float(capital['net_pnl']), 6),
        "closed_net_pnl": round(sum(pnl), 6),
        "return_pct": round(float(capital['total_return'] * 100), 6),
        'initial_capital': float(capital['initial_capital']),
        'net_contributions': float(capital['net_contributions']),
        'return_index': float(capital['return_index']),
        'return_basis': 'time_weighted_after_external_flows',
        'drawdown_basis': 'flow_neutral_return_index',
        "win_rate": sum(p > 0 for p in pnl) / len(pnl) if pnl else 0.0,
        "profit_factor": round(profit / loss, 6) if loss else None,
        "profit_factor_note": "no losing trades / undefined" if not loss else "net closed trades",
        "max_drawdown_pct": round(float(mdd * 100), 6),
        "avg_trade_pnl": round(sum(pnl) / len(pnl), 6) if pnl else 0.0,
        "max_consecutive_losses": max_streak,
        "unfilled_order_rate": no_fill / len(buys) if buys else 0.0,
        "partial_order_rate": sum(0 < o.filled_qty < o.qty for o in buys) / len(buys) if buys else 0.0,
        "slippage_bps": manager.settings.slippage_bps,
        "slippage_note": "configured adverse execution assumption, not measured live slippage",
        "final_equity": round(manager.account.equity, 6),
        "cash": round(manager.account.cash, 6),
        "fees": round(sum(f.fee for f in manager.fills), 6),
        "buy_orders": len(buys), "fills": len(manager.fills),
        "open_positions": len(manager.account.positions),
        "open_orders": sum(o.status in (OrderStatus.PENDING, OrderStatus.OPEN, OrderStatus.PARTIAL, OrderStatus.UNKNOWN) for o in orders),
        # 입출금 후 최초 원금만으로 완료 거래 손익을 나누면 비교 지표가 왜곡된다.
        "capital_efficiency": round(sum(pnl) / initial_cash, 6) if not capital['capital_revision'] else None,
        'capital_efficiency_note': 'closed pnl / initial capital; undefined when external cash flows exist',
    }


def validate_report(report: dict) -> None:
    def check(value):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("nonfinite report value")
        if isinstance(value, dict):
            for item in value.values(): check(item)
        elif isinstance(value, list):
            for item in value: check(item)
    check(report)
