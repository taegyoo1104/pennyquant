"""일별 운영 부분집합이며 분봉 확보율이 매매 적격성을 부여하지 않는다."""
from datetime import timedelta
from functools import lru_cache

from ..models import utc
from ..market.history import HistoryStore, history_plan, session_quality
from ..market.bars import session_bounds
from ..scanners.relative_volume import NEW_YORK, _calendar

CONTROL = 'watchlist_history_selection_v1'


@lru_cache(maxsize=32)
def _sessions(day):
    end = day + timedelta(days=14)
    cal = _calendar(day.year, end.year)
    return tuple((str(s.date()), cal.session_open(s).to_pydatetime(),
                  cal.session_close(s).to_pydatetime())
                 for s in cal.sessions_in_range(str(day), str(end)))


def operating_session(now):
    now = utc(now)
    return next(row for row in _sessions(now.astimezone(NEW_YORK).date()) if now < row[2])


def inspect_history(store, symbols, now, *, inspections=None):
    """기본은 읽기 전용이며 런타임은 내용에 결부된 영속 검증 결과를 제공할 수 있다."""
    now = utc(now)
    day, opened, _ = operating_session(now)
    plan = history_plan(opened)
    if inspections is not None:
        inspections.refresh(symbols,plan)
    items = []
    for symbol in dict.fromkeys(symbols):
        problems = []
        complete = 0
        for date, start, end in plan:
            try:
                if inspections is not None:
                    quality,reason = inspections.inspect(store,symbol,date,start,end,now)
                    if reason is None and quality['complete']:
                        complete += 1
                    else:
                        problems.append({'session':date,'reasons':[reason],**quality})
                    continue
                row, bars = store.get(symbol, date)
                visible = [b for b in bars if b.received_at <= now]
                quality = session_quality(visible, start, end)
                invalid = any(not start < b.timestamp <= end or b.timestamp.second or b.timestamp.microsecond
                              for b in visible)
                if row and quality['complete'] and not invalid:
                    complete += 1
                    continue
                reasons = (['history_session_missing'] if not row else
                           ['history_minute_boundary_invalid'] if invalid else
                           ['history_minutes_missing_or_conflicting'])
                problems.append({'session':date, 'reasons':reasons, **quality})
            except (ValueError, TypeError, KeyError, AttributeError):
                problems.append({'session':date, 'reasons':['history_record_invalid']})
        items.append({'symbol':symbol, 'included':bool(plan) and not problems,
                      'complete_sessions':complete, 'required_sessions':len(plan),
                      'problems':problems})
    included = [r['symbol'] for r in items if r['included']]
    if inspections is not None:
        inspections.flush(now)
    return {'session':day, 'session_open':opened.isoformat(), 'checked_at':now.isoformat(), 'known_at':now.isoformat(),
            'required_full_sessions':20, 'session_dates':[r[0] for r in plan],
            'base_symbols':list(dict.fromkeys(symbols)), 'included_symbols':included,
            'base_count':len(items), 'included_count':len(included),
            'excluded_count':len(items)-len(included), 'items':items,
            'coverage_only':True}


class DailyHistorySelection:
    def __init__(self, repo, *, startup_pending=False):
        self.repo = repo
        self.startup_pending = startup_pending
        self.inspections = None
        saved = repo.get_control(CONTROL, {}) or {}
        # 새 프로세스는 개장 전 준비를 다시 확인하며 진행 중인 세션은 고정 상태를 유지한다.
        self.frame = saved if saved.get('frozen') else {}

    def ensure(self, symbols, now):
        now = utc(now)
        bounds = session_bounds(now)
        frame = self.frame
        if (not self.startup_pending and bounds and now >= bounds[1]
                and frame.get('frozen') and frame.get('session') == str(now.astimezone(NEW_YORK).date())
                and utc(frame['checked_at']) <= now):
            # 종료 유예 기간에는 오늘 고정된 운영 선정 결과를 유지한다.
            # 명시적인 이력·과거 데이터 보충 명령은 계속 다음 세션 계획을 사용한다.
            return frame
        day, opened, _ = operating_session(now)
        if self.startup_pending:
            return {'session':day,'session_open':opened.isoformat(),'checked_at':now.isoformat(),
                    'known_at':now.isoformat(),'base_symbols':list(symbols),'base_count':len(symbols),
                    'included_symbols':[],'included_count':0,'excluded_count':len(symbols),
                    'items':[],'frozen':False,'preparing':True,'coverage_only':True}
        frozen = now >= opened
        frame = self.frame
        if (frame.get('session') != day or utc(frame['checked_at']) > now
                or (frozen and not frame.get('frozen'))
                or (not frame.get('frozen') and frame.get('base_symbols') != list(symbols))):
            # 새 판독기는 수집기 시작 이후 확정된 과거 데이터 보충 결과도 읽는다.
            frame = inspect_history(HistoryStore(self.repo), symbols, now,inspections=self.inspections)
            frame['frozen'] = frozen
            self.frame = frame
            with self.repo.transaction():
                self.repo.set_control(CONTROL, frame)
                self.repo.record('pipeline_status', {'id':'watchlist-history:'+now.isoformat(),
                    'kind':'watchlist_history_selection', 'known_at':now.isoformat(), **frame})
        return frame

    def allowed(self, symbols, now):
        if not symbols:
            return []
        frame = self.ensure(symbols, now)
        included = set(frame['included_symbols'])
        # 시총·유니버스 변경으로 구성원을 제외할 수는 있지만 장중에 추가할 수는 없다.
        return [s for s in symbols if s in included]
