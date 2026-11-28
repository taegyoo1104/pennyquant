"""기존 감사 이력을 잘라내지 않고 기존 JSON 조건식에 인덱스를 구성한다.

설치 과정에서는 과거 자료를 채우지 않는다. 네임스페이스의 인덱스 경로를 활성화하려면
명시적으로 실행한 제한된 유지보수 작업이 모든 원본 헤더를 확인해야 한다.
원본 트리거는 구버전 애플리케이션의 쓰기를 포함해 인덱스를 유지한다.
이 파생 테이블을 직접 수정했다면 무효화한 뒤 과거 자료를 포함해 전체를 재구축하고
다시 전체 범위가 확인되었음을 입증해야 한다.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from time import monotonic

TABLE = 'sq_llm_attempt_index'
CONTROL = 'llm_attempt_index_coverage_v1'
TRIGGERS = ('sq_llm_attempt_update_v1', 'sq_llm_attempt_insert_v1')
OPTIONAL_ERRORS = {1142, 1143, 1146, 1227, 1419}


def predicate(source='payload'):
    # Python의 참·거짓 판정 대신 MySQL JSON 비교 방식을 의도적으로 유지한다.
    return f"COALESCE(JSON_EXTRACT({source},'$.network_attempted')=CAST('true' AS JSON),0)"


def bodies():
    insert = (f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,network_attempted) '
              f'VALUES(NEW.seq,NEW.namespace,NEW.updated_at,1,{predicate("NEW.payload")})')
    return (f'BEGIN DELETE FROM {TABLE} WHERE source_seq=NEW.seq; {insert}; END', insert)


def _normalized(statement):
    return ' '.join(statement.split())


def trigger_signature(repo):
    """트리거 이름뿐 아니라 정의와 설치 식별 정보도 확인한다."""
    try:
        rows = repo._execute(
            'SELECT TRIGGER_NAME,EVENT_MANIPULATION,ACTION_TIMING,EVENT_OBJECT_TABLE,'
            'ACTION_STATEMENT,CREATED,SQL_MODE,CHARACTER_SET_CLIENT,COLLATION_CONNECTION,DATABASE_COLLATION '
            'FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s AND TRIGGER_NAME IN (%s,%s) '
            'ORDER BY TRIGGER_NAME', (repo.config.database, *TRIGGERS), fetch='all')
    except Exception as exc:
        if getattr(exc, 'code', None) in OPTIONAL_ERRORS:
            return None
        raise
    found = {row[0]: row for row in rows}
    for name, event, body in zip(TRIGGERS, ('UPDATE', 'INSERT'), bodies()):
        row = found.get(name)
        if (row is None or row[1:4] != (event, 'AFTER', 'pq_llm_calls') or row[5] is None
                or _normalized(row[4]) != _normalized(body)):
            return None
    return sha256(json.dumps(rows, default=str, ensure_ascii=True).encode()).hexdigest()


def install(repo):
    try:
        repo._execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
            source_seq BIGINT UNSIGNED NOT NULL PRIMARY KEY,
            namespace VARCHAR(64) COLLATE utf8mb4_bin NOT NULL,
            source_updated_at DATETIME(6) NOT NULL,
            version INT NOT NULL,
            network_attempted TINYINT NOT NULL,
            KEY ix_namespace_attempt_seq (namespace,network_attempted,source_seq),
            CONSTRAINT fk_llm_attempt_source FOREIGN KEY (source_seq)
                REFERENCES pq_llm_calls(seq) ON DELETE CASCADE ON UPDATE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''')
        existing = {row[0] for row in repo._execute(
            'SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s '
            'AND TRIGGER_NAME IN (%s,%s)', (repo.config.database, *TRIGGERS), fetch='all')}
        for name, event, body in zip(TRIGGERS, ('UPDATE', 'INSERT'), bodies()):
            if name in existing:
                continue
            try:
                repo._execute(f'CREATE TRIGGER {name} AFTER {event} ON pq_llm_calls FOR EACH ROW {body}')
            except Exception as exc:
                if getattr(exc, 'code', None) != 1359:
                    raise
    except Exception as exc:
        if getattr(exc, 'code', None) not in OPTIONAL_ERRORS:
            raise
        logging.getLogger(__name__).warning('LLM 요청 색인 사용 불가: 기존 조회로 처리합니다.')


def _legacy(repo, limit):
    rows = repo._execute('SELECT payload FROM pq_llm_calls FORCE INDEX (ix_namespace_seq) WHERE namespace=%s '
        "AND JSON_EXTRACT(payload,'$.network_attempted')=CAST('true' AS JSON) "
        'ORDER BY seq DESC LIMIT %s', (repo.namespace, limit), fetch='all')
    return [repo._decode(row[0]) for row in reversed(rows)]


def covered(receipt, namespace, signature):
    return (bool(signature) and isinstance(receipt, dict) and receipt.get('complete') is True
            and type(receipt.get('version')) is int and receipt['version'] == 1
            and receipt.get('namespace') == namespace and receipt.get('trigger_signature') == signature)


def recent(repo, limit):
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError('요청 조회 개수는 1~10000 정수여야 합니다.')
    signature = trigger_signature(repo)
    with repo.transaction():
        if not signature or not covered(repo.get_control(CONTROL), repo.namespace, signature):
            return _legacy(repo, limit)
        try:
            keys = repo._execute(
                f'SELECT source_seq,source_updated_at FROM {TABLE} FORCE INDEX (ix_namespace_attempt_seq) '
                'WHERE namespace=%s AND network_attempted=1 AND version=1 ORDER BY source_seq DESC LIMIT %s',
                (repo.namespace, limit), fetch='all')
            if not keys:
                return []
            placeholders = ','.join('%s' for _ in keys)
            rows = repo._execute('SELECT seq,updated_at,payload FROM pq_llm_calls FORCE INDEX (PRIMARY) '
                f'WHERE namespace=%s AND seq IN ({placeholders})',
                (repo.namespace, *(row[0] for row in keys)), fetch='all')
        except Exception as exc:
            if getattr(exc, 'code', None) not in OPTIONAL_ERRORS:
                raise
            return _legacy(repo, limit)
        found = {row[0]: row for row in rows}
        if any(seq not in found or found[seq][1] != stamp for seq, stamp in keys):
            return _legacy(repo, limit)
        return [repo._decode(found[seq][2]) for seq, _ in reversed(keys)]


def invalidate(repo):
    repo.set_control(CONTROL, {'version': 1, 'namespace': repo.namespace, 'complete': False})


def backfill_page(repo, *, after=0, limit=200):
    """명시적인 유지보수 전용이며 원본을 수정하지 않고 잠근 페이지를 최대 하나 처리한다.

    after=0으로 호출하면 작업을 시작하거나 다시 시작한다. 반환된 커서로 이어서
    처리할 수 있지만 과거 자료를 모두 채웠다는 사실만으로 빠른 읽기를 허용하지는 않는다.
    """
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError('색인 보충 범위를 확인하세요.')
    if not trigger_signature(repo):
        raise ValueError('LLM 요청 색인 트리거를 확인할 수 없습니다.')
    with repo.transaction():
        invalidate(repo)
        keys = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ seq FROM pq_llm_calls FORCE INDEX (ix_namespace_seq) '
            'WHERE namespace=%s AND seq>%s ORDER BY seq LIMIT %s FOR UPDATE',
            (repo.namespace, after, limit), fetch='all')
        if not keys:
            return {'after': after, 'rows': 0, 'done': True}
        placeholders = ','.join('%s' for _ in keys)
        rows = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ seq,namespace,updated_at,'
            f'{predicate()} FROM pq_llm_calls FORCE INDEX (PRIMARY) '
            f'WHERE namespace=%s AND seq IN ({placeholders})',
            (repo.namespace, *(row[0] for row in keys)), fetch='all')
        values = ','.join('(%s,%s,%s,1,%s)' for _ in rows)
        repo._execute(f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,network_attempted) '
            f'VALUES {values} ON DUPLICATE KEY UPDATE namespace=VALUES(namespace),'
            'source_updated_at=VALUES(source_updated_at),version=1,network_attempted=VALUES(network_attempted)',
            tuple(value for row in rows for value in row))
        return {'after': keys[-1][0], 'rows': len(rows), 'done': len(keys) < limit}


def prove_coverage(repo, *, max_seconds=30, batch_size=500, clock=monotonic):
    """명시적인 유지보수 검증으로, 원본 JSON 대신 제한된 헤더 페이지를 검사한다.

    시간 제한에 도달하거나 누락·만료된 행이 하나라도 있으면 빠른 경로는 비활성 상태로 둔다.
    원본 INSERT/UPDATE 트리거가 이 검증 도중 발생하는 변경을 반영한다.
    """
    if type(max_seconds) is not int or not 1 <= max_seconds <= 300:
        raise ValueError('색인 검사 시간 한도를 확인하세요.')
    if type(batch_size) is not int or not 1 <= batch_size <= 500:
        raise ValueError('색인 검사 묶음 크기를 확인하세요.')
    invalidate(repo)
    signature = trigger_signature(repo)
    if not signature:
        return False
    deadline, after = clock() + max_seconds, 0
    while clock() < deadline:
        keys = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ seq,updated_at FROM pq_llm_calls '
            'FORCE INDEX (ix_namespace_seq) WHERE namespace=%s AND seq>%s ORDER BY seq LIMIT %s',
            (repo.namespace, after, batch_size), fetch='all')
        if keys:
            placeholders = ','.join('%s' for _ in keys)
            # 현재 원본 헤더를 하나의 스냅숏에서 비교하여 동시 원본 갱신으로 인해
            # 타임스탬프가 오래되었다고 잘못 판정하지 않도록 한다.
            missing = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ r.seq '
                'FROM pq_llm_calls r FORCE INDEX (PRIMARY) '
                f'LEFT JOIN {TABLE} m ON m.source_seq=r.seq AND m.namespace=r.namespace '
                'AND m.source_updated_at=r.updated_at AND m.version=1 '
                f'WHERE r.namespace=%s AND r.seq IN ({placeholders}) AND m.source_seq IS NULL LIMIT 1',
                (repo.namespace, *(row[0] for row in keys)), fetch='one')
            if missing:
                return False
            after = keys[-1][0]
        if len(keys) < batch_size:
            if clock() >= deadline or trigger_signature(repo) != signature:
                return False
            repo.set_control(CONTROL, {'version': 1, 'namespace': repo.namespace, 'complete': True,
                'trigger_signature': signature, 'checked_through': after,
                'checked_at': datetime.now(timezone.utc).isoformat()})
            return True
    return False
