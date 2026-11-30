"""선택한 상세 기록 한 건을 인덱스로 읽으며 큰 원문은 전송 전에 제외한다."""
from hashlib import sha256
import json

from ..database.dashboard_projection import decode, expression


SCHEMAS = {
    'market_history_sessions': dict.fromkeys(('id', 'symbol', 'session', 'source', 'price_adjustment', 'bars', 'received_at')),
}
MAX_BYTES = 1024 * 1024


class DetailTooLarge(ValueError):
    """큰 원본은 화면에 전송하지 않고 조회 제한을 알린다."""


def exact_record(repo, kind, record_id, *, schema=None, max_bytes=MAX_BYTES):
    """호출자가 정한 고정 필드만 반환한다. 조회 범위를 넓히는 대체 검색은 하지 않는다."""
    if kind not in {'market_history_sessions', 'orders', 'order_intents', 'signals'}:
        raise ValueError('지원하지 않는 상세 기록입니다.')
    if not isinstance(record_id, str) or not 0 < len(record_id) <= 256:
        raise ValueError('상세 기록 번호를 확인하세요.')
    if not 0 < max_bytes <= MAX_BYTES:
        raise ValueError('상세 기록 크기 한도를 확인하세요.')
    schema = schema or SCHEMAS[kind]
    projection = expression(schema, repo.backend)
    if repo.backend == 'mysql':
        row = repo._execute(
            f'SELECT record_id, CASE WHEN JSON_STORAGE_SIZE(payload)<=%s THEN {projection} ELSE NULL END '
            f'FROM pq_{kind} WHERE namespace=%s AND record_hash=%s LIMIT 1',
            (max_bytes, repo.namespace, sha256(record_id.encode()).digest()), fetch='one')
    else:
        row = repo.db.execute(
            f'SELECT record_id, CASE WHEN length(CAST(payload AS BLOB))<=? THEN {projection} ELSE NULL END '
            f'FROM {kind} WHERE record_id=? LIMIT 1', (max_bytes, record_id)).fetchone()
    if not row or row[0] != record_id:
        return None
    if row[1] is None:
        raise DetailTooLarge('상세 기록이 커서 화면 조회 한도를 넘었어요.')
    # 테스트 대역과 드라이버의 JSON 표현 차이도 공통 투영 해석기로 처리한다.
    raw = row[1]
    if isinstance(raw, (str, bytes)):
        raw = json.loads(raw)
    return decode(raw, schema)
