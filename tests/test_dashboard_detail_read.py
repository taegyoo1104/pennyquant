"""선택한 상세만 인덱스로 읽고 큰 원문·다른 기록은 화면에 가져오지 않는다."""
from contextlib import closing

import pytest

from sessionquant.dashboard.detail_read import DetailTooLarge, exact_record
from sessionquant.database.dashboard_read import read_budget
from sessionquant.database.repository import Repository


def test_exact_detail_is_projected_and_uses_record_index(tmp_path):
    with closing(Repository(tmp_path/'detail.db', backend='sqlite')) as repo:
        repo.import_record('market_history_sessions', {'id':'one', 'symbol':'AAPL', 'bars':[], 'unused':'omit'}, 'one')
        repo.import_record('market_history_sessions', {'id':'other', 'symbol':'TSLA', 'bars':[]}, 'other')
        statements = []
        repo.db.set_trace_callback(statements.append)
        with read_budget(repo, seconds=3):
            found = exact_record(repo, 'market_history_sessions', 'one')
            assert found == {'id':'one', 'symbol':'AAPL', 'bars':[]}
            assert exact_record(repo, 'market_history_sessions', 'missing') is None
        selects = [s for s in statements if s.startswith('SELECT record_id')]
        assert len(selects) == 2 and all('LIMIT 1' in s and 'WHERE record_id=' in s for s in selects)
        plan = repo.db.execute('EXPLAIN QUERY PLAN '+selects[0]).fetchall()
        assert any('USING INDEX' in str(row) for row in plan)
        assert not any('BEGIN IMMEDIATE' in s for s in statements)


def test_large_record_is_rejected_before_json_decode(tmp_path, monkeypatch):
    with closing(Repository(tmp_path/'detail.db', backend='sqlite')) as repo:
        repo.import_record('market_history_sessions', {'bars':[], 'body':'큰'*2000}, 'large')
        def no_decode(*args, **kwargs):
            raise AssertionError('큰 원문을 디코딩하면 안 됩니다.')
        monkeypatch.setattr('sessionquant.dashboard.detail_read.decode', no_decode)
        with read_budget(repo, seconds=3), pytest.raises(DetailTooLarge):
            exact_record(repo, 'market_history_sessions', 'large', max_bytes=1024)


def test_detail_rejects_arbitrary_table_or_identifier_before_query():
    with pytest.raises(ValueError):
        exact_record(None, 'research_events', 'id')
    with pytest.raises(ValueError):
        exact_record(None, 'orders', 'x'*257)


def test_mysql_detail_uses_namespace_hash_and_byte_guard():
    from hashlib import sha256
    from unittest.mock import Mock
    repo = Mock(backend='mysql', namespace='paper_test')
    repo._execute.return_value = None
    assert exact_record(repo, 'market_history_sessions', 'day') is None
    sql, params = repo._execute.call_args.args
    assert 'namespace=%s AND record_hash=%s LIMIT 1' in sql
    assert 'CASE WHEN JSON_STORAGE_SIZE(payload)<=%s' in sql
    assert params == (1024*1024, 'paper_test', sha256(b'day').digest())
