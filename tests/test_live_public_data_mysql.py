"""폐기 가능한 MySQL에서 공개 시장 투영의 범위·분리·JSON 형식을 확인한다."""
from datetime import timedelta
import json
import os

import pytest

from test_mysql_integration import mysql_repositories
from test_live_public_data import NOW, PRIVATE
from sessionquant.dashboard import live_public_data as public

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


def _read(monkeypatch, writer, *, page='대시보드'):
    from sessionquant.database import config, repository
    from sessionquant.database.mysql_repository import MySQLRepository
    monkeypatch.setattr(config, 'database_backend', lambda: 'mysql')
    readers, calls = [], []
    def factory(path, **options):
        assert options == {'initialize': False, 'dashboard': True}
        reader = MySQLRepository(path, writer.config, **options)
        execute = reader._execute
        def tracked(sql, params=(), **kwargs):
            rows = execute(sql, params, **kwargs)
            calls.append((sql, params, rows))
            return rows
        reader._execute = tracked
        readers.append(reader)
        return reader
    monkeypatch.setattr(repository, 'Repository', factory)
    data = public.load_public_data('integration.db', page=page)
    assert all(reader._closed for reader in readers)
    return data, calls


def test_mysql_public_projection_handles_booleans_and_isolates_large_private_payload(mysql_repositories, monkeypatch):
    writer, foreign = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    items = [{'ticker': 'AAPL', 'focused': True, 'last_price': '101.25',
        'last_price_at': now.isoformat(), 'focus_monitor_until': (now + timedelta(minutes=10)).isoformat()},
        {'ticker': 'MSFT', 'focused': False, 'last_price': '400', 'last_price_at': now.isoformat()}]
    writer.set_control('watchlist_dashboard_v1', {'updated_at': now.isoformat(), 'items': items,
        'source_state': {'private': PRIVATE * 40000}})
    writer.set_control('sessionquant_context', {'account': PRIVATE * 40000, 'strategy_lab': {'rows': [
        {'symbol': 'AAPL', 'order_intent_id': PRIVATE, 'blockers': [PRIVATE],
         'progress': {'stage': 'REBOUND'}, 'evaluated_at': now.isoformat()}]}})
    ms = int(now.timestamp() * 1000)
    writer.set_control('benchmark_trade_view_v1', {'session_points': {'SPY': [[ms, '600.25', 1]]},
        'price_samples': {'SPY': [ms, '600.5', 1]}, 'last_error_type': PRIVATE})
    foreign.set_control('watchlist_dashboard_v1', {'items': [{'ticker': 'PRIVATE', 'last_price': '999'}]})
    data, calls = _read(monkeypatch, writer)
    assert data['status'] == 'READY'
    assert [row['symbol'] for row in data['focus']] == ['AAPL', 'MSFT']
    assert [row['focused'] for row in data['focus']] == [True, False]
    assert data['focus'][0]['price'] == 101.25
    assert data['benchmarks'][0]['price'] == 600.5
    assert data['benchmarks'][0]['points'] == [[ms, 600.25]]
    selects = [call for call in calls if call[0].startswith('SELECT')]
    assert len(selects) == 3
    assert len(json.dumps(data)) < 2000
    assert PRIVATE not in json.dumps(data)
    for sql, params, rows in selects:
        assert writer.namespace in params and 'namespace=%s' in sql
        assert 'SELECT payload' not in sql
        assert PRIVATE not in json.dumps(rows)
        assert len(json.dumps(rows)) < 4000


def test_mysql_public_news_projection_is_bounded_and_uses_namespace_index(mysql_repositories, monkeypatch):
    writer, foreign = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    for i in range(35):
        writer.import_record('news_events', {'title': f'Market headline {i}', 'published_at': NOW.isoformat(),
            'symbols': ['AAPL'], 'url': 'https://news.example.com/article?token=PRIVATE', 'raw': PRIVATE * 1000}, str(i))
    foreign.import_record('news_events', {'title': PRIVATE}, 'foreign')
    data, calls = _read(monkeypatch, writer, page='뉴스·LLM')
    assert data['status'] == 'READY' and len(data['news']) == 30
    assert data['news'][0]['title'] == 'Market headline 34'
    assert data['news'][0]['symbols'] == ['AAPL']
    assert data['news'][0]['url'] == 'https://news.example.com/article'
    assert PRIVATE not in json.dumps(data)
    selects = [call for call in calls if call[0].startswith('SELECT')]
    assert len(selects) == 2
    sql, params, rows = selects[0]
    assert 'LIMIT 30' in sql and len(rows) == 30
    assert writer._execute('EXPLAIN ' + sql, params, fetch='one')[6] == 'ix_namespace_seq'


def test_mysql_missing_market_controls_return_empty_market_without_account_fallback(mysql_repositories, monkeypatch):
    writer = mysql_repositories(environment='LIVE_LOCAL')
    writer.set_control('broker_state', {'cash': PRIVATE, 'positions': PRIVATE})
    data, calls = _read(monkeypatch, writer)
    assert data['status'] == 'READY' and data['focus'] == []
    assert all(row['price'] is None and row['points'] == [] for row in data['benchmarks'])
    assert all('broker_state' not in sql for sql, _, _ in calls)
