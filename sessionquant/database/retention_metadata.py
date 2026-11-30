"""연구 자료의 보관 기간 정리만을 위해 트랜잭션으로 유지하는 작은 메타데이터.

원본 JSON, 금융 기록이나 삭제 정책은 바꾸지 않는다. 메타데이터가 없는 기존 행은
제한된 정리 작업이 읽기 전까지 원래의 검증 경로를 사용한다. 데이터베이스 트리거는
구버전 애플리케이션을 포함한 모든 쓰기 주체의 변경을 반영한다.
"""
import logging

TABLE = 'sq_research_retention_meta'
# 갱신 동기화를 먼저 설치한다. 초기화가 중단되어도 삽입에만 반응하는 메타데이터를
# 남겨 이후의 원본 갱신으로 알림 없이 무효화되는 일이 없어야 한다.
TRIGGERS = ('sq_research_retention_update_v1', 'sq_research_retention_insert_v1')
MAX_BYTES = 16384
JOIN = (f'{TABLE} m ON m.source_seq=r.seq AND m.namespace=r.namespace '
        'AND m.source_updated_at=r.updated_at AND m.version=1')


def projection(source='payload'):
    # 이 보호 필드를 변경하려면 메타데이터/트리거 버전을 올려야 한다.
    from .retention import _projection
    return _projection('research_events', source)


