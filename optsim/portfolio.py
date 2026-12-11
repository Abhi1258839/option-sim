"""Cash, positions and P&L accounting for one book, plus the margin rule."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, Optional

from .data import CALL, PUT, ContractKey

MULTIPLIER = 100  # shares per standard option contract
STOCK = "STOCK"  # option_type used for shares of the underlying (multiplier 1)


class OrderError(ValueError):
    pass


@dataclass
class Position:
    expiry: Optional[date]
    strike: float
    option_type: str  # CALL, PUT or STOCK
    qty: int  # signed: positive long, negative short
    avg_price: float

    @property
    def key(self) -> ContractKey:
        return (self.expiry, self.strike, self.option_type)

    @property
    def multiplier(self) -> int:
        return 1 if self.option_type == STOCK else MULTIPLIER


@dataclass(frozen=True)
class Fill:
    timestamp: datetime
    key: ContractKey
    side: str
    qty: int
    price: float
    commission: float
    strategy: str


def margin_required(qtys: Dict[ContractKey, int], spot: Optional[float]) -> float:
    """Cash that must back a book of options and shares.

    The worst-case loss of the expiry payoff over every underlying price at or above zero.
    Puts cash-secure at strike x 100, and a put spread needs only its width. If the payoff
    keeps falling as the underlying rises (an uncovered short call), that uncovered
    exposure is secured at 100 x the current underlying per contract.
    """
    legs = []
    slope = 0.0  # payoff change per $1 rise once the price is above every strike
    for key, q in qtys.items():
        if not q:
            continue
        _, strike, opt = key
        if opt == STOCK:
            legs.append((STOCK, 0.0, float(q)))
            slope += q
        else:
            units = q * MULTIPLIER
            legs.append((opt, strike, units))
            if opt == CALL:
                slope += units
    if not legs:
        return 0.0

    def payoff(s: float) -> float:
        total = 0.0
        for opt, strike, units in legs:
            if opt == STOCK:
                total += units * s
            elif opt == CALL:
                total += units * max(s - strike, 0.0)
            else:
                total += units * max(strike - s, 0.0)
        return total

    # The payoff is linear between strikes, so its minimum sits at zero or a strike.
    points = {0.0} | {strike for opt, strike, _ in legs if opt != STOCK}
    worst = min(payoff(p) for p in points)
    if slope < -1e-9:
        if spot is None:
            raise OrderError("Uncovered short calls need an underlying price to size their margin")
        return max(-slope * spot, -worst)
    return max(0.0, -worst)


class Portfolio:
    def __init__(self, starting_cash: float, commission_per_contract: float = 0.65) -> None:
        self.starting_cash = starting_cash
        self.cash = starting_cash
        self.commission = commission_per_contract
        self.positions: Dict[ContractKey, Position] = {}
        self.realized_pnl = 0.0
        self.fees = 0.0

    def trade(
        self,
        ts: datetime,
        key: ContractKey,
        side: str,
        qty: int,
        price: float,
        strategy: str = "",
        commission: Optional[float] = None,
        spot: Optional[float] = None,
        enforce: bool = True,
    ) -> Fill:
        side = side.upper()
        if side not in ("BUY", "SELL"):
            raise OrderError("side must be BUY or SELL")
        if int(qty) != qty or qty <= 0:
            raise OrderError("qty must be a positive whole number")
        if price <= 0:
            raise OrderError("price must be positive")
        if key[2] == STOCK:
            commission = 0.0 if commission is None else commission
        else:
            commission = qty * self.commission if commission is None else commission

        signed = qty if side == "BUY" else -qty
        mult = 1 if key[2] == STOCK else MULTIPLIER
        pos = self.positions.get(key)
        old = pos.qty if pos else 0
        new = old + signed

        if new < 0 and key[2] == STOCK:
            raise OrderError("Short shares are not supported")

        cash_after = self.cash - signed * mult * price - commission
        if enforce:
            qtys = {k: p.qty for k, p in self.positions.items()}
            qtys[key] = new
            if cash_after < margin_required(qtys, spot):
                raise OrderError("Not enough cash to secure this trade")

        realized = -commission
        if old != 0 and (old > 0) != (signed > 0):
            closed = min(abs(signed), abs(old))
            direction = 1 if old > 0 else -1
            realized += (price - pos.avg_price) * closed * mult * direction

        if new == 0:
            avg = 0.0
        elif old == 0 or (old > 0) != (new > 0):
            avg = price
        elif abs(new) > abs(old):
            avg = (pos.avg_price * abs(old) + price * abs(signed)) / abs(new)
        else:
            avg = pos.avg_price

        self.cash = cash_after
        self.realized_pnl += realized
        self.fees += commission
        if new == 0:
            self.positions.pop(key, None)
        else:
            expiry, strike, opt = key[0], key[1], key[2]
            self.positions[key] = Position(expiry, strike, opt, new, avg)

        return Fill(ts, key, side, qty, price, commission, strategy)

    def settle(self, key: ContractKey, settlement_price: float) -> float:
        """Close a position at its settlement value. Returns realized P&L."""
        pos = self.positions.pop(key)
        mult = pos.multiplier
        self.cash += pos.qty * mult * settlement_price
        realized = (settlement_price - pos.avg_price) * pos.qty * mult
        self.realized_pnl += realized
        return realized

    def market_value(self, marks: Dict[ContractKey, float]) -> float:
        return sum(
            p.qty * p.multiplier * marks.get(k, p.avg_price)
            for k, p in self.positions.items()
        )

    def unrealized_pnl(self, marks: Dict[ContractKey, float]) -> float:
        return sum(
            (marks.get(k, p.avg_price) - p.avg_price) * p.qty * p.multiplier
            for k, p in self.positions.items()
        )

    def equity(self, marks: Dict[ContractKey, float]) -> float:
        return self.cash + self.market_value(marks)
