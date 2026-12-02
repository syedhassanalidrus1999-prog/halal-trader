"""
Phase 3 — Shariah Trade Guard (hard rules)

Every order from the AI/strategy MUST pass `check_order()` before it reaches the broker.
The AI cannot change these rules. If any rule fails, the order is rejected.

Rules:
  1. Instrument: only common stocks / ETFs (no options, futures, CFDs, warrants)
  2. Account: CASH only (no margin = no interest-bearing borrowing)
  3. SELL: only shares you own (no short selling)
  4. BUY: latest screen must be COMPLIANT and not stale
  5. BUY: total cost must be covered by available cash (no leverage)
  6. BUY: position size limit (risk control, not a Shariah rule)
Plus `find_divestments()`: holdings that became NOT_COMPLIANT must be sold.

Not a fatwa. Have the rules reviewed by a qualified Shariah advisor.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

ALLOWED_INSTRUMENTS = {"STOCK", "ETF"}
ALLOWED_ACCOUNTS = {"CASH"}


@dataclass(frozen=True)
class GuardConfig:
    max_screen_age_days: int = 100          # re-screen at least every quarter
    max_position_fraction: float = 0.20     # max 20% of portfolio value in one stock
    fee_buffer: float = 0.005               # keep 0.5% extra cash for fees/slippage


@dataclass
class Order:
    symbol: str
    side: str                 # "BUY" / "SELL"
    quantity: float
    price: float              # expected/limit price
    instrument: str = "STOCK"
    account_type: str = "CASH"


@dataclass
class Portfolio:
    cash: float
    holdings: dict[str, float] = field(default_factory=dict)    # symbol -> shares
    prices: dict[str, float] = field(default_factory=dict)      # symbol -> last price

    def total_value(self) -> float:
        return self.cash + sum(q * self.prices.get(s, 0.0) for s, q in self.holdings.items())


@dataclass
class ScreenInfo:
    status: str               # COMPLIANT / NOT_COMPLIANT / NEEDS_REVIEW
    screened_on: date


@dataclass
class Decision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


def check_order(order: Order, portfolio: Portfolio, screens: dict[str, ScreenInfo],
                today: Optional[date] = None, cfg: GuardConfig = GuardConfig()) -> Decision:
    today = today or date.today()
    reasons: list[str] = []
    side = order.side.upper()

    if order.instrument.upper() not in ALLOWED_INSTRUMENTS:
        reasons.append(f"instrument '{order.instrument}' not allowed (stocks/ETFs only)")
    if order.account_type.upper() not in ALLOWED_ACCOUNTS:
        reasons.append(f"account '{order.account_type}' not allowed (cash account only, no margin)")
    if order.quantity <= 0 or order.price <= 0:
        reasons.append("quantity and price must be positive")
    if side not in ("BUY", "SELL"):
        reasons.append(f"unknown side '{order.side}'")

    if side == "SELL":
        owned = portfolio.holdings.get(order.symbol, 0.0)
        if order.quantity > owned:
            reasons.append(f"short selling not allowed: selling {order.quantity}, own {owned}")

    if side == "BUY":
        info = screens.get(order.symbol)
        if info is None:
            reasons.append("no screening result — not allowed to buy")
        else:
            if info.status != "COMPLIANT":
                reasons.append(f"screen status is {info.status}")
            age = (today - info.screened_on).days
            if age > cfg.max_screen_age_days:
                reasons.append(f"screening is stale ({age} days old > {cfg.max_screen_age_days})")

        cost = order.quantity * order.price * (1 + cfg.fee_buffer)
        if cost > portfolio.cash:
            reasons.append(f"insufficient cash: need {cost:,.2f}, have {portfolio.cash:,.2f} (no borrowing)")

        total = portfolio.total_value()
        if total > 0:
            current = portfolio.holdings.get(order.symbol, 0.0) * portfolio.prices.get(order.symbol, order.price)
            after = (current + order.quantity * order.price) / total
            if after > cfg.max_position_fraction:
                reasons.append(f"position would be {after:.1%} of portfolio > {cfg.max_position_fraction:.0%}")

    return Decision(allowed=not reasons, reasons=reasons)


def find_divestments(portfolio: Portfolio, screens: dict[str, ScreenInfo]) -> list[Order]:
    """Holdings that are no longer compliant -> SELL orders for the full position.
    NEEDS_REVIEW holdings are not auto-sold; they are reported for human review."""
    orders = []
    for sym, qty in portfolio.holdings.items():
        info = screens.get(sym)
        if qty > 0 and info is not None and info.status == "NOT_COMPLIANT":
            orders.append(Order(symbol=sym, side="SELL", quantity=qty,
                                price=portfolio.prices.get(sym, 0.0) or 0.01))
    return orders


def holdings_needing_review(portfolio: Portfolio, screens: dict[str, ScreenInfo]) -> list[str]:
    return [s for s, q in portfolio.holdings.items()
            if q > 0 and (s not in screens or screens[s].status == "NEEDS_REVIEW")]


if __name__ == "__main__":
    # Small demo
    today = date(2026, 12, 1)
    screens = {
        "DEMO1": ScreenInfo("COMPLIANT", date(2026, 11, 15)),
        "DEMO2": ScreenInfo("NOT_COMPLIANT", date(2026, 11, 15)),
        "DEMO7": ScreenInfo("NEEDS_REVIEW", date(2026, 11, 15)),
    }
    pf = Portfolio(cash=10_000, holdings={"DEMO1": 10, "DEMO2": 5}, prices={"DEMO1": 100, "DEMO2": 50})
    tests = [
        Order("DEMO1", "BUY", 10, 100),
        Order("DEMO2", "BUY", 10, 50),
        Order("DEMO1", "SELL", 50, 100),
        Order("DEMO1", "BUY", 1, 5, instrument="OPTION"),
        Order("DEMO1", "BUY", 5, 100, account_type="MARGIN"),
        Order("DEMO7", "BUY", 5, 100),
    ]
    for o in tests:
        d = check_order(o, pf, screens, today)
        print(f"{o.side:<5}{o.symbol:<7}{o.instrument:<8}{o.account_type:<8}"
              f"{'ALLOW' if d.allowed else 'REJECT':<8}{'; '.join(d.reasons)}")
    print("Divest:", [(o.symbol, o.quantity) for o in find_divestments(pf, screens)])
