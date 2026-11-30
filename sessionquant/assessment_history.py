"""주문 판단에 사용하지 않는, 당일 마지막 유효 전략 단계의 작은 표시 기록."""
from datetime import timedelta

from .market.bars import session_bounds
from .models import utc


STAGES = {'TREND_MISSING', 'TREND', 'CORRECTION', 'REBOUND', 'TOO_LONG', 'TOO_DEEP'}


def valid_snapshot(value, symbol, now):
    """원래 평가 시각의 확정봉과 현재 미국 세션을 확인하고 허용된 필드만 반환한다."""
    if not isinstance(value, dict) or value.get('symbol') != symbol:
        return None
    stage = value.get('stage')
    if not isinstance(stage, str) or stage not in STAGES:
        return None
    try:
        now = utc(now)
        evaluated, five, fifteen = (utc(value[key]) for key in ('evaluated_at', 'five_at', 'fifteen_at'))
        bounds = session_bounds(now)
        if not bounds:
            return None
        opened, closed = bounds
        if not opened < fifteen <= five <= evaluated <= now <= closed:
            return None
        elapsed = int((evaluated-opened).total_seconds()//60)
        if (five != opened+timedelta(minutes=elapsed//5*5)
                or fifteen != opened+timedelta(minutes=elapsed//15*15)):
            return None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    return {'symbol':symbol, 'stage':stage, 'evaluated_at':evaluated.isoformat(),
            'five_at':five.isoformat(), 'fifteen_at':fifteen.isoformat()}


def remember_assessment(saved, indicators, previous, now):
    """새 평가의 완전한 입력만 기록한다. 충돌 중인 부분 자료로 과거 단계를 만들지 않는다."""
    symbol = saved['symbol']
    previous = previous if isinstance(previous, dict) else {}
    prior = valid_snapshot(previous.get('last_valid_assessment'), symbol, now)
    try:
        evaluated = utc(saved['evaluated_at'])
        if evaluated > utc(now):
            return None
        if prior and utc(prior['evaluated_at']) > evaluated:
            prior = None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    indicators = indicators if isinstance(indicators, dict) else {}
    progress = saved.get('progress')
    progress = progress if isinstance(progress, dict) else {}
    candidate = valid_snapshot({'symbol':symbol, 'evaluated_at':saved.get('evaluated_at'),
        **{key:progress.get(key) for key in ('stage', 'five_at', 'fifteen_at')}}, symbol, now)
    quality, pattern = indicators.get('data_quality'), indicators.get('strategy_pattern')
    if not candidate or not isinstance(quality, dict) or not isinstance(pattern, dict):
        return prior
    bars = quality.get('strategy_bars')
    if (not isinstance(bars, dict) or bars.get('status') != 'COMPLETE'
            or not isinstance(pattern.get('status'), str) or pattern['status'] not in {'WAITING', 'SIGNAL'}
            or progress.get('entry_history_ready') is not True
            or type(saved.get('strategy_bar_conflicts')) is not int or saved['strategy_bar_conflicts'] != 0):
        return prior
    try:
        if (utc(quality['observed_at']) != evaluated or utc(bars['observed_at']) != evaluated
                or utc(bars['cutoff_at']) != utc(candidate['five_at'])
                or not 0 <= (utc(now)-evaluated).total_seconds() <= 120):
            return prior
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return prior
    return candidate
