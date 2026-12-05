"""MySQL에서 운영 집계의 namespace·원본 전송량·JSON 형식을 검증한다."""
import json
import os

import pytest

from test_mysql_integration import mysql_repositories  # noqa: F401
from test_live_public_system import PRIVATE, populate
from sessionquant.dashboard import live_public_system as public

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')


def test_mysql_public_system_reads_only_five_control_keys_and_sanitized_scalars(mysql_repositories, monkeypatch):
    from sessionquant.database import config, repository
    from sessionquant.database.mysql_repository import MySQLRepository
    repo, other = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    populate(repo)
    other.set_control('data_retention_v1', {'status': 'COMPLETE', 'scanned': 98765, 'deleted': 98765})
    monkeypatch.setattr(config, 'database_backend', lambda: 'mysql')
    calls, readers = [], []
    def factory(path, **options):
        assert options == {'initialize': False, 'dashboard': True}
        reader = MySQLRepository(path, repo.config, **options)
        execute = reader._execute
        def tracked(sql, params=(), **kwargs):
            rows = execute(sql, params, **kwargs)
            calls.append((sql, params, rows))
            return rows
        reader._execute = tracked
        readers.append(reader)
        return reader
    monkeypatch.setattr(repository, 'Repository', factory)
    data = public.load_public_system('integration.db')
    assert data['status'] == 'READY' and data['retention']['scanned'] == 120
    assert data['news']['providers'][0]['status'] == 'FETCHED'
    assert data['news']['providers'][0]['last_count'] == 3
    assert all(reader._closed for reader in readers)
    selects = [(sql, params, rows) for sql, params, rows in calls if sql.startswith('SELECT')]
    assert len(selects) == 5
    for sql, params, rows in selects:
        assert params[0] == repo.namespace and 'namespace=%s' in sql and 'LIMIT 1' in sql
        assert 'SELECT payload' not in sql and PRIVATE not in json.dumps(rows)
        assert len(json.dumps(rows)) < 6000
        assert repo._execute('EXPLAIN ' + sql, params, fetch='one')[6] == 'PRIMARY'
    assert PRIVATE not in json.dumps(data)
    repo.set_control('startup_data_warmup_v1', {'status': PRIVATE, 'completed_tasks': True,
        'required_tasks': '123', 'history_ready_count': -1})
    sanitized = public.load_public_system('integration.db')['warmup']
    assert sanitized['status'] == 'UNKNOWN'
    assert all(sanitized[key] is None for key in ('completed_tasks', 'required_tasks', 'history_ready_count'))
