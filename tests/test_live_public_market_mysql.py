"""격리 MySQL에서 공개 시장 JSON 투영과 네임스페이스 분리를 검증한다."""
from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from test_mysql_integration import mysql_repositories
from sessionquant.dashboard import live_public_market_data as market

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


@pytest.mark.parametrize('panel', market.PANELS)
def test_market_projection_mysql_queries_are_bounded_and_private_scope_is_excluded(mysql_repositories, monkeypatch, panel):
    from sessionquant.database import config, repository
    from sessionquant.database.mysql_repository import MySQLRepository
    writer, foreign = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    now = datetime.now(timezone.utc)
    at, until = now.isoformat(), (now+timedelta(minutes=10)).isoformat()
    writer.set_control('watchlist_dashboard_v1', {'updated_at': at, 'items': [
        {'ticker': 'NVDA', 'focused': True, 'operating': True, 'last_price': '151',
         'last_price_at': at, 'focus_monitor_until': until, 'rank': 1, 'market_cap_usd': '3000000000000'}]})
    writer.set_control('market_data_quality_v1', {'items': [{'symbol': 'NVDA', 'observed_at': at,
        'bars': {'status': 'COMPLETE', 'five_coverage': 1}}, {'symbol': 'SECRETHELD'}]})
    writer.set_control('watchlist_rvol_v1', {'items': [{'symbol': 'NVDA', 'calculated_value': 1.5}, {'symbol': 'SECRETHELD'}]})
    writer.set_control('market_performance_v1', {'latest': {'observed_at': at, 'elapsed_seconds': 2,
        'phases': [{'phase': 'db_query', 'calls': 2, 'seconds': .1, 'max_seconds': .08}]}})
    writer.set_control('market_reference_view_v1', {'items': {'SPY': {'symbol': 'SPY', 'current_price': '600',
        'quality_status': 'GOOD', 'observed_at': at, 'previous_close': '590',
        'previous_close_at': (now-timedelta(days=1)).isoformat()}}})
    ms = int(now.timestamp()*1000)
    writer.set_control('benchmark_trade_view_v1', {'session_points': {'SPY': [[ms-60000, '599', 1], [ms, '600', 1]]}})
    writer.set_control('sessionquant_context', {'strategy_lab': {'rows': [{'symbol': 'NVDA',
        'evaluated_at': at, 'progress': {'stage': 'REBOUND'}, 'order_intent_id': 'PRIVATE_ORDER'}]}})
    writer.import_record('candidates', {'symbol': 'NVDA', 'timestamp': at, 'score': 77, 'strategy': 'pullback_simple'}, 'good')
    writer.import_record('candidates', {'symbol': 'SECRETHELD', 'score': 99}, 'hidden')
    foreign.set_control('watchlist_dashboard_v1', {'items': [{'ticker': 'PRIVATEFOREIGN'}]})
    monkeypatch.setattr(config, 'database_backend', lambda: 'mysql')
    calls = []
    def factory(path, **options):
        reader = MySQLRepository(path, writer.config, **options)
        execute = reader._execute
        def tracked(sql, params=(), **kwargs):
            result = execute(sql, params, **kwargs)
            if sql.startswith('SELECT'):
                calls.append((sql, params))
            return result
        reader._execute = tracked
        return reader
    monkeypatch.setattr(repository, 'Repository', factory)
    data = market.load_public_market_data('isolated.db', panel=panel)
    assert data['status'] == 'READY' and data['rows']
    assert len(calls) <= 2
    assert all('namespace=%s' in sql and writer.namespace in args for sql, args in calls)
    assert all('SELECT payload' not in sql and 'LIMIT ' in sql for sql, _ in calls)
    assert all(token not in json.dumps(data) for token in ('SECRETHELD', 'PRIVATEFOREIGN', 'PRIVATE_ORDER'))
