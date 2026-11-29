"""화면 조회는 엔진 저장을 막지 않고 시간·장부 범위를 지킨다."""
from contextlib import closing
import json
from threading import RLock
from time import monotonic

import pytest

from sessionquant.database.dashboard_read import DashboardReadTimeout, read_budget
from sessionquant.database.mysql_repository import MySQLRepository
from sessionquant.database.repository import Repository


def test_sqlite_reader_does_not_reserve_writer_and_restores_limits(tmp_path):
    path = tmp_path / 'read.db'
    with closing(Repository(path, backend='sqlite')) as writer:
        writer.set_control('value', {'n': 1})
        with closing(Repository(path, backend='sqlite', initialize=False)) as reader:
            with pytest.raises(RuntimeError):
                with read_budget(reader):
                    assert reader.get_control('value') == {'n': 1}
                    writer.set_control('value', {'n': 2})
                    assert reader.get_control('value') == {'n': 1}
                    raise RuntimeError('의도한 조회 중단')
            assert reader.get_control('value') == {'n': 2}
            assert reader.db.execute('PRAGMA busy_timeout').fetchone()[0] == 10000
            assert not reader._in_transaction and reader._dashboard_deadline is None
            reader.set_control('value', {'n': 3})


def test_sqlite_expensive_scan_is_interrupted_and_connection_recovers(tmp_path, monkeypatch):
    from sessionquant.database import dashboard_read
    path = tmp_path / 'interrupt.db'
    with closing(Repository(path, backend='sqlite')) as repo:
        tick = iter([0, 2, 2, 2, 2])
        monkeypatch.setattr(dashboard_read, 'monotonic', lambda: next(tick, 2))
        import sqlite3
        with pytest.raises(sqlite3.OperationalError, match='interrupted'):
            with read_budget(repo, seconds=1):
                repo.db.execute('WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<1000000) SELECT SUM(x) FROM n').fetchone()
        assert repo.db.execute('SELECT 1').fetchone() == (1,)
        repo.set_control('after', True)


class Cursor:
    def __init__(self, db): self.db = db
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def execute(self, sql, params): self.db.queries.append((sql, params))
    def fetchone(self): return ('8.4.0',)
    @property
    def rowcount(self): return 0


class Connection:
    def __init__(self):
        self.queries = []
        self._read_timeout = self._write_timeout = 30
    def cursor(self): return Cursor(self)
    def commit(self): pass
    def rollback(self): pass
    def close(self): pass


def mysql_reader():
    repo = object.__new__(MySQLRepository)
    repo.db = Connection()
    repo._mutex = RLock()
    repo._in_transaction = False
    repo._driver_errors = (ValueError,)
    repo.kinds = ()
    return repo


def test_mysql_budget_limits_sql_and_stops_followup_without_changing_normal_queries():
    repo = mysql_reader()
    with pytest.raises(DashboardReadTimeout):
        with read_budget(repo):
            repo._execute('SELECT payload FROM pq_controls WHERE namespace=%s', ('ledger',), fetch='one')
            assert 'MAX_EXECUTION_TIME(2000)' in repo.db.queries[-1][0]
            repo._execute('SELECT /*+ MAX_EXECUTION_TIME(0) */ 1')
            assert 'MAX_EXECUTION_TIME(2000)' in repo.db.queries[-1][0]
            assert repo.db._read_timeout == 3
            repo._dashboard_deadline = monotonic() - 1
            repo._execute('SELECT should_not_run')
    assert repo.db._read_timeout == repo.db._write_timeout == 30
    assert not any('should_not_run' in sql for sql, _ in repo.db.queries)
    repo._execute('SELECT unchanged')
    assert repo.db.queries[-1][0] == 'SELECT unchanged'


def test_dashboard_connection_bounds_connect_and_network_wait(monkeypatch):
    import pymysql
    from sessionquant.database.config import MySQLConfig
    calls = []
    monkeypatch.setattr(pymysql, 'connect', lambda **kwargs: calls.append(kwargs) or Connection())
    repo = MySQLRepository('dashboard', MySQLConfig(password='private-secret'), initialize=False, dashboard=True)
    assert calls[0]['connect_timeout'] == calls[0]['read_timeout'] == calls[0]['write_timeout'] == 3
    repo.close()


@pytest.mark.parametrize('recovery_state', [False, True])
def test_order_reason_batch_does_not_return_unneeded_payload(tmp_path, recovery_state):
    path = tmp_path / 'reason.db'
    key = 'id-"quoted"-\\-apostrophe\''
    order = {'intent': {'client_id': key, 'symbol': 'AAPL', 'side': 'sell', 'reason': 'stop_loss'},
             'unused': 'x' * 1_000_000}
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.import_record('orders', order, key)
        repo.save_state({'broker': {'orders': {key: order, 'unrelated': order}}})
        rows = repo.load_dashboard_orders([key], recovery_state=recovery_state)
        assert rows[key]['intent'] == order['intent']
        assert len(json.dumps(rows)) < 300


def test_all_dashboard_pages_use_projected_state(tmp_path, monkeypatch):
    from sessionquant.dashboard.session_app import load_database
    from sessionquant.dashboard.overview import PAGES
    path = tmp_path / 'pages.db'
    with closing(Repository(path, backend='sqlite')) as repo:
        repo.save_state({'broker': {'cash': '100', 'positions': {}, 'unused_history': ['x' * 1000] * 1000}})
    monkeypatch.setattr(Repository, 'load_state', lambda *a: pytest.fail('화면에서 전체 복구 장부를 읽었습니다.'))
    for page in PAGES:
        data = load_database(path, page=page)
        assert data.connected and not data.error, (page, data.error)
        assert 'unused_history' not in data.state['broker']


def test_public_cache_scope_changes_with_ledger_and_credentials(monkeypatch):
    from sessionquant.dashboard.shared_read import cache_scope
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'ledger-a')
    monkeypatch.setenv('SQ_MYSQL_PASSWORD', 'first-secret')
    first = cache_scope('path.db')
    monkeypatch.setenv('SQ_DB_NAMESPACE', 'ledger-b')
    second = cache_scope('path.db')
    monkeypatch.setenv('SQ_MYSQL_PASSWORD', 'second-secret')
    third = cache_scope('path.db')
    assert len({first, second, third}) == 3
    assert all(len(value) == 64 and 'secret' not in value for value in (first, second, third))
