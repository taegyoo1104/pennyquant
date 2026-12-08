"""복구 JSON에서 대시보드 필드만 읽으며 금융 문자열은 절대 잘라내지 않는다."""
import json


ACCOUNT = {key: None for key in (
    'cash', 'equity', 'reserved_cash', 'realized_pnl', 'day_start_equity', 'positions',
    'session_date', 'exit_intents', 'version')}
ACCOUNT.update(dict.fromkeys((
    'initial_capital', 'net_contributions', 'net_pnl', 'total_return',
    'daily_return', 'daily_pnl', 'return_index', 'capital_revision',
)))
# 자금 이력 전체를 읽지 않고, 요약이 누락된 새 장부를 예전 계산식으로 오인하지 않는다.
ACCOUNT['capital'] = {'capital_revision': None}
ACCOUNT['settings'] = dict.fromkeys(('initial_cash', 'max_positions', 'preferred_positions'))
STATE = {
    **dict.fromkeys(('environment', 'synthetic', 'strategy', 'last_time', 'candidate_selection')),
    **ACCOUNT,
    'account': ACCOUNT,
    'broker': {**ACCOUNT, 'account': ACCOUNT, 'mode': None, 'account_seq': None},
    'portfolio': {**ACCOUNT, 'account': ACCOUNT},
}
ORDER = {**dict.fromkeys(('client_id', 'symbol', 'side', 'reason')),
         'intent': dict.fromkeys(('client_id', 'symbol', 'side', 'reason'))}


def fields(schema, prefix=()):
    for name, children in schema.items():
        path = (*prefix, name)
        yield path, children is not None
        if children is not None:
            yield from fields(children, path)


def expression(schema, backend):
    """타입 태그로 누락된 키와 명시적인 JSON null/false를 구분한다."""
    rows = []
    for path, container in fields(schema):
        # 경로는 위의 고정 스키마에서만 가져오며 사용자 입력은 사용하지 않는다.
        target = '$.' + '.'.join(path)
        value = f"JSON_EXTRACT(payload,'{target}')"
        kind = f"JSON_TYPE({value})" if backend == 'mysql' else f"JSON_TYPE(payload,'{target}')"
        rows.append(f'JSON_ARRAY({kind}' + (')' if container else f',{value})'))
    # SQLite의 함수 인자 한도는 버전·빌드에 따라 127개일 수 있다.
    # 필드만 작은 묶음으로 보내고 복구 이력 전체를 읽는 조회로 대체하지 않는다.
    if len(rows) <= 64:
        return 'JSON_ARRAY(' + ','.join(rows) + ')'
    chunks = ['JSON_ARRAY(' + ','.join(rows[start:start+64]) + ')'
              for start in range(0, len(rows), 64)]
    return "JSON_OBJECT('chunks',JSON_ARRAY(" + ','.join(chunks) + '))'


def decode(raw, schema):
    rows = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    if isinstance(rows, dict):
        # 작은 파이프라인·주문 투영은 기존의 평평한 배열 형식을 계속 사용한다.
        rows = [row for chunk in rows['chunks'] for row in chunk]
    result = {}
    for (path, container), row in zip(fields(schema), rows, strict=True):
        kind = row[0]
        if kind is None:
            continue
        kind = kind.lower()
        parent = result
        for name in path[:-1]:
            parent = parent[name]
        if container:
            if kind not in {'object', 'null'}:
                raise ValueError('대시보드 계좌 기록 형식을 확인하세요.')
            parent[path[-1]] = {} if kind == 'object' else None
        else:
            parent[path[-1]] = kind == 'true' if kind in {'true', 'false'} else row[1]
    return result
