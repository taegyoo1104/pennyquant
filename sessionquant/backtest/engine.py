from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
import json

from ..config.settings import Settings
from ..engine import EventEngine
from ..events import Event
from ..models import Account, jsonable
from ..strategies import STRATEGIES
from .performance import summarize, validate_report
from .capital_flows import CapitalScheduleInfeasible, normalize_flows, flow_document
from .manager import CapitalBacktestManager

NY = ZoneInfo("America/New_York")


def _roll_capital_day(manager, capital, now):
    if not hasattr(manager, 'capital_day_start_equity'):
        manager.capital_day_start_equity = Decimal(str(manager.account.day_start_equity))
    previous = manager._day
    manager.roll_day(now)
    if manager._day != previous:
        capital.start_day(Decimal(str(manager.account.equity)))
        manager.capital_day_start_equity = Decimal(str(manager.account.equity))


def _apply_flow(engine, flow):
    """구형 정수주 연구 장부도 명시적 입출금만 별도로 반영한다."""
    manager = engine.manager
    capital = manager.capital_ledger
    _roll_capital_day(manager, capital, flow['occurred_at'])
    account = manager.account
    manager._refresh_reservations()
    amount = flow['amount']
    equity = Decimal(str(account.equity))
    if amount < 0 and -amount > Decimal(str(account.cash)) - Decimal(str(account.reserved_cash)):
        raise CapitalScheduleInfeasible(flow['event_id'], '입출금 일정의 출금액이 예약금을 제외한 현금을 초과합니다.')
    before = capital.summary(equity, manager.capital_day_start_equity)
    if before['daily_return'] is None:
        raise ValueError('일일 수익률 기준을 확인할 수 없어 입출금 재생을 중단합니다.')
    daily_factor = Decimal(1) + before['daily_return']
    if daily_factor <= 0:
        raise ValueError('누적 일일 손실로 입출금 후 위험 기준을 계산할 수 없습니다.')
    receipt = capital.apply(flow['event_id'], amount, flow['occurred_at'], equity=equity)
    account.cash = float(Decimal(str(account.cash)) + amount)
    account.equity = float(equity + amount)
    # 기존 일일 위험 계산의 비율을 유지한다. 자금 이동으로 손실 중지를 초기화하지 않는다.
    account.day_start_equity = float((equity + amount) / daily_factor)
    point = {'timestamp': flow['occurred_at'].isoformat(), 'equity': account.equity,
             'strategy': engine.strategy_name, 'capital_flow_id': flow['event_id'],
             'return_index': float(receipt['return_index'])}
    engine.equity_curve.append(point)


def run_once(events: list[Event], settings: Settings, strategy: str, *, capital_flows=None) -> tuple[dict, EventEngine]:
    if not events:
        raise ValueError('재생할 이벤트가 없습니다.')
    flows = normalize_flows(capital_flows, starts_at=events[0].available_at, ends_at=events[-1].available_at)
    manager = CapitalBacktestManager(settings, Account(cash=settings.initial_cash,
        equity=settings.initial_cash, day_start_equity=settings.initial_cash))
    engine = EventEngine(settings, strategy, manager=manager)
    capital = manager.capital_ledger
    flow_index = 0
    for event in events:
        while flow_index < len(flows) and flows[flow_index]['occurred_at'] <= event.available_at:
            _apply_flow(engine, flows[flow_index])
            flow_index += 1
        _roll_capital_day(engine.manager, capital, event.available_at)
        start = len(engine.equity_curve)
        engine.process(event)
        account = engine.manager.account
        summary = capital.summary(Decimal(str(account.equity)), engine.manager.capital_day_start_equity)
        for point in engine.equity_curve[start:]:
            point.update(return_index=float(summary['return_index']),
                         net_contributions=float(summary['net_contributions']),
                         net_pnl=float(summary['net_pnl']))
    metrics = summarize(engine.manager, engine.equity_curve, settings.initial_cash)
    metrics.update(signals=engine.signal_count, rejected_signals=engine.rejected_signals)
    return metrics, engine


def _independent_split(events, settings, strategy, flows):
    if not events:
        return None
    try:
        return run_once(events, settings, strategy, capital_flows=flows)[0]
    except CapitalScheduleInfeasible as exc:
        # 전체 기간의 입금은 독립 검증 장부에 이전하지 않는다. 적용할 수 없는
        # 출금을 생략하거나 손익 0으로 대신하지 않고 그 구간의 실패만 명시한다.
        return {'status': 'INFEASIBLE', 'reason': 'CAPITAL_SCHEDULE_INFEASIBLE',
                'event_id': exc.event_id, 'message': str(exc),
                'capital_flows': flow_document(flows)}


