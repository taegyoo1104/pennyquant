"""실계좌 공개 화면은 시장 정보만 투영하고 금융 장부·원문 로그를 읽지 않는다."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import ipaddress
import json
from pathlib import Path
import re
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

import streamlit as st

PUBLIC_PAGES = ('대시보드', '시장·종목', '전략·백테스트', '매매 내역', '뉴스·LLM', '시스템·설정')
STAGES = frozenset({'DATA_WAIT', 'TREND_MISSING', 'TREND', 'CORRECTION', 'REBOUND', 'TOO_LONG', 'TOO_DEEP'})
BENCHMARKS = ('SPY', 'QQQ', 'SOXX')
MAX_SYMBOLS, MAX_NEWS, MAX_POINTS = 50, 30, 391
SYSTEM_CONTROLS = {'startup_data_warmup_v1': 'warmup', 'session_news_status': 'news',
                   'llm_provider_health': 'llm', 'data_retention_v1': 'retention'}
SYSTEM_STATES = frozenset({'UNKNOWN', 'AVAILABLE', 'UNAVAILABLE', 'DISABLED', 'READY', 'PARTIAL',
    'PENDING', 'RUNNING', 'WAITING', 'WAITING_WATCHLIST', 'RETRY_WAIT', 'COLLECTING', 'WARMUP',
    'COMPLETE', 'FAILED', 'NO_KEY', 'NO_CREDIT', 'AUTH_ERROR', 'RATE_LIMIT', 'TEMPORARY_ERROR'})
SENTIMENTS = frozenset({'POSITIVE', 'NEGATIVE', 'NEUTRAL', 'MIXED', 'UNKNOWN', 'BULLISH', 'BEARISH'})


def _scalar(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8')
    if isinstance(value, str) and value in {'null', 'true', 'false'}:
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _number(value, *, positive=False):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
        if result.is_finite() and abs(result) < Decimal('1e12') and (not positive or result > 0):
            return float(result)
    except (InvalidOperation, TypeError, ValueError):
        pass
    return None


def _stamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return result.astimezone(timezone.utc).isoformat() if result.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _count(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and 0 <= number < Decimal('1e12') and number == number.to_integral_value():
            return int(number)
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


def _symbol(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9.-]{0,14}', value) else None


def _text(value, limit=300):
    from sessionquant.llm.audit import redact
    if not isinstance(value, str):
        return ''
    return ' '.join(redact(value[:limit]).split())[:limit]


def _url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(value)
        host = url.hostname
        if (url.scheme not in {'http', 'https'} or not host or url.username or url.password
                or host.lower() == 'localhost' or '.' not in host):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        from sessionquant.llm.audit import redact
        if redact(url.path) != url.path:
            return None
        # 서명·인증값과 추적값이 있을 수 있는 쿼리와 fragment는 공개하지 않는다.
        return urlunsplit((url.scheme, url.netloc, url.path, '', ''))
    except ValueError:
        return None


def _expression(repo, source, path, *, maximum=128):
    # 경로는 이 모듈의 고정된 허용 목록에서만 만들어진다.
    if not re.fullmatch(r'\$[A-Za-z0-9_.\[\]-]*', path):
        raise ValueError('공개 자료 경로가 올바르지 않습니다.')
    value = f"JSON_EXTRACT({source},'{path}')"
    if repo.backend == 'mysql':
        return f'LEFT(JSON_UNQUOTE({value}),{maximum})'
    return f'SUBSTR({value},1,{maximum})'


def _execute(repo, sql, params):
    if repo.backend == 'mysql':
        return repo._execute(sql, params, fetch='all')
    return repo.db.execute(sql, params).fetchall()


def _array_query(repo, name, path, fields, *, limit, root_fields=(), descending=False):
    """키 하나와 제한된 배열 원소의 지정 필드만 SQL에서 반환한다."""
    mysql = repo.backend == 'mysql'
    table, placeholder = ('pq_controls', '%s') if mysql else ('controls', '?')
    where, params = ((f'c.namespace={placeholder} AND c.name={placeholder}', (repo.namespace, name))
                     if mysql else (f'c.name={placeholder}', (name,)))
    if mysql:
        array = f"JSON_TABLE(c.payload,'{path}[*]' COLUMNS(ord FOR ORDINALITY,item JSON PATH '$')) j"
        item, order = 'j.item', 'j.ord'
    else:
        array = f"json_each(c.payload,'{path}') j"
        item, order = 'j.value', 'CAST(j.key AS INTEGER)'
    columns = [_expression(repo, item, path) for path in fields]
    columns += [_expression(repo, 'c.payload', path) for path in root_fields]
    sql = (f"SELECT {','.join(columns)} FROM {table} c LEFT JOIN {array} ON TRUE WHERE {where} "
           f"ORDER BY {order} {'DESC' if descending else 'ASC'} LIMIT {limit}")
    return sql, params


def _watchlist(repo):
    fields = ('$.ticker', '$.last_price', '$.last_price_at', '$.focused', '$.focus_monitor_until',
              '$.focus_refresh_pending', '$.day_price_base.previous_close', '$.day_price_base.as_of_at',
              '$.day_price_base.known_at', '$.day_price_base.source')
    sql, params = _array_query(repo, 'watchlist_dashboard_v1', '$.items', fields, limit=MAX_SYMBOLS,
                               root_fields=('$.updated_at',))
    return [[_scalar(value) for value in row] for row in _execute(repo, sql, params)]


def _assessments(repo):
    fields = ('$.symbol', '$.progress.stage', '$.evaluated_at', '$.progress.five_at',
              '$.progress.fifteen_at', '$.bar_conflicts', '$.strategy_bar_conflicts')
    sql, params = _array_query(repo, 'sessionquant_context', '$.strategy_lab.rows', fields, limit=20)
    return [[_scalar(value) for value in row] for row in _execute(repo, sql, params)]


def _benchmark_rows(repo):
    parts, params = [], []
    for index, symbol in enumerate(BENCHMARKS):
        # 최근 프로그램은 session_points에 당일/최근 거래일의 최대 391점을 저장한다.
        sql, args = _array_query(repo, 'benchmark_trade_view_v1', '$.session_points.' + symbol,
            ('$[0]', '$[1]', '$[2]'), limit=MAX_POINTS, descending=True,
            root_fields=('$.price_samples.' + symbol + '[0]', '$.price_samples.' + symbol + '[1]'))
        table = 'pq_controls' if repo.backend == 'mysql' else 'controls'
        reference_columns = [_expression(repo, 'r.payload', '$.items.'+symbol+'.'+field)
                             for field in ('previous_close', 'previous_close_at')]
        sql = sql.replace(' FROM '+table+' c ', ','+','.join(reference_columns)+' FROM '+table+' c ', 1)
        match_namespace = 'r.namespace=c.namespace AND ' if repo.backend == 'mysql' else ''
        sql = sql.replace(' LEFT JOIN ', ' LEFT JOIN '+table+' r ON '+match_namespace+
                          "r.name='market_reference_view_v1' LEFT JOIN ", 1)
        parts.append(f'SELECT {index} AS benchmark_index, p.* FROM ({sql}) p')
        params.extend(args)
    return [[_scalar(value) for value in row] for row in _execute(repo, ' UNION ALL '.join(parts), tuple(params))]


def _news(repo):
    mysql = repo.backend == 'mysql'
    table = 'pq_news_events' if mysql else 'news_events'
    fields = ('$.title', '$.published_at', '$.url', '$.symbols')
    maxima = (512, 64, 2048, 512)
    columns = [_expression(repo, 'payload', path, maximum=limit) for path, limit in zip(fields, maxima)]
    where, params = ('WHERE namespace=%s', (repo.namespace,)) if mysql else ('', ())
    index = 'FORCE INDEX (ix_namespace_seq)' if mysql else ''
    sql = f"SELECT {','.join(columns)} FROM {table} {index} {where} ORDER BY seq DESC LIMIT {MAX_NEWS}"
    result = []
    for title, at, link, symbols in _execute(repo, sql, params):
        title, at, link, symbols = map(_scalar, (title, at, link, symbols))
        if not isinstance(title, str) or not title.strip():
            continue
        try:
            symbols = json.loads(symbols) if isinstance(symbols, str) else symbols
        except ValueError:
            symbols = []
        result.append({'title': _text(title), 'published_at': _stamp(at), 'url': _url(link),
                       'symbols': [s for value in symbols[:10] if (s := _symbol(value))] if isinstance(symbols, list) else []})
    return result


def _analyses(repo):
    """기사 원문과 판단 이유를 읽지 않고 기업 뉴스의 분류 결과만 가져온다."""
    mysql = repo.backend == 'mysql'
    table = 'pq_news_analysis' if mysql else 'news_analysis'
    fields = ('$.ticker', '$.sentiment', '$.analyzed_at', '$.primary_verified')
    columns = [_expression(repo, 'payload', path, maximum=64) for path in fields]
    where, params = ('WHERE namespace=%s', (repo.namespace,)) if mysql else ('', ())
    index = 'FORCE INDEX (ix_namespace_seq)' if mysql else ''
    sql = f"SELECT {','.join(columns)} FROM {table} {index} {where} ORDER BY seq DESC LIMIT {MAX_NEWS}"
    result = []
    for symbol, sentiment, at, verified in _execute(repo, sql, params):
        symbol, sentiment, at, verified = map(_scalar, (symbol, sentiment, at, verified))
        if not _symbol(symbol):
            continue
        sentiment = sentiment.upper() if isinstance(sentiment, str) else None
        result.append({'symbol': symbol, 'sentiment': sentiment if sentiment in SENTIMENTS else 'UNKNOWN',
                       'analyzed_at': _stamp(at), 'verified': verified is True or verified == '1'})
    return result


def _system(repo):
    """고정된 네 가지 운영 상태에서 공개 가능한 단일 값만 읽는다."""
    mysql = repo.backend == 'mysql'
    table, placeholder = ('pq_controls', '%s') if mysql else ('controls', '?')
    fields = ('status', 'code', 'updated_at', 'finished_at', 'scanned', 'deleted')
    columns = []
    for name in fields:
        path = '$.' + name
        expression = _expression(repo, 'payload', path, maximum=64)
        if name in {'scanned', 'deleted'}:
            # SQLite의 JSON 불리언은 정수 1/0으로 변환되므로 원래 숫자 형식인지 먼저 확인한다.
            typed = (f"JSON_TYPE(JSON_EXTRACT(payload,'{path}')) IN ('INTEGER','DOUBLE','DECIMAL')"
                     if mysql else f"JSON_TYPE(payload,'{path}') IN ('integer','real')")
            expression = f'CASE WHEN {typed} THEN {expression} ELSE NULL END'
        columns.append(expression)
    names = ','.join([placeholder] * len(SYSTEM_CONTROLS))
    where = f'name IN ({names})'
    params = tuple(SYSTEM_CONTROLS)
    if mysql:
        where = 'namespace=%s AND ' + where
        params = (repo.namespace, *params)
    sql = f"SELECT name,{','.join(columns)} FROM {table} WHERE {where} LIMIT {len(SYSTEM_CONTROLS)}"
    result = {}
    for name, *values in _execute(repo, sql, params):
        name = _scalar(name)
        if name not in SYSTEM_CONTROLS:
            continue
        status, code, updated, finished, scanned, deleted = map(_scalar, values)
        result[SYSTEM_CONTROLS[name]] = {
            'status': status if status in SYSTEM_STATES else 'UNKNOWN',
            'code': code if code in SYSTEM_STATES else 'UNKNOWN',
            'updated_at': _stamp(updated), 'finished_at': _stamp(finished),
            'scanned': _count(scanned), 'deleted': _count(deleted)}
    return result


def _focus(watchlist, assessments, now):
    from .assessment_status import assessment_freshness
    from .instrument_names import KOREAN_NAMES
    by_symbol = {}
    for symbol, stage, evaluated, five, fifteen, conflicts, strategy_conflicts in assessments:
        if not _symbol(symbol):
            continue
        def count(value):
            try:
                return int(value) if value is not None and 0 <= int(value) <= 10000 else None
            except (ValueError, TypeError):
                return None
        saved = {'evaluated_at': _stamp(evaluated), 'progress': {
            'stage': stage if stage in STAGES else None, 'five_at': _stamp(five), 'fifteen_at': _stamp(fifteen)},
            'bar_conflicts': count(conflicts), 'strategy_bar_conflicts': count(strategy_conflicts)}
        fresh = assessment_freshness(saved, now=now)
        by_symbol[symbol] = (saved['progress']['stage'] if fresh['current'] else None, saved['evaluated_at'])
    rows, seen, updated = [], set(), None
    for symbol, price, price_at, focused, monitor, refreshing, previous, previous_at, known_at, source, published in watchlist:
        symbol = _symbol(symbol)
        if symbol is None or symbol in seen:
            continue
        seen.add(symbol)
        stamp = _stamp(price_at)
        value = _number(price, positive=True)
        if stamp is None or datetime.fromisoformat(stamp) > now:
            stamp, value = None, None
        published = _stamp(published)
        if published is not None and datetime.fromisoformat(published) <= now:
            updated = max(updated or published, published)
        is_focus = str(focused).lower() in {'1', 'true'}
        stage, evaluated = by_symbol.get(symbol, (None, None))
        monitor = _stamp(monitor)
        if (not is_focus or str(refreshing).lower() in {'1', 'true'} or monitor is None
                or datetime.fromisoformat(monitor) <= now or published is None
                or not 0 <= (now - datetime.fromisoformat(published)).total_seconds() <= 120):
            stage = None
        change = None
        previous, previous_at = _number(previous, positive=True), _stamp(previous_at)
        known_at = _stamp(known_at)
        if (value is not None and previous is not None and previous_at and known_at and stamp
                and source == 'toss:MARKET_TRADING_AMOUNT:1d'
                and datetime.fromisoformat(previous_at) <= datetime.fromisoformat(known_at) <= now):
            from zoneinfo import ZoneInfo
            ny = ZoneInfo('America/New_York')
            if (datetime.fromisoformat(previous_at).astimezone(ny).date()
                    == datetime.fromisoformat(stamp).astimezone(ny).date()):
                change = _number((Decimal(str(value)) / Decimal(str(previous)) - 1) * 100)
        rows.append({'symbol': symbol, 'name': KOREAN_NAMES.get(symbol, ''), 'price': value,
            'price_at': stamp, 'price_kind': '관측가', 'change_pct': change, 'focused': is_focus,
            'stage': stage, 'evaluated_at': evaluated})
    return rows, updated


def _benchmarks(rows, now):
    result = {index: {'symbol': symbol, 'price': None, 'price_at': None, 'points': [], 'segments': [], 'reference': None, 'change_pct': None}
              for index, symbol in enumerate(BENCHMARKS)}
    samples = {index: [] for index in result}
    references = {}
    for index, millis, price, segment, latest_ms, latest_price, previous, previous_at in rows:
        row = result[index]
        references[index] = (_number(previous, positive=True), _stamp(previous_at))
        try:
            if millis is not None and _number(price, positive=True) is not None:
                at = datetime.fromtimestamp(int(millis) / 1000, timezone.utc)
                if at <= now:
                    samples[index].append((int(millis), _number(price, positive=True), _count(segment)))
            if latest_ms is not None and _number(latest_price, positive=True) is not None:
                at = datetime.fromtimestamp(int(latest_ms) / 1000, timezone.utc)
                if at <= now:
                    row['price'], row['price_at'] = _number(latest_price, positive=True), at.isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    for index, row in result.items():
        ordered = sorted(samples[index], key=lambda sample: sample[0])[-MAX_POINTS:]
        row['points'] = [[millis, price] for millis, price, _ in ordered]
        row['segments'] = [segment for _, _, segment in ordered]
        if row['price'] is None and row['points']:
            ms, price = row['points'][-1]
            row['price'], row['price_at'] = price, datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        previous, previous_at = references.get(index, (None, None))
        if previous is not None and previous_at and row['price_at']:
            from .home_benchmarks import _previous_day, NY
            at, prior_at = datetime.fromisoformat(row['price_at']), datetime.fromisoformat(previous_at)
            if prior_at <= at <= now and prior_at.astimezone(NY).date() == _previous_day(at):
                row['reference'] = previous
                row['change_pct'] = _number((Decimal(str(row['price']))/Decimal(str(previous))-1)*100)
    return list(result.values())


def load_public_data(path, *, page='대시보드'):
    """금융 장부·계좌 상태·로그·AI 브리핑을 조회하지 않는 3초/3쿼리 공개 계획."""
    if page not in PUBLIC_PAGES:
        raise ValueError('지원하지 않는 공개 화면입니다.')
    result = {'connected': False, 'available': False, 'updated_at': None, 'focus': [],
              'benchmarks': [], 'news': [], 'analyses': [], 'system': {}, 'loaded': [], 'status': 'UNAVAILABLE'}
    if page == '매매 내역':
        return {**result, 'available': True, 'status': 'STATIC'}
    from sessionquant.local_env import load_local_env
    from sessionquant.database.config import database_backend
    from sessionquant.database.repository import Repository
    from sessionquant.database.dashboard_read import read_budget
    load_local_env(database_only=True)
    repo = None
    completed = 0
    now = datetime.now(timezone.utc)
    deadline = monotonic() + 3
    try:
        if database_backend() == 'sqlite' and not Path(path).is_file():
            return result
        repo = Repository(path, initialize=False, dashboard=True)
        with read_budget(repo, seconds=max(.001, deadline - monotonic())):
            if page == '뉴스·LLM':
                result['news'] = _news(repo)
                result['loaded'].append('news')
                completed += 1
                result['analyses'] = _analyses(repo)
                result['loaded'].append('analyses')
                completed += 1
            elif page == '시스템·설정':
                result['system'] = _system(repo)
                result['loaded'].append('system')
                completed += 1
            else:
                watchlist = _watchlist(repo)
                rows, updated = _focus(watchlist, [], now)
                result['focus'], result['updated_at'] = rows, updated
                result['loaded'].append('watchlist')
                completed += 1
                rows, updated = _focus(watchlist, _assessments(repo), now)
                result['focus'], result['updated_at'] = rows, updated
                result['loaded'].append('assessments')
                completed += 1
                if page in {'대시보드', '시장·종목'}:
                    result['benchmarks'] = _benchmarks(_benchmark_rows(repo), now)
                    result['loaded'].append('benchmarks')
            result.update(connected=True, available=True, status='READY')
    except Exception:
        # 오류 메시지에 DSN·인증값·원문 응답이 있어도 공개 DTO에는 넣지 않는다.
        result.update(connected=bool(completed), available=bool(completed),
                      status='PARTIAL' if completed else 'UNAVAILABLE')
    finally:
        if repo is not None:
            try:
                repo.close()
            except Exception:
                pass
    return result


@st.cache_data(ttl=15, max_entries=20, show_spinner=False)
def _snapshot(path, *, page, scope):
    return load_public_data(path, page=page)


def read_public_data(path, *, page='대시보드'):
    """장부·환경·네임스페이스가 다른 익명 방문자 캐시를 섞지 않는다."""
    from .shared_read import cache_scope
    return _snapshot(str(path), page=page, scope=cache_scope(path))
