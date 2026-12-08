"""입출금이 재생 성과·낙폭·복구·일일 위험 기준을 왜곡하지 않는지 검증한다."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from sessionquant.backtest.capital_flows import load_flows, maximum_drawdown, normalize_flows
from sessionquant.backtest.engine import _apply_flow, compare, run_once, write_report
from sessionquant.backtest.manager import CapitalBacktestManager
from sessionquant.config.settings import Settings
from sessionquant.database.repository import Repository
from sessionquant.engine import EventEngine
from sessionquant.events import Event
from sessionquant.market.universe import UniverseStore
from sessionquant.models import Account, Quote
from sessionquant.portfolio.broker import PaperBroker
from sessionquant.portfolio.capital import CapitalLedger
from sessionquant.portfolio.models import PortfolioSettings, serialize
from sessionquant.session_backtest import compare_session, summarize
from sessionquant.session_runtime import replay_session

NOW = datetime(2026, 11, 13, 14, 30, tzinfo=timezone.utc)
D = Decimal


def flow(event_id, amount, offset=0):
    return {'event_id': event_id, 'amount': amount, 'occurred_at': NOW + timedelta(minutes=offset)}


def quote(stamp):
    return Quote('AAPL', stamp, stamp, 100., 100.01, 1000, 1000,
                 tradable=True, halted=False, exchange='NASDAQ')


def replay_files(tmp_path):
    universe, tape = tmp_path/'universe.json', tmp_path/'events.jsonl'
    UniverseStore(universe).refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=NOW-timedelta(days=1))
    events = [Event('quote', quote(NOW+timedelta(minutes=i))) for i in range(3)]
    tape.write_text(''.join(json.dumps(event.to_dict())+'\n' for event in events))
    return universe, tape


def snapshot(broker):
    return serialize(broker.get_account())


def result(broker, curve):
    return {'state': broker.to_state(), 'fills': [], 'orders': [], 'curve': curve, 'regimes': []}


def test_session_report_profit_then_deposit_then_loss_uses_linked_returns():
    broker = PaperBroker()
    broker.roll_session(NOW)
    curve = [snapshot(broker)]
    broker.cash = D('110')
    curve.append(snapshot(broker))
    broker.apply_capital_flow('add', D('900'), NOW+timedelta(minutes=1))
    curve.append(snapshot(broker))
    broker.cash = D('909')
    curve.append(snapshot(broker))
    broker.apply_capital_flow('remove', D('-400'), NOW+timedelta(minutes=2))
    curve.append(snapshot(broker))
    metrics = summarize(result(broker, curve), broker.settings)
    assert D(metrics['net_contributions']) == D('600')
    assert D(metrics['final_equity']) == D('509')
    assert D(metrics['net_pnl']) == D('-91')
    assert metrics['return_pct'] == pytest.approx(-1)
    assert metrics['max_drawdown_pct'] == pytest.approx(10)
    assert metrics['return_basis'] == 'time_weighted_after_external_flows'


def test_full_withdrawal_and_refunding_is_not_a_drawdown():
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('110')
    curve = [snapshot(broker)]
    broker.apply_capital_flow('withdraw-all', '-110', NOW)
    curve.append(snapshot(broker))
    broker.apply_capital_flow('refund', '1000', NOW+timedelta(minutes=1))
    curve.append(snapshot(broker))
    metrics = summarize(result(broker, curve), broker.settings)
    assert metrics['return_pct'] == pytest.approx(10)
    assert metrics['max_drawdown_pct'] == 0
    assert D(metrics['net_pnl']) == D('10')


def test_session_replay_flow_schedule_persists_and_resume_is_idempotent(tmp_path):
    universe, tape = replay_files(tmp_path)
    schedule = [flow('deposit', '900'), flow('withdraw', '-200', 1)]
    db = tmp_path/'replay.db'
    first = replay_session(tape, db, universe, synthetic=True, backend='sqlite', capital_flows=schedule)
    metrics = summarize(first, PortfolioSettings())
    assert D(first['state']['cash']) == 800
    assert first['orders'] == []
    assert metrics['return_pct'] == 0 and metrics['max_drawdown_pct'] == 0
    assert D(metrics['net_pnl']) == 0 and D(metrics['net_contributions']) == 800
    second = replay_session(tape, db, universe, synthetic=True, backend='sqlite', resume=True, capital_flows=schedule)
    assert second['state'] == first['state']
    assert second['curve'] == first['curve']
    changed = [flow('deposit', '899'), schedule[1]]
    with pytest.raises(ValueError, match='실행 자료'):
        replay_session(tape, db, universe, synthetic=True, backend='sqlite', resume=True, capital_flows=changed)


def test_flow_and_market_cursor_roll_back_together_then_resume(tmp_path, monkeypatch):
    universe, tape = replay_files(tmp_path)
    db = tmp_path/'failed.db'
    schedule = [flow('deposit', '900', 1)]
    original = Repository.save_state

    def fail_after_flow(self, state):
        if state['broker'].get('capital_revision'):
            raise RuntimeError('입출금 이후 체크포인트 저장 실패')
        return original(self, state)

    monkeypatch.setattr(Repository, 'save_state', fail_after_flow)
    with pytest.raises(RuntimeError, match='체크포인트'):
        replay_session(tape, db, universe, synthetic=True, backend='sqlite', capital_flows=schedule)
    repo = Repository(db, backend='sqlite')
    try:
        assert repo.load_state()['broker']['cash'] == '100'
        assert not any(row.get('capital_flow_id') for row in repo.all('account_snapshots'))
        assert repo.get_control('replay_capital_flow_cursor', 0) == 0
    finally:
        repo.close()
    monkeypatch.setattr(Repository, 'save_state', original)
    resumed = replay_session(tape, db, universe, synthetic=True, backend='sqlite', resume=True, capital_flows=schedule)
    assert D(resumed['state']['cash']) == 1000
    assert resumed['state']['capital']['capital_revision'] == 1
    assert len([row for row in resumed['curve'] if row.get('capital_flow_id')]) == 1


def test_legacy_replay_deposit_and_withdraw_do_not_create_profit_or_loss():
    events = [Event('quote', quote(NOW+timedelta(minutes=i))) for i in range(3)]
    metrics, engine = run_once(events, Settings(initial_cash=100), 'pullback',
        capital_flows=[flow('deposit', '900'), flow('withdraw', '-500', 1)])
    assert metrics['final_equity'] == 500
    assert metrics['net_pnl'] == 0
    assert metrics['return_pct'] == 0 and metrics['max_drawdown_pct'] == 0
    assert metrics['capital_efficiency'] is None
    assert engine.manager.account.day_start_equity == 500


def test_legacy_flow_preserves_daily_loss_fraction_and_existing_halt():
    engine = EventEngine(Settings(initial_cash=100), 'pullback')
    manager = engine.manager
    manager.capital_ledger = CapitalLedger(100)
    manager.roll_day(NOW)
    manager.capital_ledger.start_day(100)
    manager.account.cash = manager.account.equity = 97
    manager.halt_reasons.add('daily_loss')
    _apply_flow(engine, flow('deposit', D('900')))
    assert manager.account.equity / manager.account.day_start_equity == pytest.approx(.97)
    assert 'daily_loss' in manager.halt_reasons
    summary = manager.capital_ledger.summary(manager.account.equity, manager.account.day_start_equity)
    assert summary['daily_return'] == D('-.03')


def test_legacy_daily_loss_alert_uses_actual_flow_neutral_dollar_profit():
    settings = Settings(initial_cash=100)
    manager = CapitalBacktestManager(settings, Account(cash=100, equity=100, day_start_equity=100))
    engine = EventEngine(settings, 'pullback', manager=manager)
    manager.roll_day(NOW)
    manager.account.cash = manager.account.equity = 99
    _apply_flow(engine, flow('deposit', D('900')))
    manager.account.cash = 980
    manager.mark_to_market({})
    alert = next(row for row in manager.alerts if row['code'] == 'daily_loss')
    assert alert['day_pnl'] == -20
    assert alert['day_start_equity'] == 100
    assert alert['risk_reference_equity'] == pytest.approx(999/.99)
    assert alert['details']['drawdown_pct'] == pytest.approx(1-.99*980/999)


def test_legacy_withdrawal_cannot_spend_order_reserved_cash(monkeypatch):
    engine = EventEngine(Settings(initial_cash=100), 'pullback')
    engine.manager.capital_ledger = CapitalLedger(100)
    engine.manager.account.reserved_cash = 80
    monkeypatch.setattr(engine.manager, '_refresh_reservations', lambda: None)
    with pytest.raises(ValueError, match='예약금'):
        _apply_flow(engine, flow('withdraw', D('-21')))
    assert engine.manager.account.cash == 100
    assert engine.manager.capital_ledger.capital_revision == 0


@pytest.mark.parametrize('schedule', [
    [flow('a', '1.001')], [flow('a', '0')], [flow('a', 'NaN')], [flow('a', True)],
    [flow('a', '1'), flow('a', '2')], [flow('a', '1', 1), flow('b', '1', 0)],
    [flow('a', '1', -1)], [flow('a', '1', 3)],
    [{'event_id':'a','amount':'1','occurred_at':'2026-11-13T14:30'}],
])
def test_invalid_schedule_is_rejected_without_running(schedule):
    with pytest.raises(ValueError):
        normalize_flows(schedule, starts_at=NOW, ends_at=NOW+timedelta(minutes=2))


def test_load_schedule_keeps_cents_exact_and_rejects_missing_adjusted_curve(tmp_path):
    path = tmp_path/'flows.json'
    path.write_text('[{"event_id":"a","amount":900.01,"occurred_at":"2026-11-13T14:30:00Z"}]')
    assert load_flows(path)[0]['amount'] == D('900.01')
    with pytest.raises(ValueError, match='수익 지수'):
        maximum_drawdown([{'equity':1000}], 100, has_flows=True)


def test_no_flow_report_preserves_original_return_and_drawdown():
    broker = PaperBroker()
    broker.roll_session(NOW)
    broker.cash = D('105')
    metrics = summarize(result(broker, [{'equity':'100'},{'equity':'110'},{'equity':'105'}]), broker.settings)
    assert metrics['return_pct'] == 5
    assert metrics['max_drawdown_pct'] == pytest.approx(100*5/110)
    assert D(metrics['net_pnl']) == 5


def test_replay_rejects_flow_cursor_that_disagrees_with_saved_ledger(tmp_path):
    universe, tape = replay_files(tmp_path)
    schedule, db = [flow('deposit', '900', 1)], tmp_path/'replay.db'
    replay_session(tape, db, universe, synthetic=True, backend='sqlite', capital_flows=schedule)
    repo = Repository(db, backend='sqlite')
    try:
        repo.set_control('replay_capital_flow_cursor', 0)
    finally:
        repo.close()
    with pytest.raises(ValueError, match='커서가 일치'):
        replay_session(tape, db, universe, synthetic=True, backend='sqlite', resume=True, capital_flows=schedule)


def test_independent_legacy_splits_expose_between_period_flow_in_report():
    events = [Event('quote', quote(NOW)), Event('quote', quote(NOW+timedelta(days=3)))]
    schedule = [{'event_id':'weekend-deposit', 'amount':'900', 'occurred_at':NOW+timedelta(days=1)}]
    report = compare(events, Settings(initial_cash=100), synthetic=True, capital_flows=schedule)
    assert report['split']['full_period_only_flow_ids'] == ['weekend-deposit']
    assert report['split']['training_capital_flows'] == []
    assert report['split']['validation_capital_flows'] == []
    for item in report['strategies'].values():
        assert item['final_equity'] == 1000
        assert item['training']['final_equity'] == 100
        assert item['validation']['final_equity'] == 100
        assert item['return_pct'] == 0


def test_infeasible_independent_split_preserves_valid_full_period_report(tmp_path):
    end = NOW+timedelta(days=3)
    events = [Event('quote', quote(NOW)), Event('quote', quote(end))]
    schedule = [flow('deposit', '900'), {'event_id':'withdraw', 'amount':'-500', 'occurred_at':end}]
    report = compare(events, Settings(initial_cash=100), synthetic=True, capital_flows=schedule)
    for item in report['strategies'].values():
        assert item['final_equity'] == 500
        assert item['net_pnl'] == 0 and item['return_pct'] == 0
        assert item['training']['final_equity'] == 1000
        validation = item['validation']
        assert validation['status'] == 'INFEASIBLE'
        assert validation['reason'] == 'CAPITAL_SCHEDULE_INFEASIBLE'
        assert validation['event_id'] == 'withdraw'
        assert validation['capital_flows'][0]['amount'] == '-500'
        assert 'net_pnl' not in validation and 'trades' not in validation
    path = tmp_path/'split-report.json'
    write_report(report, path)
    assert '입출금 일정 적용 불가' in path.with_suffix('.md').read_text()


def test_session_comparison_uses_same_flow_schedule_in_every_variant(tmp_path):
    universe, tape = replay_files(tmp_path)
    report = tmp_path/'report.json'
    payload = compare_session(tape, universe, report, synthetic=True, capital_flows=[flow('deposit', '900', 1)])
    assert payload['report_version'] == 3
    assert payload['capital_flows'][0]['amount'] == '900'
    for item in payload['results'].values():
        assert D(item['final_equity']) == 1000
        assert D(item['net_contributions']) == 1000
        assert D(item['net_pnl']) == 0
        assert item['return_pct'] == 0 and item['max_drawdown_pct'] == 0
    assert '시간가중수익률' in report.with_suffix('.md').read_text()


def test_replay_cli_loads_explicit_flow_file(tmp_path, capsys):
    from sessionquant.cli import main
    universe, tape = replay_files(tmp_path)
    schedule = tmp_path/'flows.json'
    schedule.write_text(json.dumps(serialize([flow('deposit', '900', 1)])))
    assert main(['replay','--input',str(tape),'--universe',str(universe),
                 '--db',str(tmp_path/'cli.db'),'--capital-flows',str(schedule)]) == 0
    assert json.loads(capsys.readouterr().out)['equity'] == '1000'
