"""구형 정수주 백테스트에만 입출금 원장과 손익 설명을 연결한다."""
from decimal import Decimal

from ..portfolio.capital import CapitalLedger
from ..trading.order_manager import PaperOrderManager


class CapitalBacktestManager(PaperOrderManager):
    def __init__(self, settings, account):
        super().__init__(settings, account)
        self.capital_ledger = CapitalLedger(Decimal(str(settings.initial_cash)))
        self.capital_day_start_equity = Decimal(str(account.day_start_equity))

    def roll_day(self, now):
        previous = self._day
        super().roll_day(now)
        if self._day != previous:
            self.capital_ledger.start_day(Decimal(str(self.account.equity)))
            self.capital_day_start_equity = Decimal(str(self.account.equity))

    def halt(self, reason):
        existing = {row['id'] for row in self.alerts}
        super().halt(reason)
        summary = self.capital_ledger.summary(Decimal(str(self.account.equity)), self.capital_day_start_equity)
        for row in self.alerts:
            if row['id'] in existing:
                continue
            # 위험 비교용 가상 기준액과 실제 일간 달러 손익을 혼동하지 않는다.
            row.update(day_pnl=float(summary['daily_pnl']),
                       day_start_equity=float(self.capital_day_start_equity),
                       risk_reference_equity=self.account.day_start_equity)
            row['details'].update(day_pnl=float(summary['daily_pnl']),
                day_start_equity=float(self.capital_day_start_equity),
                risk_reference_equity=self.account.day_start_equity,
                drawdown_pct=float(max(Decimal(0), -summary['daily_return']))
                    if summary['daily_return'] is not None else None)
