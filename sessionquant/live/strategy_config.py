"""모의 전략 설정을 읽되 실제 주문 권한과 장부는 따로 지정한다."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import math
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from ..collectors.common import CapabilityUnavailable
from ..models import symbol_valid, utc
from ..portfolio.models import PortfolioSettings, decimal
from ..session_config import SessionConfig, load_session_config


FIELDS = {'base_config', 'db_path', 'allowed_symbols', 'minimum_amount',
          'eligibility_checked_at', 'eligibility_evidence', 'poll_seconds'}
NEW_YORK = ZoneInfo('America/New_York')


@dataclass(frozen=True)
class LiveStrategyConfig:
    """원본 모의 설정은 수정하지 않고 실계좌 실행에 필요한 값만 덮어쓴다."""

    base: SessionConfig
    db_path: Path
    allowed_symbols: tuple[str, ...]
    minimum_amount: Decimal | None
    eligibility_checked_at: str | None
    eligibility_evidence: str
    order_poll_seconds: float

    environment = 'LIVE_LOCAL'
    database_backend = 'mysql'
    submission_quote_buys = False
    submission_quote_sells = False
    actual_account_monitor_enabled = False

    def __getattr__(self, name):
        return getattr(self.base, name)

    @property
    def settings(self):
        return PortfolioSettings(**self.base.portfolio)

    def configuration_blockers(self, now: datetime, *, amount=None, allocated_equity=None) -> list[str]:
        """확인 목록이 비어 있으면 준비 완료로 취급하지 않는다."""
        now = utc(now)
        allocation = (self.settings.initial_cash if allocated_equity is None
                      else decimal(allocated_equity, nonnegative=True))
        issues = []
        if not self.allowed_symbols:
            issues.append('계좌별 소수점 주문 자격을 확인한 종목 목록 미설정')
        if self.minimum_amount is None:
            issues.append('계좌 최소 주문 금액 미확인')
        elif amount is not None and decimal(amount, positive=True) < self.minimum_amount:
            issues.append('계좌 최소 주문 금액 미달')
        elif self.minimum_amount > allocation * self.settings.initial_weight:
            issues.append('계좌 최소 주문 금액이 초기 신규 주문 한도를 초과함'
                if allocated_equity is None else '계좌 최소 주문 금액이 현재 신규 주문 한도를 초과함')
        try:
            checked = utc(self.eligibility_checked_at)
            # 장전 확인은 같은 미국 날짜의 진입 시간까지 유지한다. 이 근거는
            # 실시간 호가·잔고·수수료 검사와 별개이며 자동 갱신하지 않는다.
            if (not checked <= now <= checked + timedelta(hours=24)
                    or checked.astimezone(NEW_YORK).date() != now.astimezone(NEW_YORK).date()):
                issues.append('계좌별 소수점 주문 자격은 같은 미국 날짜에 확인한 24시간 이내 근거가 필요함')
        except (ValueError, TypeError, AttributeError):
            issues.append('계좌별 소수점 주문 자격 확인 시각 필요')
        if len(self.eligibility_evidence.strip()) < 10:
            issues.append('허용 종목의 계좌별 소수점 지원·주문 조건 확인 근거 필요')
        return issues

    def entry_blockers(self, symbol: str, now: datetime, *, amount=None, allocated_equity=None) -> list[str]:
        """기존 집중 종목 중 자격을 확인한 종목만 매수하며 잔량 청산은 막지 않는다."""
        issues = self.configuration_blockers(now, amount=amount, allocated_equity=allocated_equity)
        if self.allowed_symbols and symbol not in self.allowed_symbols:
            issues.append('실계좌 주문 허용 종목이 아님')
        return issues

    def verify_entry(self, symbol: str, now: datetime, *, amount=None, allocated_equity=None) -> bool:
        issues = self.entry_blockers(symbol, now, amount=amount, allocated_equity=allocated_equity)
        if issues:
            raise CapabilityUnavailable(' / '.join(issues))
        return True

    def validate_activation(self, now: datetime) -> None:
        """운영자가 신규 진입 준비 여부를 점검할 때 사용하는 자격 검사다."""
        issues = self.configuration_blockers(now)
        if issues:
            raise CapabilityUnavailable(' / '.join(issues))


def _relative_path(folder: Path, value, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(label + '은 비어 있지 않은 경로여야 합니다.')
    candidate = Path(value)
    return (candidate if candidate.is_absolute() else folder / candidate).resolve()


def load_live_strategy_config(path: str | Path) -> LiveStrategyConfig:
    path = Path(path).resolve()
    payload = yaml.safe_load(path.read_text(encoding='utf-8'))
    if not isinstance(payload, dict) or set(payload) != FIELDS:
        raise ValueError('실계좌 전략 설정 항목이 다릅니다. 실행 권한은 설정 파일에 저장하지 않습니다.')
    base_path = _relative_path(path.parent, payload['base_config'], 'base_config')
    base = load_session_config(base_path)
    if (base.database_backend != 'mysql' or base.source != 'toss'
            or base.strategy != 'pullback_simple' or base.quote_transport != 'websocket'
            or not base.watchlist_enabled or base.input_path is not None):
        raise ValueError('실계좌는 MySQL·토스 웹소켓·단순 눌림목 운영 설정만 지원합니다.')
    db_path = _relative_path(path.parent, payload['db_path'], 'db_path')
    if db_path == base.db_path.resolve() or 'live' not in db_path.stem.lower() or 'paper' in db_path.stem.lower():
        raise ValueError('모의 장부와 다른 live 전용 DB 경로를 지정하세요.')
    symbols = payload['allowed_symbols']
    if (not isinstance(symbols, list) or len(symbols) > 50
            or any(not isinstance(symbol, str) for symbol in symbols) or len(set(symbols)) != len(symbols)):
        raise ValueError('실계좌 확인 종목은 중복 없는 최대 50개 목록이어야 합니다. 빈 목록은 미설정 상태입니다.')
    for symbol in symbols:
        symbol_valid(symbol)
    minimum = payload['minimum_amount']
    if minimum is not None:
        minimum = decimal(minimum, positive=True)
    checked = payload['eligibility_checked_at']
    if checked is not None and not isinstance(checked, str):
        raise ValueError('자격 확인 시각은 시간대를 포함한 문자열 또는 null이어야 합니다.')
    evidence = payload['eligibility_evidence']
    if not isinstance(evidence, str) or len(evidence) > 1000:
        raise ValueError('자격 확인 근거는 1000자 이하 문자열이어야 합니다.')
    poll = payload['poll_seconds']
    if (type(poll) not in (int, float) or not math.isfinite(poll) or not 2 <= poll <= 30):
        raise ValueError('실계좌 주문 확인 주기는 2~30초여야 합니다.')
    settings = PortfolioSettings(**base.portfolio)
    caps = {'initial_cash': Decimal('100'), 'initial_weight': Decimal('.20'),
            'add_weight': Decimal('.20'), 'max_symbol_weight': Decimal('.40'),
            'max_gross_weight': Decimal('.80'), 'risk_per_symbol': Decimal('.0075'),
            'daily_loss_limit': Decimal('.02'), 'max_positions': 3, 'max_adds': 1}
    if any(getattr(settings, name) > limit for name, limit in caps.items()):
        raise ValueError('이번 실계좌 준비 한도(100달러·3종목·모의 위험 한도)를 초과했습니다.')
    return LiveStrategyConfig(base, db_path, tuple(symbols), minimum, checked, evidence, float(poll))
