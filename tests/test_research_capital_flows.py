"""입출금 기록의 재생·누락 검출과 커서 복구를 외부 호출 없이 확인한다."""
from copy import deepcopy
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from sessionquant.database.repository import Repository
from sessionquant.market.universe import UniverseStore
from sessionquant.portfolio.models import serialize
from sessionquant.research import journal
from sessionquant.research.bundle import events, export_recording
from sessionquant.research.capital import CapitalRecording
from sessionquant.research.quality import quality_report
from sessionquant.research.replay import replay_recording
from sessionquant.session_engine import SessionEngine


@pytest.fixture
def capital_recording(tmp_path, monkeypatch):
    start = datetime(2026, 11, 13, 17, tzinfo=timezone.utc)
    current = [start]
    monkeypatch.setattr(journal, 'clock', lambda: current[0])
    repo = Repository(tmp_path/'source.db', backend='sqlite')
    universe = UniverseStore()
    universe.refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=start-timedelta(days=1))
    engine = SessionEngine(repo, universe, synthetic=True, record_inputs=True)
    journal.start(repo, engine, source='fixture')
    repo.record('universe_history', universe.snapshots[0])
    engine.tick(start)
    for number, amount in enumerate(('900.00', '-400.00'), 1):
        current[0] = start+timedelta(minutes=number)
        receipt = engine.broker.apply_capital_flow('fund-'+str(number), amount, current[0])
        with repo.transaction():
            repo.record('capital_flows', {'id': receipt['event_id'], **serialize(receipt),
                                         'account_seq': 987654321, 'mode': 'paper'})
            engine.tick(current[0])
    journal.stop(repo)
    bundle = tmp_path/'bundle'
    export_recording(repo, bundle)
    yield SimpleNamespace(repo=repo, engine=engine, bundle=bundle, current=current)
    repo.close()


def test_full_recording_replays_funding_without_profit_and_resume_is_idempotent(capital_recording, tmp_path):
    source = capital_recording
    db = tmp_path/'replayed.db'
    result = replay_recording(source.bundle, db)
    assert Decimal(result['state']['equity']) == Decimal('600')
    assert Decimal(result['state']['net_contributions']) == Decimal('600')
    assert Decimal(result['state']['net_pnl']) == 0
    assert Decimal(result['state']['total_return']) == 0
    assert result['state']['capital_revision'] == 2
    resumed = replay_recording(source.bundle, db, resume=True)
    assert resumed['state'] == result['state']
    assert resumed['frames_this_execution'] == 0
    assert resumed['live_order_writes'] == resumed['llm_api_calls'] == 0
    with closing(Repository(db, backend='sqlite')) as replayed:
        assert len(replayed.all('capital_flows')) == 2


def test_export_masks_account_and_keeps_original_capital_audit(capital_recording):
    source = capital_recording
    copied = [row for row in events(source.bundle/'events.jsonl') if row['kind'] == 'capital_flows']
    assert len(copied) == 2
    assert all(row['available_at'] == row['data']['occurred_at'] for row in copied)
    assert all('account_seq' not in row['data'] for row in copied)
    assert len(source.repo.all('capital_flows')) == 2
    quality = quality_report(source.bundle/'events.jsonl')
    assert quality['capital_flow_count'] == 2
    assert 'capital_flow_recording_incomplete' not in quality['blocking_reasons']


def test_missing_flow_is_rejected_before_replay_database_is_created(capital_recording, tmp_path):
    source = capital_recording
    # 보관 자료의 누락을 흉내 내며 원본 금융 원장의 행은 그대로 둔다.
    source.repo.db.execute("DELETE FROM research_events WHERE json_extract(payload,'$.kind')='capital_flows'")
    source.repo.db.commit()
    bundle, db = tmp_path/'missing', tmp_path/'must-not-exist.db'
    export_recording(source.repo, bundle)
    assert len(source.repo.all('capital_flows')) == 2
    assert 'capital_flow_recording_incomplete' in quality_report(bundle/'events.jsonl')['blocking_reasons']
    with pytest.raises(ValueError, match='입출금'):
        replay_recording(bundle, db)
    assert not db.exists()


def test_middle_recording_after_funding_requires_initial_history(capital_recording, tmp_path):
    source = capital_recording
    source.current[0] += timedelta(minutes=1)
    journal.start(source.repo, source.engine, source='fixture')
    run_id = source.repo.get_control(journal.CONTROL)['run_id']
    source.repo.record('universe_history', source.engine.universe.snapshots[0])
    source.engine.tick(source.current[0])
    journal.stop(source.repo)
    bundle, db = tmp_path/'middle', tmp_path/'middle-replay.db'
    export_recording(source.repo, bundle, run_id=run_id)
    with pytest.raises(ValueError, match='입출금 이전'):
        replay_recording(bundle, db)
    assert not db.exists()


