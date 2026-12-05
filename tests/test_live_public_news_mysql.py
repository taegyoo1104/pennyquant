"""폐기 가능한 MySQL에서 공개 뉴스 선택 조회의 범위와 비공개 원문 배제를 검증한다."""
from datetime import datetime, timezone
import json
import os

import pytest

from test_mysql_integration import mysql_repositories
from sessionquant.dashboard import live_public_news as news

pytestmark = pytest.mark.skipif(os.getenv('PQ_TEST_MYSQL') != '1', reason='requires disposable MySQL 8')
PRIVATE = 'PRIVATE_FINANCIAL_LLM_INPUT_834917'


def _read(monkeypatch, writer, section):
    from sessionquant.database import config, repository
    from sessionquant.database.mysql_repository import MySQLRepository
    monkeypatch.setattr(config, 'database_backend', lambda: 'mysql')
    readers, queries = [], []
    def factory(path, **options):
        reader = MySQLRepository(path, writer.config, **options)
        execute = reader._execute
        def tracked(sql, params=(), **kwargs):
            result = execute(sql, params, **kwargs)
            queries.append((sql, params, result))
            return result
        reader._execute = tracked
        readers.append(reader)
        return reader
    monkeypatch.setattr(repository, 'Repository', factory)
    result = news.load_news_data('integration.db', section=section)
    assert all(reader._closed for reader in readers)
    return result, [row for row in queries if row[0].startswith('SELECT')]


def test_public_macro_mysql_projection_does_not_return_raw_fields_or_other_namespace(mysql_repositories, monkeypatch):
    writer, other = mysql_repositories(environment='LIVE_LOCAL'), mysql_repositories(environment='LIVE_LOCAL')
    now = datetime.now(timezone.utc).isoformat()
    for i in range(35):
        writer.import_record('macro_news', {'title': f'Public news {i}', 'topic': 'us_monetary_policy',
            'published_at': now, 'url': 'https://example.org/article?secret=private', 'body': PRIVATE * 2000}, str(i))
    writer.import_record('macro_analysis', {'topic': 'us_monetary_policy', 'direction': 'NEUTRAL',
        'analyzed_at': now, 'reason': PRIVATE * 2000, 'account': PRIVATE}, 'analysis')
    other.import_record('macro_news', {'title': PRIVATE}, 'foreign')
    data, queries = _read(monkeypatch, writer, '경제·정치·국제정세')
    assert data['status'] == 'READY' and len(data['news']) == 30
    assert data['news'][0]['title'] == 'Public news 34'
    assert data['analyses'][0]['sentiment'] == 'NEUTRAL'
    assert PRIVATE not in json.dumps(data)
    assert len(queries) == 2
    for sql, params, rows in queries:
        assert 'LIMIT 30' in sql and writer.namespace in params
        assert all(field not in sql for field in ('SELECT payload', '$.reason', '$.body', '$.account'))
        assert writer._execute('EXPLAIN '+sql, params, fetch='one')[6] == 'ix_namespace_seq'
        assert PRIVATE not in json.dumps(rows)


def test_public_usage_mysql_limits_original_rows_and_accepts_only_boolean_attempts(mysql_repositories, monkeypatch):
    writer = mysql_repositories(environment='LIVE_LOCAL')
    monkeypatch.setattr(news, 'MAX_AUDIT', 10)
    now = datetime.now(timezone.utc).isoformat()
    for i in range(25):
        writer.import_record('llm_calls', {'network_attempted': False, 'recorded_at': now,
            'status': 'CACHE_HIT', 'system_prompt': PRIVATE * 100}, f'skip{i}')
    for key, value in (('number', 1), ('string', 'true'), ('object', {}), ('request', True)):
        writer.import_record('llm_calls', {'network_attempted': value, 'request_started_at': now,
            'status': 'SUCCEEDED', 'input_tokens': 100, 'output_tokens': 20,
            'cost_usd': PRIVATE, 'normalized_result': {'reason': PRIVATE}}, key)
    data, queries = _read(monkeypatch, writer, 'LLM 사용량')
    assert data['status'] == 'READY'
    assert data['calls']['attempts'] == 1 and data['calls']['input_tokens'] == 100
    assert data['calls']['source_rows'] == 10 and data['calls']['complete'] is False
    assert PRIVATE not in json.dumps(data)
    assert len(queries) == 2
    for sql, params, rows in queries:
        assert 'LIMIT 11' in sql and writer.namespace in params
        assert PRIVATE not in json.dumps(rows)
        assert len(rows) <= 11
        assert all(field not in sql for field in ('SELECT payload', 'cost_usd', '$.normalized_result', '$.system_prompt'))
        assert writer._execute('EXPLAIN '+sql, params, fetch='one')[6] == 'ix_namespace_seq'
