"""공개 실계좌 DTO는 시장 정보만 읽고 금융·원문 정보는 반환하지 않는다."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from sessionquant.database.repository import Repository
from sessionquant.dashboard import live_public_data as public

NOW = datetime(2026, 12, 3, 16, 1, tzinfo=timezone.utc)
PRIVATE = 'PRIVATE_ACCOUNT_ORDER_LOG_72394812'


@pytest.fixture
def public_db(tmp_path, monkeypatch):
    monkeypatch.setenv('SQ_DB_BACKEND', 'sqlite')
    monkeypatch.setenv('SQ_ENVIRONMENT', 'LIVE_LOCAL')
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(public, 'datetime', Clock)
    path = tmp_path / 'public.db'
    repo = Repository(path, backend='sqlite')
    repo.set_control('sessionquant_context', {'environment': 'LIVE_LOCAL', 'account': {'cash': PRIVATE},
        'session': {'positions': PRIVATE}, 'strategy_lab': {'rows': [{
            'symbol': 'AAPL', 'evaluated_at': NOW.isoformat(), 'progress': {'stage': 'REBOUND',
            'five_at': NOW.replace(minute=0).isoformat(), 'fifteen_at': NOW.replace(minute=0).isoformat()},
            'order_intent_id': PRIVATE, 'order_status': PRIVATE, 'blockers': [PRIVATE]}]}})
    repo.set_control('watchlist_dashboard_v1', {'updated_at': NOW.isoformat(), 'source_state': PRIVATE,
        'news_contract': {'risk_priority': [PRIVATE]}, 'items': [{'ticker': 'AAPL', 'name_ko': PRIVATE,
        'focused': True, 'last_price': '100', 'last_price_at': NOW.isoformat(),
        'focus_monitor_until': (NOW + timedelta(minutes=10)).isoformat(),
        'day_price_base': {'previous_close': '80', 'as_of_at': NOW.isoformat(),
            'known_at': NOW.isoformat(), 'source': 'toss:MARKET_TRADING_AMOUNT:1d'},
        'entry_blockers': [PRIVATE], 'qty': PRIVATE, 'profit': PRIVATE}]})
    ms = int(NOW.timestamp() * 1000)
    repo.set_control('benchmark_trade_view_v1', {'account': PRIVATE, 'last_error_type': PRIVATE,
        'session_points': {'SPY': [[ms - 60000, '600', 1], [ms, '601', 1]]},
        'price_samples': {'SPY': [ms, '601.25', 1]}})
    repo.import_record('news_events', {'title': 'Apple product announcement', 'published_at': NOW.isoformat(),
        'url': 'https://news.example.com/article?api_key=private-query#account', 'symbols': ['AAPL'],
        'raw_response': PRIVATE, 'authorization': PRIVATE, 'account_seq': PRIVATE}, 'news1')
    for control in ('broker_state', 'live_portfolio_v1', 'actual_account_snapshot', 'strategy_explanation_v1'):
        repo.set_control(control, {'secret': PRIVATE})
    for table in ('orders', 'positions', 'executions', 'account_snapshots', 'daily_performance', 'system_logs', 'llm_calls'):
        repo.import_record(table, {'id': PRIVATE, 'secret': PRIVATE}, PRIVATE)
    repo.close()
    yield path


def test_public_dto_contains_bounded_market_fields_without_private_state(public_db):
    data = public.load_public_data(public_db)
    assert data['status'] == 'READY' and data['connected']
    assert data['focus'][0] == {'symbol': 'AAPL', 'name': '애플', 'price': 100.0,
        'price_at': NOW.isoformat(), 'price_kind': '관측가', 'change_pct': 25.0,
        'focused': True, 'stage': 'REBOUND', 'evaluated_at': NOW.isoformat()}
    spy = data['benchmarks'][0]
    assert spy['symbol'] == 'SPY' and spy['price'] == 601.25 and len(spy['points']) == 2
    encoded = json.dumps(data)
    assert PRIVATE not in encoded
    for field in ('account_seq', 'order_intent_id', 'order_status', 'blockers', 'cash', 'positions', 'profit'):
        assert field not in encoded


def test_public_sql_reads_only_explicit_market_columns_and_three_selects(public_db, monkeypatch):
    queries = []
    original = Repository.__init__
    def connect(repo, *args, **kwargs):
        original(repo, *args, **kwargs)
        repo.db.set_trace_callback(queries.append)
    monkeypatch.setattr(Repository, '__init__', connect)
    assert public.load_public_data(public_db)['status'] == 'READY'
    selects = [sql for sql in queries if sql.startswith('SELECT')]
    assert len(selects) == 3
    assert all('SELECT payload' not in sql for sql in selects)
    joined = ' '.join(selects)
    for name in ('orders', 'positions', 'executions', 'account_snapshots', 'engine_state',
                 'strategy_explanation_v1', 'live_portfolio_v1', 'broker_state', '$.account', 'system_logs'):
        assert name not in joined
    assert 'LIMIT 50' in joined and 'LIMIT 20' in joined and 'LIMIT 391' in joined
    assert not any(sql.startswith(('INSERT', 'UPDATE', 'DELETE', 'CREATE')) for sql in queries)


def test_news_uses_headline_only_and_strips_token_query(public_db):
    data = public.load_public_data(public_db, page='뉴스·LLM')
    assert data['status'] == 'READY'
    assert data['news'] == [{'title': 'Apple product announcement', 'published_at': NOW.isoformat(),
        'url': 'https://news.example.com/article', 'symbols': ['AAPL']}]
    assert PRIVATE not in json.dumps(data)
    assert not data['focus'] and not data['benchmarks']


@pytest.mark.parametrize('page', ['전략·백테스트', '시스템·설정'])
def test_explanation_pages_do_not_open_database(tmp_path, monkeypatch, page):
    def forbidden(*args, **kwargs):
        pytest.fail('설명 페이지는 장부를 열지 않아야 합니다.')
    monkeypatch.setattr(Repository, '__init__', forbidden)
    assert public.load_public_data(tmp_path/'missing.db', page=page)['status'] == 'STATIC'


def test_rows_and_points_are_capped(public_db):
    repo = Repository(public_db, backend='sqlite', initialize=False)
    state = repo.get_control('watchlist_dashboard_v1')
    state['items'] = [{**state['items'][0], 'ticker': f'T{i}'} for i in range(150)]
    repo.set_control('watchlist_dashboard_v1', state)
    millis = int(NOW.timestamp() * 1000)
    points = [[millis - (1000 - n) * 60000, '100', 1] for n in range(1000)]
    repo.set_control('benchmark_trade_view_v1', {'session_points': {symbol: points for symbol in public.BENCHMARKS}})
    for i in range(50):
        repo.import_record('news_events', {'title': f'Headline {i}', 'published_at': NOW.isoformat()}, str(i))
    repo.close()
    data = public.load_public_data(public_db)
    assert len(data['focus']) == 50
    assert all(len(row['points']) == 391 for row in data['benchmarks'])
    assert data['benchmarks'][0]['points'][0][0] == points[-391][0]
    assert len(public.load_public_data(public_db, page='뉴스·LLM')['news']) == 30


@pytest.mark.parametrize('link', ['javascript:alert(1)', 'https://user:password@news.example.com/article',
    'http://127.0.0.1/admin', 'http://localhost:8503', 'https://[::1]/', 'https://10.0.0.1/a',
    'https://news.example.com/sk-abcdefghijklmnopqrstuvwxyz/a', None])
def test_private_or_credential_links_are_not_public(link):
    assert public._url(link) is None


def test_error_details_do_not_escape(public_db, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('mysql://root:password@host ' + PRIVATE)
    monkeypatch.setattr(public, '_execute', broken)
    data = public.load_public_data(public_db)
    assert data['status'] == 'UNAVAILABLE'
    assert PRIVATE not in json.dumps(data) and 'password' not in json.dumps(data)


def test_invalid_values_and_old_assessment_are_not_current(public_db):
    repo = Repository(public_db, backend='sqlite', initialize=False)
    state = repo.get_control('watchlist_dashboard_v1')
    state['items'][0]['last_price'] = 'NaN'
    state['items'][0]['focus_monitor_until'] = NOW.isoformat()
    state['items'].append({'ticker': PRIVATE, 'last_price': '200'})
    repo.set_control('watchlist_dashboard_v1', state)
    repo.close()
    row = public.load_public_data(public_db)['focus'][0]
    assert row['price'] is None and row['stage'] is None
    assert PRIVATE not in json.dumps(row)


def test_cache_scope_separates_namespaces_and_caches_only_dto(public_db, monkeypatch):
    public._snapshot.clear()
    calls = []
    def load(path, *, page):
        import os
        calls.append(os.environ.get('SQ_DB_NAMESPACE'))
        return {'market_only': os.environ.get('SQ_DB_NAMESPACE')}
    monkeypatch.setattr(public, 'load_public_data', load)
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'one')
    assert public.read_public_data(public_db) == {'market_only': 'one'}
    assert public.read_public_data(public_db) == {'market_only': 'one'}
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'two')
    assert public.read_public_data(public_db) == {'market_only': 'two'}
    assert calls == ['one', 'two']
    public._snapshot.clear()


def test_common_secret_patterns_in_headlines_are_redacted():
    title = public._text('News Bearer abcdef secret=abcdefgh sk-abcdefghijklmnopqrstuvwxyz')
    assert 'abcdef' not in title and 'sk-' not in title


@pytest.mark.parametrize('change', [
    {'source': 'unverified'}, {'known_at': (NOW + timedelta(seconds=1)).isoformat()},
    {'as_of_at': (NOW - timedelta(days=1)).isoformat()}, {'previous_close': 'NaN'},
])
def test_day_change_requires_same_day_confirmed_market_reference(public_db, change):
    repo = Repository(public_db, backend='sqlite', initialize=False)
    state = repo.get_control('watchlist_dashboard_v1')
    state['items'][0]['day_price_base'].update(change)
    repo.set_control('watchlist_dashboard_v1', state)
    repo.close()
    assert public.load_public_data(public_db)['focus'][0]['change_pct'] is None


def test_quoted_news_headline_is_not_treated_as_json(public_db):
    repo = Repository(public_db, backend='sqlite', initialize=False)
    repo.import_record('news_events', {'title': '\"Apple outlook\" improves', 'symbols': ['AAPL']}, 'quoted')
    repo.close()
    assert public.load_public_data(public_db, page='뉴스·LLM')['news'][0]['title'] == '\"Apple outlook\" improves'