def test_flat_prior_profit_then_deposit_cannot_reset_the_replay_basis(tmp_path, monkeypatch):
    now = datetime(2026, 11, 13, 17, tzinfo=timezone.utc)
    current = [now]
    monkeypatch.setattr(journal, 'clock', lambda: current[0])
    with closing(Repository(tmp_path/'profitable-source.db', backend='sqlite')) as repo:
        universe = UniverseStore()
        universe.refresh(['AAPL'], source='SYNTHETIC_FIXTURE', observed_at=now-timedelta(days=1))
        engine = SessionEngine(repo, universe, synthetic=True, record_inputs=True)
        # 기록을 켜기 전 완료된 거래의 손익만 남은 장부를 재현한다.
        engine.broker.cash = Decimal('110.00')
        engine.broker.realized_pnl = Decimal('10.00')
        journal.start(repo, engine, source='fixture')
        repo.record('universe_history', universe.snapshots[0])
        engine.tick(now)
        current[0] += timedelta(minutes=1)
        receipt = engine.broker.apply_capital_flow('later-deposit', '900.00', current[0])
        repo.record('capital_flows', {'id': 'later-deposit', **serialize(receipt), 'mode': 'paper'})
        engine.tick(current[0])
        journal.stop(repo)
        assert engine.broker.equity == Decimal('1010.00')
        assert engine.broker.capital_summary()['net_pnl'] == Decimal('10.00')
        bundle = tmp_path/'profitable-middle'
        export_recording(repo, bundle)
    start = next(row for row in events(bundle/'events.jsonl') if row['kind'] == 'recording_start')
    assert {key: Decimal(value) for key, value in start['data']['opening_account'].items()} == {
        'cash': Decimal('110.00'), 'equity': Decimal('110.00'), 'initial_capital': Decimal('100.00')}
    assert 'capital_flow_recording_incomplete' in quality_report(bundle/'events.jsonl')['blocking_reasons']
    db = tmp_path/'wrong-basis.db'
    with pytest.raises(ValueError, match='과거 손익'):
        replay_recording(bundle, db)
    assert not db.exists()


@pytest.mark.parametrize('change', ['missing_cash', 'bool_cash', 'nan_equity', 'negative_cash',
                                  'zero_initial', 'different_initial', 'flat_mismatch', 'not_mapping'])
def test_new_opening_account_evidence_is_validated(change):
    opening = {'cash': '100.00', 'equity': '100.00', 'initial_capital': '100.00'}
    if change == 'missing_cash':opening.pop('cash')
    if change == 'bool_cash':opening['cash'] = True
    if change == 'nan_equity':opening['equity'] = 'NaN'
    if change == 'negative_cash':opening['cash'] = '-1'
    if change == 'zero_initial':opening['initial_capital'] = '0'
    if change == 'different_initial':opening['initial_capital'] = '200.00'
    if change == 'flat_mismatch':opening['equity'] = '101.00'
    if change == 'not_mapping':opening = None
    with pytest.raises(ValueError):
        CapitalRecording().observe({'kind': 'recording_start', 'run_id': 'invalid', 'data': {
            'capital_accounting_version': 1, 'capital_revision': 0, 'initial_flat': True,
            'settings': {'initial_cash': '100.00'}, 'opening_account': opening}})


def test_restart_boundary_keeps_funding_history_when_all_runs_are_exported(capital_recording, tmp_path):
    source = capital_recording
    source.current[0] += timedelta(minutes=1)
    journal.start(source.repo, source.engine, source='fixture')
    source.engine.tick(source.current[0])
    journal.stop(source.repo)
    bundle = tmp_path/'all-runs'
    export_recording(source.repo, bundle)
    result = replay_recording(bundle, tmp_path/'all-replayed.db')
    assert Decimal(result['state']['equity']) == Decimal('600')
    assert result['state']['capital_revision'] == 2


def test_last_funding_without_another_market_tick_is_not_lost(capital_recording, tmp_path):
    source = capital_recording
    source.current[0] += timedelta(minutes=1)
    journal.start(source.repo, source.engine, source='fixture')
    receipt = source.engine.broker.apply_capital_flow('tail', '-100.00', source.current[0])
    source.repo.record('capital_flows', {'id': 'tail', **serialize(receipt), 'mode': 'paper'})
    journal.stop(source.repo)
    bundle = tmp_path/'tail'
    export_recording(source.repo, bundle)
    db = tmp_path/'tail-replayed.db'
    result = replay_recording(bundle, db)
    assert Decimal(result['state']['equity']) == Decimal('500')
    assert result['state']['capital_revision'] == 3
    assert replay_recording(bundle, db, resume=True)['state'] == result['state']


