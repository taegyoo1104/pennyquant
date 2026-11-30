"""보수적인 USD 주문 비용 추정과 순수익률 기준 청산 가격.

2026-11-13에 확인한 Toss API 공개 수수료표:
https://home.tossinvest.com/ko/open-api
매수·매도 각각 0.1%이며, 주문의 총 체결 금액이 $10 이하면 수수료를 면제한다.
https://corp.tossinvest.com/ko/faq (검색: 수수료)
미국 주식 매도에는 SEC 수수료 0.00206%, 최소 $0.01을 추가한다. 추정 비용은
센트 단위로 올림하며 실제 브로커의 반올림 방식, 계좌 할인, 향후 요율 변경에
따라 달라질 수 있다. TAF는 Toss의 추가 비용으로 가정하지 않고 설정으로 지정한다.
환전 비용과 연간 양도소득세는 주문별 비용에 포함하지 않는다.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
import math

from ..config.settings import Settings


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


@dataclass(frozen=True)
class FeeSchedule:
    settings: Settings

    def charge(self, side: str, notional: float, qty: int) -> float:
        if side not in {"buy", "sell"}:
            raise ValueError("fee side must be buy or sell")
        if not math.isfinite(notional) or notional < 0 or not isinstance(qty, int) or isinstance(qty, bool) or qty < 0:
            raise ValueError("fee inputs must be finite nonnegative notional and whole quantity")
        if notional == 0 or qty == 0:
            return 0.0
        s = self.settings
        if s.fee_model == "legacy":
            return round(notional * s.fee_bps / 10_000, 10)
        amount = Decimal(str(round(notional, 8)))
        bps = s.commission_buy_bps if side == "buy" else s.commission_sell_bps
        commission = Decimal("0") if amount <= Decimal(str(s.commission_free_notional)) else _money(amount * Decimal(str(bps)) / 10000)
        regulatory = Decimal("0")
        if side == "sell":
            if s.sell_regulatory_bps or s.sell_regulatory_min:
                regulatory += _money(max(amount * Decimal(str(s.sell_regulatory_bps)) / 10000,
                                         Decimal(str(s.sell_regulatory_min))))
            if s.sell_per_share_fee:
                per_share = Decimal(qty) * Decimal(str(s.sell_per_share_fee))
                if s.sell_per_share_max:
                    per_share = min(per_share, Decimal(str(s.sell_per_share_max)))
                regulatory += _money(per_share)
        return float(commission + regulatory)

    def proceeds(self, bid: float, qty: int) -> float:
        price = bid * (1 - self.settings.slippage_bps / 10_000)
        notional = price * qty
        return notional - self.charge("sell", notional, qty)

    def exit_levels(self, entry_price: float, qty: int, entry_fee: float) -> tuple[float, float]:
        """수수료와 불리한 매도 슬리피지 추정치를 차감한 매수호가 기준 발동 가격.

        발동 가격은 보장된 체결 가격이 아니다. 갭·거래 정지로 손절 예산을
        초과할 수 있다. 순손익 기준값은 실제 체결 비용으로 계산한다.
        """
        s = self.settings
        if s.exit_price_policy == "gross":
            return entry_price * (1 - s.stop_pct), entry_price * (1 + s.take_profit_pct)
        if (not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0
                or not math.isfinite(entry_price) or entry_price <= 0
                or not math.isfinite(entry_fee) or entry_fee < 0):
            raise ValueError("positive entry price and quantity required")
        basis = entry_price * qty + entry_fee

        def solve(required: float) -> float:
            low, high = 0.0, max(entry_price * 2, (required + 1) / qty * 2)
            while self.proceeds(high, qty) < required:
                high *= 2
            for _ in range(80):
                mid = (low + high) / 2
                if self.proceeds(mid, qty) < required:
                    low = mid
                else:
                    high = mid
            # 순손실 조건은 더 일찍 발동할 수 있으며 순이익 조건은 비용을 충당한 후에만 발동한다.
            return float(_money(Decimal(str(high))))

        return solve(basis * (1 - s.stop_pct)), solve(basis * (1 + s.take_profit_pct))

    def breakeven_bid(self, entry_price: float, qty: int, entry_fee: float | None = None) -> float:
        """청산 예상 금액으로 진입 비용을 충당할 수 있는 최소 센트 단위 매수호가."""
        if (not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0
                or not math.isfinite(entry_price) or entry_price <= 0
                or (entry_fee is not None and (not math.isfinite(entry_fee) or entry_fee < 0))):
            raise ValueError("finite positive entry price, whole quantity and nonnegative fee required")
        fee = self.charge("buy", entry_price * qty, qty) if entry_fee is None else entry_fee
        required = entry_price * qty + fee
        low, high = entry_price, entry_price * 2 + 1
        for _ in range(80):
            mid = (low + high) / 2
            if self.proceeds(mid, qty) < required:
                low = mid
            else:
                high = mid
        return float(_money(Decimal(str(high))))