def compare(events: list[Event], settings: Settings, *, synthetic: bool = False, label: str = "user supplied", capital_flows=None) -> dict:
    if not events:
        raise ValueError("no events")
    # 뉴욕 거래일 경계에서 시간순으로 분할한다. 매개변수 최적화는 수행하지 않는다.
    dates = sorted({event.available_at.astimezone(NY).date() for event in events})
    split = max(1, int(len(dates) * 0.6))
    train_dates = set(dates[:split])
    validation_dates = set(dates[split:])
    train = [event for event in events if event.available_at.astimezone(NY).date() in train_dates]
    validation = [event for event in events if event.available_at.astimezone(NY).date() in validation_dates]
    flows = normalize_flows(capital_flows, starts_at=events[0].available_at, ends_at=events[-1].available_at)
    train_flows = [flow for flow in flows if train and train[0].available_at <= flow['occurred_at'] <= train[-1].available_at]
    validation_flows = [flow for flow in flows if validation and validation[0].available_at <= flow['occurred_at'] <= validation[-1].available_at]
    split_ids = {flow['event_id'] for flow in train_flows + validation_flows}
    report = {
        "schema_version": 2 if flows else 1, "created_at": datetime.now(timezone.utc).isoformat(), "synthetic": synthetic,
        "source_label": label, "mode": "paper", "initial_cash": settings.initial_cash,
        "period_start": events[0].available_at.isoformat(), "period_end": events[-1].available_at.isoformat(),
        "sessions": len(dates), "event_count": len(events), "settings": asdict(settings),
        "strategies": {}, "equity_curve": [], "trades": [], "split": {
            "method": "first 60% NY sessions / remaining sessions, independent starting capital; no tuning",
            "train_sessions": len(train_dates), "validation_sessions": len(validation_dates),
            'capital_flow_policy': '각 구간은 초기 자금으로 독립 시작하며 그 구간의 첫·마지막 관측 사이 입출금만 적용합니다.',
            'training_capital_flows': flow_document(train_flows),
            'validation_capital_flows': flow_document(validation_flows),
            'full_period_only_flow_ids': [flow['event_id'] for flow in flows if flow['event_id'] not in split_ids]},
        'capital_flows': flow_document(flows),
        "limitations": [
            "Synthetic/demo data cannot establish profitability or live readiness." if synthetic else
            "Input data provenance, survival bias and corporate-action adjustments require independent review.",
            "News is available only after both publication and recorded receipt. Historical receipt provenance is not inferred.",
            "Quotes must follow order creation; displayed size is consumed once per quote. Queue position and depth beyond level 1 are unknown.",
            "Stops are local synthetic limit exits. Gaps, halts and failed liquidity can leave positions open.",
            "Final equity includes open positions marked at bid; no fabricated end-of-period liquidation is inserted.",
            "Fees are illustrative symmetric basis-point costs; broker-specific minimums and regulatory/FX fees require configuration work.",
            '입출금은 순손익에서 제외하며 수익률과 최대 낙폭은 연결 수익 지수로 계산합니다. 입출금 시점의 평가는 직전 수신 가격을 사용합니다.',
        ],
        "live_readiness": {"approved": False, "reason": "4+ weeks of prospective paper observations, adequate trade sample and separate manual approval required"},
    }
    for name in STRATEGIES:
        metrics, engine = run_once(events, settings, name, capital_flows=flows)
        metrics["training"] = _independent_split(train, settings, name, train_flows)
        metrics["validation"] = _independent_split(validation, settings, name, validation_flows)
        report["strategies"][name] = metrics
        report["equity_curve"].extend(engine.equity_curve)
        report["trades"].extend([{**jsonable(trade), "strategy": name} for trade in engine.manager.closed_trades])
    validate_report(report)
    return report


def write_report(report: dict, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    title = "합성 데이터 기능 검증" if report["synthetic"] else "사용자 데이터 전략 비교"
    rows = [f"# PennyQuant {title} 보고서", "", f"기간: {report['period_start']} ~ {report['period_end']}",
            f"세션: {report['sessions']} / 이벤트: {report['event_count']}", "",
            "실제 시장 수익성 검증이나 실거래 승인 결과가 아닙니다." if report["synthetic"] else
            "데이터 출처·기업행동·상장폐지 포함 여부를 별도로 검증해야 합니다.", "",
            "| 전략 | 순입금 USD | 종료 자산 USD | 투자 손익 USD | 시간가중 수익률 | 완료 거래 | 승률 | PF | MDD | 검증구간 손익 USD |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, m in report["strategies"].items():
        pf = f"{m['profit_factor']:.2f}" if m["profit_factor"] is not None else "계산 불가"
        validation = m.get('validation')
        vp = ('입출금 일정 적용 불가' if validation and validation.get('status') == 'INFEASIBLE'
              else f"{validation['net_pnl']:.4f}" if validation else '없음')
        rows.append(f"| {name} | {m.get('net_contributions',report['initial_cash']):.4f} | {m['final_equity']:.4f} | {m['net_pnl']:.4f} | {m['return_pct']:.2f}% | {m['trades']} | {m['win_rate']:.1%} | {pf} | {m['max_drawdown_pct']:.2f}% | {vp} |")
    rows += ["", "각 전략은 같은 이벤트·자본·비용 조건을 사용합니다. 파라미터 최적화는 수행하지 않았습니다.",
             "마지막 자산에는 보유 포지션의 매수호가 평가액이 포함되며, 완료 거래의 손익과 다를 수 있습니다.",
             '순입금에는 최초 자금과 이후 입금·출금이 포함됩니다. 입출금은 수익이나 손실로 계산하지 않습니다.',
             '학습·검증은 각각 초기 자금으로 시작합니다. 두 구간 사이의 입출금은 전체 기간 결과에만 반영되며 JSON의 full_period_only_flow_ids에 명시합니다.',
             '독립 구간의 현금으로 출금 일정을 감당할 수 없으면 해당 구간만 입출금 일정 적용 불가로 표시합니다. 전체 기간의 유효한 성과는 보존하며 출금을 생략하지 않습니다.',
             "거래가 적거나 손실 거래가 없는 경우 PF는 계산 불가로 표시합니다.", "", "## 해석 제한", ""]
    for name, metric in report['strategies'].items():
        for key, label in (('training', '학습'), ('validation', '검증')):
            item = metric.get(key) or {}
            if item.get('status') == 'INFEASIBLE':
                rows.append(f"- {name} {label} 구간 적용 불가 · 일정 {item['event_id']}: {item['message']}")
    rows += [f"- {text}" for text in report["limitations"]]
    rows += ["", "실거래 승인: 보류. 4주 이상의 실시간 모의매매와 충분한 표본, 계정별 API 복구 검증이 필요합니다.", ""]
    path.with_suffix(".md").write_text("\n".join(rows), encoding="utf-8")