def test_financial_capital_audit_is_not_a_retention_target():
    from sessionquant.database.retention import RetentionPolicy, retention_rules
    for intraday in (False, True):
        assert 'capital_flows' not in {kind for kind, _, _ in retention_rules(
            RetentionPolicy(enabled=True, intraday_auxiliary=intraday))}


def test_diagnostic_budget_never_limits_original_capital_audit(tmp_path, monkeypatch):
    now = datetime(2026, 11, 13, 17, tzinfo=timezone.utc)
    monkeypatch.setattr(journal, 'clock', lambda: now)
    with closing(Repository(tmp_path/'bounded.db', backend='sqlite')) as repo:
        engine = SessionEngine(repo, UniverseStore(), synthetic=True, record_inputs=True,
            auxiliary_storage={'mode': 'bounded_diagnostics', 'daily_records': 1,
                               'daily_bytes': 1024, 'max_record_bytes': 512})
        journal.start(repo, engine, source='fixture')
        receipt = engine.broker.apply_capital_flow('never-prune', '900.00', now)
        repo.record('capital_flows', {'id': 'never-prune', **serialize(receipt), 'mode': 'paper'})
        assert repo.get_record('capital_flows', 'never-prune')['amount'] == '900.00'
        assert not any(row['kind'] == 'capital_flows' for row in repo.all('research_events'))


def test_replay_failure_between_flow_and_cursor_does_not_commit_twice(capital_recording, tmp_path, monkeypatch):
    db = tmp_path/'interrupted.db'
    original = Repository.set_control
    failed = [False]

    def interrupt(repo, name, value):
        if (repo.path == db and name == 'recording_cursor' and not failed[0]
                and repo.get_record('capital_flows', 'fund-1')):
            failed[0] = True
            raise RuntimeError('합성 저장 장애')
        return original(repo, name, value)

    monkeypatch.setattr(Repository, 'set_control', interrupt)
    with pytest.raises(RuntimeError, match='합성 저장 장애'):
        replay_recording(capital_recording.bundle, db)
    assert failed[0]
    monkeypatch.setattr(Repository, 'set_control', original)
    result = replay_recording(capital_recording.bundle, db, resume=True)
    assert Decimal(result['state']['equity']) == Decimal('600')
    assert result['state']['capital_revision'] == 2
    assert result['state']['net_pnl'] == '0.00'


@pytest.mark.parametrize('change', ['gap', 'reversed_time', 'fractional_cent', 'bad_revision', 'unknown_version'])
def test_capital_contract_rejects_malformed_or_missing_evidence(change):
    tracker = CapitalRecording()
    tracker.observe({'kind': 'recording_start', 'run_id': 'run',
                     'data': {'capital_accounting_version': 1, 'capital_revision': 0}})
    row = {'kind': 'capital_flows', 'run_id': 'run', 'available_at': '2026-11-13T17:01:00+00:00',
           'data': {'event_id': 'one', 'amount': '900.00', 'occurred_at': '2026-11-13T17:01:00+00:00',
                    'capital_revision': 1}}
    if change == 'gap':row['data']['capital_revision'] = 2
    if change == 'reversed_time':row['data']['occurred_at'] = '2026-11-13T17:00:00+00:00'
    if change == 'fractional_cent':row['data']['amount'] = '1.001'
    if change == 'bad_revision':row['data']['capital_revision'] = True
    if change == 'unknown_version':row['data']['capital_accounting_version'] = 2
    with pytest.raises(ValueError):tracker.observe(row)


def test_same_flow_id_cannot_be_replayed_as_another_capital_change():
    tracker = CapitalRecording()
    tracker.observe({'kind': 'recording_start', 'run_id': 'run',
                     'data': {'capital_accounting_version': 1, 'capital_revision': 0}})
    row = {'kind': 'capital_flows', 'run_id': 'run', 'available_at': '2026-11-13T17:01:00+00:00',
           'data': {'event_id': 'one', 'amount': '900.00', 'occurred_at': '2026-11-13T17:01:00+00:00',
                    'capital_revision': 1}}
    tracker.observe(row)
    duplicate = deepcopy(row)
    duplicate['data']['capital_revision'] = 2
    with pytest.raises(ValueError, match='중복'):tracker.observe(duplicate)


def test_legacy_recording_without_capital_fields_remains_readable():
    tracker = CapitalRecording()
    for kind in ('recording_start', 'engine_batch', 'recording_stop'):
        tracker.observe({'kind': kind, 'run_id': 'legacy', 'data': {}})
    assert tracker.revision == 0
