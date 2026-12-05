"""공개 시장 상세의 제한 조회와 보유 종목·원문 분리를 확인한다."""
from contextlib import closing
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from test_live_public_data import NOW, PRIVATE, public_db
from sessionquant.dashboard import live_public_market_data as market
from sessionquant.database.repository import Repository


@pytest.fixture
def market_db(public_db, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(market, 'datetime', Clock)
    with closing(Repository(public_db, backend='sqlite', initialize=False)) as repo:
        watchlist = repo.get_control('watchlist_dashboard_v1')
        watchlist['items'][0].update(rank=1, market_cap_value='3900000000000000',
            market_cap_usd='3000000000000', currency='KRW', operating=True)
        repo.set_control('watchlist_dashboard_v1', watchlist)
        quality = {'status': 'INCOMPLETE', 'last_closed_at': NOW.isoformat(), 'missing_minutes': 2,
            'conflicting_minutes': 1, 'strategy_conflicting_minutes': 0, 'five_count': 15,
            'fifteen_count': 5, 'five_coverage': .5, 'fifteen_coverage': .25, 'latest_receipt_lag_seconds': 2.5}
        repo.set_control('market_data_quality_v1', {'items': [
            {'symbol': 'AAPL', 'bars': quality, 'observed_at': NOW.isoformat(),
                'strategy_bars': {'status': 'COMPLETE'}, 'quote_at': NOW.isoformat(),
                'blockers': [PRIVATE], 'eligibility': {'account': PRIVATE}},
            {'symbol': 'SECRETHELD', 'bars': quality}]})
        repo.set_control('watchlist_rvol_v1', {'items': [
            {'symbol': 'AAPL', 'status': 'VERIFIED', 'calculation_status': 'CALCULATED',
                'calculated_value': 1.8, 'value': 1.8, 'complete_sessions': 20, 'required_sessions': 20,
                'observed_at': NOW.isoformat(), 'reasons': [PRIVATE], 'evidence': PRIVATE},
            {'symbol': 'SECRETHELD', 'value': 3}]})
        repo.set_control('market_performance_v1', {'latest': {'observed_at': NOW.isoformat(),
            'elapsed_seconds': 2.5, 'process_cpu_seconds': .2, 'phases': [
                {'phase': 'db_query', 'calls': 12, 'seconds': .1, 'max_seconds': .03, 'raw': PRIVATE},
                {'phase': PRIVATE, 'calls': 1}], 'database': [{'table': PRIVATE, 'sql': PRIVATE}]},
            'source_state': {'priority_symbols': ['SECRETHELD']}})
        repo.set_control('market_reference_view_v1', {'items': {'SPY': {'symbol': 'SPY',
            'observed_at': NOW.isoformat(), 'event_at': NOW.isoformat(), 'current_price': '600',
            'previous_close': '595', 'day_return_pct': .84, 'spread_pct': .01,
            'quality_status': 'GOOD', 'capabilities': PRIVATE, 'latest_observations': PRIVATE},
            'SECRETHELD': {'symbol': 'SECRETHELD', 'current_price': '999'}}})
        context = repo.get_control('sessionquant_context')
        context['strategy_lab']['rows'][0]['checks'] = [
            {'key': 'trend', 'passed': True, 'label': PRIVATE},
            {'key': 'correction', 'passed': False}, {'key': 'rebound', 'passed': True}]
        context['strategy_lab']['rows'].append({'symbol': 'SECRETHELD', 'progress': {'stage': 'REBOUND'}})
        repo.set_control('sessionquant_context', context)
        for symbol in ('AAPL', 'SECRETHELD'):
            repo.import_record('candidates', {'symbol': symbol, 'timestamp': NOW.isoformat(),
                'strategy': 'pullback_simple', 'score': 87.2, 'regime': 'BULLISH',
                'blockers': [PRIVATE], 'eligible': True, 'order_intent_id': PRIVATE,
                'indicators': {'account': PRIVATE}}, symbol)
    return public_db


@pytest.mark.parametrize('panel,expected_queries', [
    ('시세·품질', 2), ('거래량 비교', 2), ('감시·집중 종목', 1), ('매수 판단', 2),
    ('시장 참고', 2), ('처리 속도', 1), ('분석 이력', 2)])
def test_market_panels_use_bounded_scalar_reads_and_hide_private_scope(market_db, monkeypatch, panel, expected_queries):
    queries = []
    original = Repository.__init__

    def connect(repo, *args, **kwargs):
        original(repo, *args, **kwargs)
        repo.db.set_trace_callback(queries.append)

    monkeypatch.setattr(Repository, '__init__', connect)
    data = market.load_public_market_data(market_db, panel=panel)
    assert data['status'] == 'READY' and panel in data['loaded'] and data['rows']
    encoded = json.dumps(data)
    assert PRIVATE not in encoded and 'SECRETHELD' not in encoded
    selects = [query for query in queries if query.startswith('SELECT')]
    assert len(selects) == expected_queries
    assert all(('LIMIT 50' in query or 'LIMIT 391' in query) and 'SELECT payload' not in query for query in selects)
    assert not any(query.startswith(('INSERT', 'UPDATE', 'DELETE', 'CREATE')) for query in queries)
    for path in ('$.account', '$.blockers', '$.source_state', '$.latest.database', '$.eligible', '$.order_intent_id'):
        assert path not in ' '.join(selects)


def test_quality_separates_bar_counts_from_coverage_ratios(market_db):
    row = market.load_public_market_data(market_db, panel='시세·품질')['rows'][0]
    assert row['five_count'] == 15 and row['five_coverage'] == .5
    assert row['fifteen_count'] == 5 and row['fifteen_coverage'] == .25
    assert row['conflicting_minutes'] == 1 and row['strategy_conflicting_minutes'] == 0


def test_watchlist_keeps_large_market_caps_and_price_aliases(market_db):
    row = market.load_public_market_data(market_db, panel='감시·집중 종목')['rows'][0]
    assert row['rank'] == 1 and row['operating'] is True and row['focused'] is True
    assert row['market_cap_usd'] == 3_000_000_000_000
    assert row['market_cap_value'] == 3_900_000_000_000_000 and row['currency'] == 'KRW'
    assert row['price'] == 100 and row['price_at'] == NOW.isoformat()


def test_selection_displays_only_current_technical_checks(market_db):
    data = market.load_public_market_data(market_db, panel='매수 판단')
    row = data['rows'][0]
    assert row['current'] is True and row['stage'] == 'REBOUND'
    assert row['trend'] is True and row['correction'] is False and row['rebound'] is True
    with closing(Repository(market_db, backend='sqlite', initialize=False)) as repo:
        state = repo.get_control('watchlist_dashboard_v1')
        state['items'][0]['focus_monitor_until'] = NOW.isoformat()
        repo.set_control('watchlist_dashboard_v1', state)
    stale = market.load_public_market_data(market_db, panel='매수 판단')['rows'][0]
    assert stale['current'] is False and stale['stage'] is None
    assert all(stale[key] is None for key in ('trend', 'correction', 'rebound'))


def test_performance_projects_total_metrics_without_database_details(market_db):
    data = market.load_public_market_data(market_db, panel='처리 속도')
    assert data['metrics'] == {'observed_at': NOW.isoformat(), 'elapsed_seconds': 2.5, 'process_cpu_seconds': .2}
    assert data['rows'] == [{'phase': 'db_query', 'calls': 12, 'seconds': .1, 'max_seconds': .03}]


def test_reference_panel_includes_shared_benchmark_points(market_db):
    data = market.load_public_market_data(market_db, panel='시장 참고')
    assert 'benchmarks' in data['loaded']
    assert data['benchmarks'][0]['symbol'] == 'SPY' and len(data['benchmarks'][0]['points']) == 2


def test_partial_failure_does_not_claim_selected_panel_is_empty(market_db, monkeypatch):
    def fail(repo):
        raise RuntimeError(PRIVATE)

    monkeypatch.setattr(market, '_quality', fail)
    data = market.load_public_market_data(market_db, panel='시세·품질')
    assert data['status'] == 'PARTIAL' and data['loaded'] == ['watchlist']
    assert '시세·품질' not in data['loaded'] and PRIVATE not in json.dumps(data)


def test_mysql_sql_scopes_controls_and_candidate_index(monkeypatch):
    queries = []

    def capture(repo, sql, args):
        queries.append((sql, args))
        return []

    monkeypatch.setattr(market, '_execute', capture)
    repo = SimpleNamespace(backend='mysql', namespace='live-market')
    assert market._references(repo) == [] and market._history(repo) == []
    assert all('namespace=%s' in sql and args[0] == repo.namespace for sql, args in queries)
    assert "JSON_TABLE(c.payload,'$.items.*'" in queries[0][0]
    assert 'FORCE INDEX (ix_namespace_seq)' in queries[1][0]
    assert all('LIMIT 50' in sql for sql, _ in queries)


def test_cache_scopes_include_panel_and_namespace(market_db, monkeypatch):
    import os
    calls = []
    market._snapshot.clear()

    def load(path, *, panel):
        calls.append((panel, os.getenv('SQ_DB_NAMESPACE')))
        return {'loaded': [panel]}

    monkeypatch.setattr(market, 'load_public_market_data', load)
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'one')
    market.read_public_market_data(market_db, panel='시세·품질')
    market.read_public_market_data(market_db, panel='시세·품질')
    market.read_public_market_data(market_db, panel='거래량 비교')
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'two')
    market.read_public_market_data(market_db, panel='시세·품질')
    assert calls == [('시세·품질', 'one'), ('거래량 비교', 'one'), ('시세·품질', 'two')]
    market._snapshot.clear()
