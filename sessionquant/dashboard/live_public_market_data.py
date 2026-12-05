"""공개 시장 상세 화면에 필요한 숫자·시각·고정 상태만 제한해서 읽는다."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic

import streamlit as st

from .live_public_data import _array_query, _count, _execute, _expression, _number, _scalar, _stamp, _symbol

PANELS = ('시세·품질', '거래량 비교', '감시·집중 종목', '매수 판단', '시장 참고', '처리 속도', '분석 이력')
STATES = frozenset({'UNKNOWN', 'GOOD', 'COMPLETE', 'INCOMPLETE', 'CLOSED', 'VERIFIED', 'CALCULATED',
    'UNAVAILABLE', 'INVALID', 'REVISION_PENDING', 'STALE', 'WAITING', 'READY', 'PARTIAL',
    'DELAYED', 'UNKNOWN_LATENCY'})
STRATEGIES = frozenset({'momentum', 'pullback', 'pullback_simple', 'gap_breakout', 'vwap'})
REGIMES = frozenset({'UNKNOWN', 'BULLISH', 'BEARISH', 'NEUTRAL'})


def _boolean(value):
    if value is True or value in ('true', '1'):
        return True
    if value is False or value in ('false', '0'):
        return False
    return None


def _market_cap(value):
    # 큰 기업의 시가총액은 가격·시간 측정값보다 범위가 크다. 통화 환산은 하지 않는다.
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number < Decimal('1e18'):
            return float(number)
    except (InvalidOperation, TypeError, ValueError):
        pass
    return None


def _nonnegative(value):
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _positive(value):
    return _number(value, positive=True)


def _state(value):
    return value if value in STATES else 'UNKNOWN'


def _convert(rows, fields):
    return [{key: converter(_scalar(value)) for (key, _, converter), value in zip(fields, row)} for row in rows]


def _control(repo, name, fields, *, array='$.items', roots=(), limit=50):
    sql, args = _array_query(repo, name, array, tuple(path for _, path, _ in fields), limit=limit,
                            root_fields=tuple(path for _, path, _ in roots))
    return _convert(_execute(repo, sql, args), (*fields, *roots))


def _watchlist(repo):
    fields = (('symbol', '$.ticker', _symbol), ('rank', '$.rank', _count),
        ('market_cap_value', '$.market_cap_value', _market_cap),
        ('market_cap_usd', '$.market_cap_usd', _market_cap),
        ('currency', '$.currency', lambda value: value if value in {'USD', 'KRW'} else None),
        ('operating', '$.operating', _boolean), ('focused', '$.focused', _boolean),
        ('price', '$.last_price', _positive), ('price_at', '$.last_price_at', _stamp),
        ('focus_monitor_until', '$.focus_monitor_until', _stamp),
        ('focus_refresh_pending', '$.focus_refresh_pending', _boolean))
    rows = _control(repo, 'watchlist_dashboard_v1', fields, roots=(('observed_at', '$.updated_at', _stamp),))
    return [row for row in rows if row['symbol']]


def _quality(repo):
    fields = (('symbol', '$.symbol', _symbol), ('status', '$.bars.status', _state),
        ('strategy_status', '$.strategy_bars.status', _state), ('observed_at', '$.observed_at', _stamp),
        ('quote_at', '$.quote_at', _stamp), ('last_closed_at', '$.bars.last_closed_at', _stamp),
        ('missing_minutes', '$.bars.missing_minutes', _count),
        ('conflicting_minutes', '$.bars.conflicting_minutes', _count),
        ('strategy_conflicting_minutes', '$.bars.strategy_conflicting_minutes', _count),
        ('five_count', '$.bars.five_count', _count), ('fifteen_count', '$.bars.fifteen_count', _count),
        ('five_coverage', '$.bars.five_coverage', _nonnegative),
        ('fifteen_coverage', '$.bars.fifteen_coverage', _nonnegative),
        ('receipt_lag_seconds', '$.bars.latest_receipt_lag_seconds', _nonnegative))
    return _control(repo, 'market_data_quality_v1', fields)


def _volume(repo):
    fields = (('symbol', '$.symbol', _symbol), ('status', '$.status', _state),
        ('calculation_status', '$.calculation_status', _state), ('value', '$.value', _nonnegative),
        ('calculated_value', '$.calculated_value', _nonnegative),
        ('complete_sessions', '$.complete_sessions', _count), ('required_sessions', '$.required_sessions', _count),
        ('observed_at', '$.observed_at', _stamp), ('cutoff_at', '$.cutoff_at', _stamp),
        ('current_missing_minutes', '$.current_missing_minutes', _count), ('valid_until', '$.valid_until', _stamp))
    return _control(repo, 'watchlist_rvol_v1', fields)


def _performance(repo):
    from sessionquant.performance import PHASES
    fields = (('phase', '$.phase', lambda value: value if value in PHASES else None),
        ('calls', '$.calls', _count), ('seconds', '$.seconds', _nonnegative),
        ('max_seconds', '$.max_seconds', _nonnegative))
    roots = (('observed_at', '$.latest.observed_at', _stamp),
        ('elapsed_seconds', '$.latest.elapsed_seconds', _nonnegative),
        ('process_cpu_seconds', '$.latest.process_cpu_seconds', _nonnegative))
    rows = _control(repo, 'market_performance_v1', fields, array='$.latest.phases', roots=roots)
    metrics = {name: rows[0][name] for name, _, _ in roots} if rows else {}
    return [{name: row[name] for name, _, _ in fields} for row in rows if row['phase']], metrics


def _history(repo):
    fields = (('symbol', '$.symbol', _symbol), ('observed_at', '$.timestamp', _stamp),
        ('strategy', '$.strategy', lambda value: value if value in STRATEGIES else None),
        ('score', '$.score', _number), ('regime', '$.regime', lambda value: value if value in REGIMES else 'UNKNOWN'))
    mysql = repo.backend == 'mysql'
    table = 'pq_candidates' if mysql else 'candidates'
    columns = ','.join(_expression(repo, 'payload', path, maximum=64) for _, path, _ in fields)
    where, args = ('WHERE namespace=%s', (repo.namespace,)) if mysql else ('', ())
    index = 'FORCE INDEX (ix_namespace_seq)' if mysql else ''
    sql = f'SELECT {columns} FROM {table} {index} {where} ORDER BY seq DESC LIMIT 50'
    return _convert(_execute(repo, sql, args), fields)


def _references(repo):
    from sessionquant.market_reference.contracts import REFERENCE_SYMBOLS
    fields = (('symbol', '$.symbol', lambda value: value if value in REFERENCE_SYMBOLS else None),
        ('observed_at', '$.observed_at', _stamp), ('event_at', '$.event_at', _stamp),
        ('current_price', '$.current_price', _positive), ('previous_close', '$.previous_close', _positive),
        ('day_return_pct', '$.day_return_pct', _number), ('spread_pct', '$.spread_pct', _nonnegative),
        ('quality_status', '$.quality_status', _state))
    mysql = repo.backend == 'mysql'
    if mysql:
        array = "JSON_TABLE(c.payload,'$.items.*' COLUMNS(ord FOR ORDINALITY,item JSON PATH '$')) j"
        source, order, table = 'j.item', 'j.ord', 'pq_controls'
        where, args = 'c.namespace=%s AND c.name=%s', (repo.namespace, 'market_reference_view_v1')
    else:
        array, source, order, table = "json_each(c.payload,'$.items') j", 'j.value', 'j.key', 'controls'
        where, args = 'c.name=?', ('market_reference_view_v1',)
    columns = ','.join(_expression(repo, source, path, maximum=64) for _, path, _ in fields)
    sql = f'SELECT {columns} FROM {table} c LEFT JOIN {array} ON TRUE WHERE {where} ORDER BY {order} LIMIT 50'
    return [row for row in _convert(_execute(repo, sql, args), fields) if row['symbol']]


def _selection(repo, watchlist, now):
    from .assessment_status import assessment_freshness
    from .live_public_data import STAGES
    fields = (('symbol', '$.symbol', _symbol), ('evaluated_at', '$.evaluated_at', _stamp),
        ('stage', '$.progress.stage', lambda value: value if value in STAGES else None),
        ('five_at', '$.progress.five_at', _stamp), ('fifteen_at', '$.progress.fifteen_at', _stamp),
        ('bar_conflicts', '$.bar_conflicts', _count),
        ('strategy_bar_conflicts', '$.strategy_bar_conflicts', _count))
    for index in range(3):
        fields += ((f'check_key_{index}', f'$.checks[{index}].key',
                    lambda value: value if value in {'trend', 'correction', 'rebound'} else None),
                   (f'check_passed_{index}', f'$.checks[{index}].passed', _boolean))
    rows = _control(repo, 'sessionquant_context', fields, array='$.strategy_lab.rows', limit=50)
    scope = {row['symbol']: row for row in watchlist}
    result = []
    for row in rows:
        item = scope.get(row['symbol'])
        if item is None:
            continue
        assessment = {'evaluated_at': row['evaluated_at'], 'progress': {
            'stage': row['stage'], 'five_at': row['five_at'], 'fifteen_at': row['fifteen_at']},
            'bar_conflicts': row['bar_conflicts'], 'strategy_bar_conflicts': row['strategy_bar_conflicts']}
        current = assessment_freshness(assessment, now=now)['current']
        try:
            current = bool(current and item['focused'] and not item['focus_refresh_pending']
                and datetime.fromisoformat(item['focus_monitor_until']) > now
                and 0 <= (now - datetime.fromisoformat(item['observed_at'])).total_seconds() <= 120)
        except (TypeError, ValueError):
            current = False
        record = {name: row[name] for name in ('symbol', 'evaluated_at', 'stage', 'five_at', 'fifteen_at')}
        record.update(current=current, trend=None, correction=None, rebound=None)
        if current:
            for index in range(3):
                if row[f'check_key_{index}']:
                    record[row[f'check_key_{index}']] = row[f'check_passed_{index}']
        else:
            record['stage'] = None
        result.append(record)
    return result


def load_public_market_data(path, *, panel):
    """선택한 구역만 3초 이내에 최대 두 번 조회하며 금융 장부는 열지 않는다."""
    if panel not in PANELS:
        raise ValueError('지원하지 않는 공개 시장 구역입니다.')
    from sessionquant.database.config import database_backend
    from sessionquant.database.dashboard_read import read_budget
    from sessionquant.database.repository import Repository
    from sessionquant.local_env import load_local_env
    result = {'connected': False, 'available': False, 'status': 'UNAVAILABLE', 'loaded': [],
              'rows': [], 'metrics': {}, 'auxiliary': [], 'benchmarks': []}
    repo = None
    deadline = monotonic() + 3
    now = datetime.now(timezone.utc)
    try:
        load_local_env(database_only=True)
        if database_backend() == 'sqlite' and not Path(path).is_file():
            return result
        repo = Repository(path, initialize=False, dashboard=True)
        with read_budget(repo, seconds=max(.001, deadline - monotonic())):
            if panel in {'시장 참고', '처리 속도'}:
                if panel == '처리 속도':
                    result['rows'], result['metrics'] = _performance(repo)
                else:
                    result['rows'] = _references(repo)
                    result['loaded'].append(panel)
                    from .live_public_data import _benchmark_rows, _benchmarks
                    result['benchmarks'] = _benchmarks(_benchmark_rows(repo), now)
                    result['loaded'].append('benchmarks')
            else:
                watchlist = _watchlist(repo)
                result['loaded'].append('watchlist')
                scope = {row['symbol'] for row in watchlist}
                if panel == '감시·집중 종목':
                    result['rows'] = watchlist
                elif panel == '매수 판단':
                    result['rows'] = _selection(repo, watchlist, now)
                else:
                    reader = {'시세·품질': _quality, '거래량 비교': _volume, '분석 이력': _history}[panel]
                    # 보유·미체결 때문에 수집된 종목은 공개 감시 범위에 없으면 내보내지 않는다.
                    result['rows'] = [row for row in reader(repo) if row['symbol'] in scope]
            if panel not in result['loaded']:
                result['loaded'].append(panel)
            result.update(connected=True, available=True, status='READY')
    except Exception:
        # 원문 DB 오류에는 접속값이 있을 수 있어 상태만 남긴다.
        result.update(connected=bool(result['loaded']), available=bool(result['loaded']),
                      status='PARTIAL' if result['loaded'] else 'UNAVAILABLE')
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass
    return result


@st.cache_data(ttl=15, max_entries=40, show_spinner=False)
def _snapshot(path, *, panel, scope):
    return load_public_market_data(path, panel=panel)


def read_public_market_data(path, *, panel):
    from .shared_read import cache_scope
    return _snapshot(str(path), panel=panel, scope=cache_scope(path))
