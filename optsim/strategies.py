"""Multi-leg strategy templates.

A strategy is a set of legs placed together at one snapshot. Strikes sit at fixed steps
from the at-the-money strike (the listed strike nearest the underlying). The step matches
the synthetic ladder, which is $5 apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .data import CALL, PUT
from .portfolio import STOCK

BUY = "BUY"
SELL = "SELL"
STRIKE_STEP = 5.0
SHARES_PER_CONTRACT = 100


@dataclass(frozen=True)
class Leg:
    kind: str  # CALL, PUT or STOCK
    side: str  # BUY or SELL
    offset: int = 0  # strike offset from ATM, in STRIKE_STEP units
    ratio: int = 1  # units per strategy contract (shares per contract for STOCK)
    far: bool = False  # True: trade the next expiry after the chosen one


@dataclass(frozen=True)
class Strategy:
    name: str
    label: str
    legs: Tuple[Leg, ...]


@dataclass(frozen=True)
class ResolvedLeg:
    kind: str
    side: str
    strike: float  # 0.0 for shares
    ratio: int
    far: bool


_DEFS = [
    Strategy("long_call", "Long call", (Leg(CALL, BUY),)),
    Strategy("long_put", "Long put", (Leg(PUT, BUY),)),
    Strategy("short_put", "Short put", (Leg(PUT, SELL),)),
    Strategy("short_call", "Short call", (Leg(CALL, SELL),)),
    Strategy("protective_put", "Protective put", (
        Leg(STOCK, BUY, ratio=SHARES_PER_CONTRACT), Leg(PUT, BUY, -2))),
    Strategy("collar", "Collar", (
        Leg(STOCK, BUY, ratio=SHARES_PER_CONTRACT), Leg(PUT, BUY, -2), Leg(CALL, SELL, 2))),
    Strategy("bull_call_spread", "Bull call spread", (Leg(CALL, BUY, 0), Leg(CALL, SELL, 2))),
    Strategy("bear_put_spread", "Bear put spread", (Leg(PUT, BUY, 0), Leg(PUT, SELL, -2))),
    Strategy("bull_put_credit_spread", "Bull put credit spread", (
        Leg(PUT, SELL, 0), Leg(PUT, BUY, -2))),
    Strategy("bear_call_credit_spread", "Bear call credit spread", (
        Leg(CALL, SELL, 0), Leg(CALL, BUY, 2))),
    Strategy("long_straddle", "Long straddle", (Leg(CALL, BUY, 0), Leg(PUT, BUY, 0))),
    Strategy("short_straddle", "Short straddle", (Leg(CALL, SELL, 0), Leg(PUT, SELL, 0))),
    Strategy("long_strangle", "Long strangle", (Leg(CALL, BUY, 1), Leg(PUT, BUY, -1))),
    Strategy("short_strangle", "Short strangle", (Leg(CALL, SELL, 1), Leg(PUT, SELL, -1))),
    Strategy("long_butterfly", "Long butterfly (calls)", (
        Leg(CALL, BUY, -1), Leg(CALL, SELL, 0, 2), Leg(CALL, BUY, 1))),
    Strategy("short_butterfly", "Short butterfly (calls)", (
        Leg(CALL, SELL, -1), Leg(CALL, BUY, 0, 2), Leg(CALL, SELL, 1))),
    Strategy("iron_butterfly", "Iron butterfly", (
        Leg(CALL, SELL, 0), Leg(PUT, SELL, 0), Leg(CALL, BUY, 2), Leg(PUT, BUY, -2))),
    Strategy("iron_condor", "Iron condor", (
        Leg(PUT, SELL, -1), Leg(PUT, BUY, -2), Leg(CALL, SELL, 1), Leg(CALL, BUY, 2))),
    Strategy("calendar_spread", "Calendar spread (calls)", (
        Leg(CALL, BUY, 0, far=True), Leg(CALL, SELL, 0))),
    Strategy("diagonal_spread", "Diagonal spread (calls)", (
        Leg(CALL, BUY, 0, far=True), Leg(CALL, SELL, 1))),
    Strategy("ratio_call_spread", "1x2 ratio call spread", (
        Leg(CALL, BUY, 0), Leg(CALL, SELL, 2, 2))),
    Strategy("ratio_put_spread", "1x2 ratio put spread", (
        Leg(PUT, BUY, 0), Leg(PUT, SELL, -2, 2))),
]

STRATEGIES: Dict[str, Strategy] = {s.name: s for s in _DEFS}


def resolve(strategy: Strategy, atm: float) -> List[ResolvedLeg]:
    out = []
    for leg in strategy.legs:
        strike = 0.0 if leg.kind == STOCK else atm + leg.offset * STRIKE_STEP
        out.append(ResolvedLeg(leg.kind, leg.side, strike, leg.ratio, leg.far))
    return out


def _describe(leg: Leg) -> str:
    side = "Buy" if leg.side == BUY else "Sell"
    if leg.kind == STOCK:
        what = f"{leg.ratio} shares per contract"
    else:
        strike = "ATM" if leg.offset == 0 else f"ATM{leg.offset * STRIKE_STEP:+.0f}"
        what = f"{leg.kind.lower()} {strike}"
        if leg.ratio != 1:
            what = f"{leg.ratio}x {what}"
    if leg.far:
        what += " (next expiry)"
    return f"{side} {what}"


def list_strategies() -> List[dict]:
    return [
        {"name": s.name, "label": s.label, "legs": [_describe(l) for l in s.legs]}
        for s in _DEFS
    ]


def payoff_at_expiry(
    legs: List[ResolvedLeg],
    spot: float,
    far_value: Optional[Callable[[str, float], float]] = None,
) -> float:
    """Value of one strategy contract at expiry, in dollars, before premiums and share cost.

    Option legs are worth their intrinsic value. A leg marked far is worth far_value(kind,
    strike) per share when that is given, since it still has time left at the near expiry.
    Shares are worth the underlying price.
    """
    total = 0.0
    for leg in legs:
        sign = 1 if leg.side == BUY else -1
        if leg.kind == STOCK:
            total += sign * leg.ratio * spot
            continue
        if leg.far and far_value is not None:
            value = far_value(leg.kind, leg.strike)
        elif leg.kind == CALL:
            value = max(spot - leg.strike, 0.0)
        else:
            value = max(leg.strike - spot, 0.0)
        total += sign * leg.ratio * SHARES_PER_CONTRACT * value
    return total
