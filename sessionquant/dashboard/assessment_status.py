"""저장된 평가와 확정봉 시각만으로 화면의 판단 대기 사유를 구분한다."""
from datetime import timedelta

from ..models import utc
from .time_display import timestamp


def _stamp(value, now):
    try:
        stamp = utc(value)
        return stamp if stamp <= now else None
    except (TypeError, ValueError, AttributeError, OverflowError):
        return None


def assessment_records(assessments):
    """이전 저장 형식의 빈 값·잘못된 행이 다른 종목의 표시를 막지 않게 한다."""
    rows = assessments.get('rows') if isinstance(assessments, dict) else None
    if not isinstance(rows, (list, tuple)):
        return {}
    return {row['symbol']: row for row in rows if isinstance(row, dict)
            and isinstance(row.get('symbol'), str) and row['symbol']}


def previous_valid_assessment(saved, focus, *, now):
    """현재 집중 시작 이후 실제로 저장한 당일 과거 평가만 표시한다."""
    from ..assessment_history import valid_snapshot
    snapshot = valid_snapshot(saved.get('last_valid_assessment'), focus.get('ticker'), now)
    if snapshot is None:
        return None
    try:
        if not utc(focus['focus_since']) <= utc(snapshot['evaluated_at']) <= utc(saved['evaluated_at']) <= utc(now):
            return None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    return snapshot


def assessment_freshness(saved, *, now, max_age=120):
    """수집 원인을 추측하지 않으며 과거 통과 단계를 현재 결과로 되살리지 않는다."""
    now = utc(now)
    saved = saved if isinstance(saved, dict) else {}
    progress = saved.get('progress')
    progress = progress if isinstance(progress, dict) else {}
    evaluated = _stamp(saved.get('evaluated_at'), now)
    five, fifteen = (_stamp(progress.get(key), now) for key in ('five_at', 'fifteen_at'))
    if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or not 0 < max_age <= 120:
        max_age = 120
    result = {
        'current': False,
        'evaluation_label': '최근 판단 '+timestamp(evaluated) if evaluated else '판단 시각 미확인' if saved else '아직 판단 기록 없음',
        'five_label': timestamp(five), 'fifteen_label': timestamp(fifteen),
    }

    def waiting(code, title, explanation):
        return {**result, 'code': code, 'title': title, 'explanation': explanation}

    if not saved:
        return waiting('NO_ASSESSMENT', '분석 기록 대기', '이 종목의 전략 평가 기록이 아직 없어요.')
    if evaluated is None:
        return waiting('EVALUATION_TIME_UNKNOWN', '판단 시각 미확인', '평가 시각을 확인할 수 없어 현재 단계는 표시하지 않아요.')
    age = (now-evaluated).total_seconds()
    if age > max_age:
        elapsed = '1분 미만' if age < 60 else f'{int(age//60)}분'
        return waiting('EVALUATION_STALE', '분석 갱신 지연',
                       f'마지막 평가 후 {elapsed} 동안 새 판단 기록이 없어요. 시세 수신과 전략 판단은 별도예요.')
    conflicts = saved.get('strategy_bar_conflicts')
    # 새 확정 5분봉 이후 수집 중인 분봉의 충돌로 현재 전략 단계를 숨기지 않는다.
    # 구버전·잘못된 범위 정보는 기존 충돌 근거를 보수적으로 유지한다.
    if type(conflicts) is not int or conflicts < 0:
        conflicts = saved.get('bar_conflicts')
    if type(conflicts) is int and conflicts > 0:
        return waiting('BAR_CONFLICT', '분봉 값 충돌', '같은 분봉의 값이 달라 재확인이 필요해요. 확인 전 매수는 보류해요.')
    if five is None or fifteen is None:
        if progress.get('stage') == 'DATA_WAIT':
            return waiting('BARS_INCOMPLETE', '분봉 준비 중', '최근 평가에서 전략을 판단할 확정봉 자료가 부족했어요.')
        return waiting('BAR_TIME_UNKNOWN', '분봉 기준 미확인', '평가에 사용한 확정봉 시각이 없어 현재 단계를 확인할 수 없어요.')
    if not fifteen <= five <= evaluated:
        return waiting('BAR_TIME_INVALID', '판단 자료 확인 필요', '평가 시각과 분봉 기준이 맞지 않아 현재 단계는 표시하지 않아요.')
    boundary = now.replace(second=0, microsecond=0)
    expected_five = boundary-timedelta(minutes=now.minute % 5)
    expected_fifteen = boundary-timedelta(minutes=now.minute % 15)
    if five != expected_five or fifteen != expected_fifteen:
        return waiting('BAR_UPDATE_WAIT', '새 확정봉 대기', '최근 평가에 새 5분·15분 확정봉이 아직 반영되지 않았어요.')
    return {**result, 'current': True, 'code': 'CURRENT', 'title': '최신 판단', 'explanation': '최근 확정봉으로 평가했어요.'}
