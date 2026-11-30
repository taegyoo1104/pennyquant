"""원본 트랜잭션과 함께 유지하는 작은 파이프라인 목록 행.

설치 중에는 기존 페이로드를 다시 쓰거나 검사하지 않는다. 유효한 요약이 없는
최근 기존 행에는 원래의 제한된 투영을 사용한다.
"""
import logging

from .pipeline_projection import expression, summary, validate_limit

TABLE = 'sq_pipeline_summary'
TRIGGERS = ('sq_pipeline_summary_update_v1', 'sq_pipeline_summary_insert_v1')
OPTIONAL_ERRORS = {1142, 1143, 1227, 1419}


def _disable(repo):
    repo._pipeline_summary_available = False
    logging.getLogger(__name__).warning('처리 요약 저장소 사용 불가: 기존 제한 조회로 처리합니다.')


def install(repo):
    try:
        repo._execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
            source_seq BIGINT UNSIGNED NOT NULL PRIMARY KEY,
            namespace VARCHAR(64) COLLATE utf8mb4_bin NOT NULL,
            source_updated_at DATETIME(6) NOT NULL,
            version INT NOT NULL,
            summary JSON NOT NULL,
            KEY ix_namespace (namespace),
            CONSTRAINT fk_pipeline_summary_source FOREIGN KEY (source_seq)
                REFERENCES pq_pipeline_status(seq) ON DELETE CASCADE ON UPDATE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin''')
        rows = repo._execute(
            'SELECT TRIGGER_NAME FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s '
            'AND TRIGGER_NAME IN (%s,%s)', (repo.config.database, *TRIGGERS), fetch='all')
        existing = {row[0] for row in rows}
        insert = (f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,summary) '
                  f'VALUES(NEW.seq,NEW.namespace,NEW.updated_at,1,{expression("mysql", "NEW.payload")})')
        # 부분적으로 설치된 INSERT 트리거가 구버전 애플리케이션의 쓰기 이후
        # 오래된 요약을 남기지 않도록 UPDATE 트리거를 먼저 설치한다.
        for name, event in zip(TRIGGERS, ('UPDATE', 'INSERT')):
            if name in existing:
                continue
            body = insert if event == 'INSERT' else (
                f'BEGIN DELETE FROM {TABLE} WHERE source_seq=NEW.seq; {insert}; END')
            try:
                repo._execute(f'CREATE TRIGGER {name} AFTER {event} ON pq_pipeline_status FOR EACH ROW {body}')
            except Exception as exc:
                if getattr(exc, 'code', None) != 1359:  # 다른 초기화 작업이 이미 설치했다.
                    raise
    except Exception as exc:
        if getattr(exc, 'code', None) not in OPTIONAL_ERRORS:
            raise
        _disable(repo)
        return
    repo._pipeline_summary_available = True


def available(repo):
    cached = getattr(repo, '_pipeline_summary_available', None)
    if cached is not None:
        return cached
    try:
        row = repo._execute(
            'SELECT EXISTS(SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s) '
            'AND (SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=%s '
            'AND TRIGGER_NAME IN (%s,%s))=2',
            (repo.config.database, TABLE, repo.config.database, *TRIGGERS), fetch='one')
    except Exception as exc:
        if getattr(exc, 'code', None) not in OPTIONAL_ERRORS:
            raise
        _disable(repo)
        return False
    repo._pipeline_summary_available = bool(row and row[0])
    return repo._pipeline_summary_available


def recent(repo, limit):
    validate_limit(limit)
    if not available(repo):
        rows = repo._execute(f"SELECT {expression('mysql')} FROM pq_pipeline_status FORCE INDEX (ix_namespace_seq) "
            "WHERE namespace=%s ORDER BY seq DESC LIMIT %s", (repo.namespace, limit), fetch='all')
        return [summary(row[0]) for row in reversed(rows)]

    # 조인하기 전에 표시 범위를 선택한다. 오래되었거나 누락되었거나 잘못된
    # 요약 때문에 전체 원본 이력을 검사하는 일이 없어야 한다.
    keys = repo._execute('SELECT seq FROM pq_pipeline_status FORCE INDEX (ix_namespace_seq) '
        'WHERE namespace=%s ORDER BY seq DESC LIMIT %s', (repo.namespace, limit), fetch='all')
    if not keys:
        return []
    ids = [row[0] for row in keys]
    placeholders = ','.join('%s' for _ in ids)
    try:
        rows = repo._execute(
            f'SELECT r.seq,m.summary FROM pq_pipeline_status r FORCE INDEX (PRIMARY) '
            f'STRAIGHT_JOIN {TABLE} m ON m.source_seq=r.seq AND m.namespace=r.namespace '
            'AND m.source_updated_at=r.updated_at AND m.version=1 '
            f'WHERE r.namespace=%s AND r.seq IN ({placeholders})', (repo.namespace, *ids), fetch='all')
    except Exception as exc:
        if getattr(exc, 'code', None) not in {1142, 1143, 1146}:
            raise
        _disable(repo)
        rows = []
    found = dict(rows)
    missing = [seq for seq in ids if seq not in found]
    if missing:
        placeholders = ','.join('%s' for _ in missing)
        found.update(repo._execute(
            f"SELECT seq,{expression('mysql')} FROM pq_pipeline_status FORCE INDEX (PRIMARY) "
            f'WHERE namespace=%s AND seq IN ({placeholders})', (repo.namespace, *missing), fetch='all'))
    return [summary(found[seq]) for seq in reversed(ids) if seq in found]


def backfill_page(repo, ids):
    """명시적인 유지보수 전용으로, 누락된 요약을 최대 10개 생성한다.

    원본 잠금으로 직접 SQL을 실행하거나 구버전 프로그램이 쓸 때에도 이 투영과
    일관성을 유지한다. 이미 최신인 요약은 큰 원본 본문에서 다시 투영하지 않는다.
    """
    ids = list(dict.fromkeys(ids))
    if not ids or len(ids) > 10 or any(type(seq) is not int or seq < 1 for seq in ids):
        raise ValueError('처리 요약 보충 범위를 확인하세요.')
    if not available(repo):
        raise ValueError('처리 요약 트리거를 확인할 수 없습니다.')
    placeholders = ','.join('%s' for _ in ids)
    with repo.transaction():
        repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ seq FROM pq_pipeline_status FORCE INDEX (PRIMARY) '
            f'WHERE namespace=%s AND seq IN ({placeholders}) FOR UPDATE', (repo.namespace, *ids), fetch='all')
        rows = repo._execute('SELECT /*+ MAX_EXECUTION_TIME(3000) */ r.seq,r.namespace,r.updated_at,'
            f'{expression("mysql", "r.payload")} FROM pq_pipeline_status r FORCE INDEX (PRIMARY) '
            f'WHERE r.namespace=%s AND r.seq IN ({placeholders}) AND NOT EXISTS '
            f'(SELECT 1 FROM {TABLE} m WHERE m.source_seq=r.seq AND m.namespace=r.namespace '
            'AND m.source_updated_at=r.updated_at AND m.version=1)', (repo.namespace, *ids), fetch='all')
        if rows:
            values = ','.join('(%s,%s,%s,1,%s)' for _ in rows)
            repo._execute(f'INSERT INTO {TABLE}(source_seq,namespace,source_updated_at,version,summary) '
                f'VALUES {values} ON DUPLICATE KEY UPDATE namespace=VALUES(namespace),'
                'source_updated_at=VALUES(source_updated_at),version=1,summary=VALUES(summary)',
                tuple(value for row in rows for value in row))
        return len(rows)
