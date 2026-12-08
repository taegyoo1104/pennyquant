"""자금 변경이 빠진 연구 묶음으로 수익률을 재현하지 못하게 한다."""
from ..models import utc
from ..portfolio.capital import _flow_values
from ..portfolio.models import decimal


def _validate_opening(data, *, first):
    """기록 ID의 해시에 포함된 작은 시작 잔고를 확인한다. 구형 자료는 추정하지 않는다."""
    if 'opening_account' not in data:
        return
    opening = data['opening_account']
    if not isinstance(opening, dict) or set(opening) != {'cash', 'equity', 'initial_capital'}:
        raise ValueError('연구 시작 자산의 확인 항목이 올바르지 않습니다.')
    cash = decimal(opening['cash'], '연구 시작 현금', nonnegative=True)
    equity = decimal(opening['equity'], '연구 시작 자산', nonnegative=True)
    initial = decimal(opening['initial_capital'], '연구 최초 자금', positive=True)
    settings = data.get('settings')
    if (not isinstance(settings, dict)
            or initial != decimal(settings.get('initial_cash'), '설정 최초 자금', positive=True)):
        raise ValueError('연구 시작 자산과 설정의 최초 자금이 다릅니다.')
    if data.get('initial_flat') is True and cash != equity:
        raise ValueError('보유가 없는 연구 시작 기록의 현금과 자산이 다릅니다.')
    if first and (cash != initial or equity != initial):
        raise ValueError('최초 자금부터의 연구 기록이 필요합니다. 과거 손익이 반영된 중간 실행만 재생할 수 없습니다.')


class CapitalRecording:
    """전체 장부 대신 작은 순번으로 입출금과 판단 배치의 순서를 검증한다."""

    def __init__(self):
        self.revision = 0
        self.runs = {}
        self.flow_ids = set()
        self.started = False

    def observe(self, row):
        kind, data, run = row['kind'], row['data'], row['run_id']
        if kind not in {'recording_start', 'recording_stop', 'engine_batch', 'capital_flows'}:
            return
        version = data.get('capital_accounting_version')
        if version is not None and (type(version) is not int or version != 1):
            raise ValueError('지원하지 않는 연구 입출금 기록 버전입니다.')
        if kind == 'recording_start':
            revision = data.get('capital_revision', 0)
            if type(revision) is not int or revision < 0:
                raise ValueError('연구 입출금 순번을 확인할 수 없습니다.')
            if not self.started and revision:
                raise ValueError('입출금 이전의 시작 기록이 필요합니다. 이미 자금이 변경된 중간 실행만 재생할 수 없습니다.')
            if revision != self.revision:
                raise ValueError('연구 실행 사이의 입출금 기록이 누락됐습니다.')
            if self.revision and version != 1:
                raise ValueError('입출금 이후의 연구 기록 버전이 누락됐습니다.')
            _validate_opening(data, first=not self.started)
            self.runs[run] = version
            self.started = True
            return
        if kind == 'capital_flows':
            if self.runs.get(run) != 1:
                raise ValueError('입출금 시작 기준이 없는 연구 기록은 재생할 수 없습니다.')
            event_id, _amount, occurred_at = _flow_values(
                data.get('event_id'), data.get('amount'), data.get('occurred_at'))
            if occurred_at != utc(row['available_at']):
                raise ValueError('입출금 적용 시각과 연구 기록 시각이 다릅니다.')
            if event_id in self.flow_ids:
                raise ValueError('같은 입출금 ID가 연구 기록에 중복됐습니다.')
            revision = data.get('capital_revision')
            if type(revision) is not int or revision != self.revision + 1:
                raise ValueError('연구 입출금 순번에 누락 또는 역전이 있습니다.')
            self.flow_ids.add(event_id)
            self.revision = revision
            return
        if self.runs.get(run) == 1:
            revision = data.get('capital_revision')
            if (version != 1 or type(revision) is not int or revision != self.revision):
                raise ValueError('판단 시점까지 적용된 입출금 기록이 누락됐습니다.')


def validate_capital_recording(path):
    """대상 장부를 만들기 전에 기록의 자금 흐름 전체를 확인한다."""
    from .bundle import events
    state, seen = CapitalRecording(), set()
    for row in events(path):
        if row['id'] in seen:
            continue
        seen.add(row['id'])
        state.observe(row)
    return state.revision


def apply_recorded_flow(engine, data, stamp):
    """재생 장부에만 적용하며 원본 계좌의 금액·주문을 변경하지 않는다."""
    event_id, amount, occurred_at = _flow_values(
        data.get('event_id'), data.get('amount'), data.get('occurred_at'))
    repo, broker = engine.repo, engine.broker
    prior = repo.get_record('capital_flows', event_id)
    if prior is not None:
        # 재시작은 커서와 장부를 같은 트랜잭션에서 복구한다. 잔고를 다시 더하지 않는다.
        if (prior.get('amount') != str(amount) or utc(prior.get('occurred_at')) != occurred_at
                or prior.get('capital_revision') != data['capital_revision']):
            raise ValueError('연구 입출금 ID가 저장된 적용 기록과 다릅니다.')
        return
    if data['capital_revision'] != broker.capital.capital_revision + 1:
        raise ValueError('재생 장부와 입출금 적용 순서가 다릅니다.')
    receipt = broker.apply_capital_flow(event_id, amount, occurred_at, history_verified=True)
    # 다른 전략의 재생에서는 평가 자산이 원본과 다를 수 있다. 원본 수익률을 복사하지 않는다.
    from ..portfolio.models import serialize
    repo.record('capital_flows', {'id': event_id, **serialize(receipt),
                                 'mode': 'paper', 'source': 'recorded_replay'})
    broker.capital.prune_receipts(keep=1)
    # 새 전략 판단이나 가상 체결을 추가하지 않고 자금 변경과 커서를 원자적으로 보관한다.
    engine._persist(stamp, engine.exit_manager.snapshot(stamp))