def install(repo):
    repo._execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
        source_seq BIGINT UNSIGNED NOT NULL PRIMARY KEY,
        namespace VARCHAR(64) COLLATE utf8mb4_bin NOT NULL,
        source_updated_at DATETIME(6) NOT NULL,
        version INT NOT NULL,
        metadata JSON NOT NULL,
        KEY ix_namespace (namespace),
        CONSTRAINT fk_research_retention_source FOREIGN KEY (source_seq)
            REFERENCES pq_research_events(seq) ON DELETE CASCADE ON UPDATE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''')
    existing = repo._execute(
        'SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s '
        'AND TRIGGER_NAME IN (%s,%s)', (repo.config.database, *TRIGGERS), fetch='all')
    existing = {row[0] for row in existing}
    metadata = projection('NEW.payload')
    insert = (f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,metadata) '
              f'SELECT NEW.seq,NEW.namespace,NEW.updated_at,1,{metadata} '
              f'WHERE JSON_STORAGE_SIZE({metadata})<={MAX_BYTES}')
    for name, event in zip(TRIGGERS, ('UPDATE', 'INSERT')):
        if name in existing:
            continue
        body = insert if event == 'INSERT' else (
            f'BEGIN DELETE FROM {TABLE} WHERE source_seq=NEW.seq; {insert}; END')
        try:
            repo._execute(f'CREATE TRIGGER {name} AFTER {event} ON pq_research_events FOR EACH ROW {body}')
        except Exception as exc:
            # 선택적인 최적화다. 계정 권한이 제한되거나 바이너리 로그의 신뢰 설정 때문에
            # 트리거를 생성할 수 없어도 기존의 완전한 검증 경로는 계속 사용할 수 있어야 한다.
            if getattr(exc, 'code', None) in {1142, 1227, 1419}:
                logging.getLogger(__name__).warning('정리 요약 자동 갱신 권한 없음: 기존 보존 검사로 처리합니다.')
                repo._research_retention_metadata = False
                return
            if getattr(exc, 'code', None) != 1359:  # 동시에 실행된 다른 초기화 작업이 먼저 완료했다.
                raise
    repo._research_retention_metadata = True


def available(repo):
    cached = getattr(repo, '_research_retention_metadata', None)
    if cached is not None:
        return cached
    row = repo._execute(
        'SELECT EXISTS(SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s) '
        'AND (SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s '
        'AND TRIGGER_NAME IN (%s,%s))=2',
        (repo.config.database, TABLE, repo.config.database, *TRIGGERS), fetch='one')
    repo._research_retention_metadata = bool(row and row[0])
    return repo._research_retention_metadata


def supports(repo, kind):
    return kind == 'research_events' and hasattr(repo, 'retention_metadata_available') and repo.retention_metadata_available()


def predicate(condition):
    return condition.replace("payload->>'$.kind'", "m.metadata->>'$._record_kind'")


def read_query(repo, keys, condition):
    placeholders = ','.join('%s' for _ in keys)
    return (
        'r.seq,r.captured_at,r.created_at,r.updated_at,'
        f'm.metadata,({predicate(condition)}) FROM pq_research_events r FORCE INDEX (PRIMARY) '
        f'STRAIGHT_JOIN {JOIN} WHERE r.namespace=%s AND r.seq IN ({placeholders})',
        (repo.namespace, *(key[0] for key in keys)))


def read(repo, keys, condition):
    sql, params = read_query(repo, keys, condition)
    return repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ ' + sql, params, fetch='all')


def backfill(repo, rows):
    """이미 읽은 작은 페이로드 묶음만 처리하며 테이블 전체를 이관하지 않는다.

    명시적인 원본 잠금으로 READ COMMITTED에서도 갱신과 실행 순서를 보장한다.
    이후 투영은 현재 행과 갱신 트리거의 결과를 본다. 원본 타임스탬프는 여전히
    호출자가 검사한 기록과 일치해야 한다.
    """
    if not rows:
        return
    metadata = projection()
    pairs = ' OR '.join('(seq=%s AND updated_at=%s)' for _ in rows)
    with repo.transaction():
        placeholders = ','.join('%s' for _ in rows)
        repo._execute(
            'SELECT seq FROM pq_research_events FORCE INDEX (PRIMARY) '
            f'WHERE namespace=%s AND seq IN ({placeholders}) FOR UPDATE',
            (repo.namespace, *(row[0] for row in rows)), fetch='all')
        current = repo._execute(
            'SELECT /*+ MAX_EXECUTION_TIME(3000) */ /* retention metadata refresh */ seq,namespace,updated_at,'
            f'{metadata} FROM pq_research_events FORCE INDEX (PRIMARY) '
            f'WHERE namespace=%s AND ({pairs}) AND JSON_STORAGE_SIZE({metadata})<={MAX_BYTES}',
            (repo.namespace, *(value for row in rows for value in (row[0], row[3]))), fetch='all')
        if current:
            values = ','.join('(%s,%s,%s,1,%s)' for _ in current)
            return repo._execute(
                f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,metadata) VALUES {values} '
                'ON DUPLICATE KEY UPDATE namespace=VALUES(namespace),source_updated_at=VALUES(source_updated_at),'
                'version=VALUES(version),metadata=VALUES(metadata)',
                tuple(value for row in current for value in row))



def delete(repo, selected, cutoff, condition):
    placeholders = ','.join('%s' for _ in selected)
    params = (repo.namespace, *selected, cutoff, cutoff, cutoff)
    removed = repo._execute(
        f'DELETE r FROM pq_research_events r FORCE INDEX (PRIMARY) STRAIGHT_JOIN {JOIN} '
        f'WHERE r.namespace=%s AND r.seq IN ({placeholders}) '
        'AND r.captured_at<%s AND r.created_at<%s AND r.updated_at<%s '
        f'AND ({predicate(condition)})', params)
    # 크기가 너무 크거나 구버전인 메타데이터에는 원래 조건식을 그대로 적용한다.
    # 갱신되었거나 없는 원본은 여전히 원래의 날짜 보호 조건이 거부한다.
    removed += repo._execute(
        f'DELETE FROM pq_research_events WHERE namespace=%s AND seq IN ({placeholders}) '
        f'AND captured_at<%s AND created_at<%s AND updated_at<%s AND ({condition}) '
        f'AND NOT EXISTS (SELECT 1 FROM {TABLE} m WHERE m.source_seq=pq_research_events.seq '
        'AND m.namespace=pq_research_events.namespace AND m.source_updated_at=pq_research_events.updated_at '
        'AND m.version=1)', params)
    return removed
