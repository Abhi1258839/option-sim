"""Single-trade options backtest on the existing hourly dataset.

It runs apart from the account simulator: it only reads the dataset. Every hour from
entry to expiry it reads the underlying, prices each leg with Black-Scholes at the
listed implied volatility, updates Greeks and P&L, and applies the risk rules. If no rule
fires, the position settles at expiry at its intrinsic payoff. Nothing looks ahead: each
hour uses only that hour's snapshot.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from .data import CALL, CLOSE_TIME, PUT, SECONDS_PER_YEAR, Dataset
from .portfolio import OrderError

MULTIPLIER = 100

STRATEGIES = {
    "long_call": "Long call",
    "long_put": "Long put",
    "bull_call_debit": "Bull call debit spread",
    "bear_put_debit": "Bear put debit spread",
    "iron_condor": "Iron condor",
}


# ----- Black-Scholes ---------------------------------------------------------

def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def intrinsic(kind: str, spot: float, strike: float) -> float:
    return max(spot - strike, 0.0) if kind == CALL else max(strike - spot, 0.0)


def bs_price(kind: str, s: float, k: float, t: float, r: float, q: float, sigma: float) -> float:
    """Black-Scholes price per share. t in years. At or after expiry it is intrinsic."""
    if t <= 0 or sigma <= 0:
        return intrinsic(kind, s, k)
    sq = sigma * math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / sq
    d2 = d1 - sq
    if kind == CALL:
        return s * math.exp(-q * t) * _cdf(d1) - k * math.exp(-r * t) * _cdf(d2)
    return k * math.exp(-r * t) * _cdf(-d2) - s * math.exp(-q * t) * _cdf(-d1)


def bs_greeks(kind: str, s: float, k: float, t: float, r: float, q: float, sigma: float) -> dict:
    """Per share: delta, gamma, theta per calendar day, vega per 1 vol point."""
    if t <= 0 or sigma <= 0:
        itm = (s > k) if kind == CALL else (s < k)
        delta = (1.0 if kind == CALL else -1.0) if itm else 0.0
        return {"delta": delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    sq = sigma * math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / sq
    d2 = d1 - sq
    eq, er, pdf = math.exp(-q * t), math.exp(-r * t), _pdf(d1)
    gamma = eq * pdf / (s * sq)
    vega = s * eq * pdf * math.sqrt(t) / 100.0
    decay = -s * eq * pdf * sigma / (2.0 * math.sqrt(t))
    if kind == CALL:
        delta = eq * _cdf(d1)
        theta = decay - r * k * er * _cdf(d2) + q * s * eq * _cdf(d1)
    else:
        delta = -eq * _cdf(-d1)
        theta = decay + r * k * er * _cdf(-d2) - q * s * eq * _cdf(-d1)
    return {"delta": delta, "gamma": gamma, "theta": theta / 365.0, "vega": vega}


# ----- configuration and legs -------------------------------------------------

@dataclass(frozen=True)
class TradeConfig:
    entry: datetime
    expiry: date
    strategy: str = "long_call"
    offset_pct: float = 0.0  # strike = underlying x (1 + offset / 100)
    capital: float = 100_000.0
    sizing_mode: str = "percent"  # "percent" of capital at risk, or fixed "contracts"
    sizing_value: float = 10.0
    stop_loss_pct: Optional[float] = 50.0  # percent of capital at risk
    take_profit_pct: Optional[float] = 100.0
    trailing_stop_pct: Optional[float] = None
    time_exit_hours: Optional[float] = None  # exit when this close to expiry
    commission: float = 0.65  # per contract per leg, each fill
    slippage: float = 0.05  # per share, against you on each fill
    width_pct: float = 5.0  # spread width as percent of the entry price


@dataclass(frozen=True)
class Leg:
    kind: str
    side: int  # +1 long, -1 short
    strike: float

    @property
    def label(self) -> str:
        return f"{'Long' if self.side > 0 else 'Short'} {self.kind.lower()} {self.strike:.2f}"


def build_legs(strategy: str, spot: float, offset_pct: float, width_pct: float) -> List[Leg]:
    k0 = spot * (1 + offset_pct / 100.0)
    w = spot * width_pct / 100.0
    if strategy == "long_call":
        return [Leg(CALL, 1, k0)]
    if strategy == "long_put":
        return [Leg(PUT, 1, k0)]
    if strategy == "bull_call_debit":
        return [Leg(CALL, 1, k0), Leg(CALL, -1, k0 + w)]
    if strategy == "bear_put_debit":
        return [Leg(PUT, 1, k0), Leg(PUT, -1, k0 - w)]
    if strategy == "iron_condor":
        kc = spot * (1 + abs(offset_pct) / 100.0)
        kp = spot * (1 - abs(offset_pct) / 100.0)
        return [Leg(CALL, -1, kc), Leg(CALL, 1, kc + w), Leg(PUT, -1, kp), Leg(PUT, 1, kp - w)]
    raise OrderError(f"unknown strategy: {strategy}")


def _iv_for(snap, expiry: date, kind: str, strike: float) -> Optional[float]:
    """Implied vol of the listed strike nearest to this one, same expiry and type."""
    best, best_d = None, math.inf
    for (e, k, o), quote in snap.quotes.items():
        if e != expiry or o != kind or quote.iv is None:
            continue
        d = abs(k - strike)
        if d < best_d:
            best, best_d = quote.iv, d
    return best


def _years(close: datetime, ts: datetime) -> float:
    return max((close - ts).total_seconds() / SECONDS_PER_YEAR, 0.0)


def listed_expiries(dataset: Dataset, entry: datetime) -> List[date]:
    snap = dataset.snapshots[_exact_index(dataset, entry)]
    return sorted({k[0] for k in snap.quotes if datetime.combine(k[0], CLOSE_TIME) > entry})


def default_expiry(expiries: List[date], entry: datetime, days: int = 60) -> Optional[date]:
    if not expiries:
        return None
    goal = (entry + timedelta(days=days)).date()
    return min(expiries, key=lambda e: abs((e - goal).days))


def _exact_index(dataset: Dataset, ts: datetime) -> int:
    idx = dataset.index_at_or_after(ts)
    if idx is None or dataset.snapshots[idx].timestamp != ts:
        raise OrderError("No hourly snapshot in the data at that time")
    return idx


# ----- the trade --------------------------------------------------------------

def run_trade(dataset: Dataset, cfg: TradeConfig) -> dict:
    if cfg.strategy not in STRATEGIES:
        raise OrderError(f"unknown strategy: {cfg.strategy}")
    if cfg.capital <= 0:
        raise OrderError("capital must be positive")
    snaps = dataset.snapshots
    i0 = _exact_index(dataset, cfg.entry)
    entry_snap = snaps[i0]
    s0 = entry_snap.underlying
    if s0 is None:
        raise OrderError("No underlying price at the entry time")
    close = datetime.combine(cfg.expiry, CLOSE_TIME)
    if close <= entry_snap.timestamp:
        raise OrderError("Expiry must be after the entry time")
    if not any(k[0] == cfg.expiry for k in entry_snap.quotes):
        raise OrderError("That expiry is not listed at the entry time")
    r, q = dataset.rate, dataset.dividend_yield
    slip, comm = cfg.slippage, cfg.commission

    # Entry: price each leg, fill against us by the slippage.
    legs = build_legs(cfg.strategy, s0, cfg.offset_pct, cfg.width_pct)
    t0 = _years(close, entry_snap.timestamp)
    ivs: Dict[int, float] = {}
    entry_prem, entry_fill = [], []
    for i, leg in enumerate(legs):
        iv = _iv_for(entry_snap, cfg.expiry, leg.kind, leg.strike)
        if iv is None:
            raise OrderError("No implied volatility listed for that expiry at entry")
        ivs[i] = iv
        p = bs_price(leg.kind, s0, leg.strike, t0, r, q, iv)
        entry_prem.append(p)
        entry_fill.append(p + slip if leg.side > 0 else max(p - slip, 0.0))

    # Capital at risk per contract: the worst expiry outcome after the entry cash flow.
    entry_cash_pc = -sum(l.side * f for l, f in zip(legs, entry_fill)) * MULTIPLIER
    points = [0.0] + [l.strike for l in legs] + [max(l.strike for l in legs) * 10]
    worst = min(entry_cash_pc + sum(l.side * intrinsic(l.kind, x, l.strike) for l in legs) * MULTIPLIER
                for x in points)
    risk_pc = max(-worst, 0.0)
    if risk_pc <= 0:
        raise OrderError("This trade has no capital at risk, so it cannot be sized")
    if cfg.sizing_mode == "contracts":
        qty = int(cfg.sizing_value)
    elif cfg.sizing_mode == "percent":
        qty = int((cfg.capital * cfg.sizing_value / 100.0) // risk_pc)
    else:
        raise OrderError("sizing_mode must be percent or contracts")
    if qty < 1:
        raise OrderError(f"Capital is too small for one contract (one contract risks {risk_pc:,.2f})")
    base = risk_pc * qty
    if base > cfg.capital:
        raise OrderError(f"Capital at risk {base:,.2f} is more than the capital {cfg.capital:,.2f}")
    n_legs = len(legs)
    entry_comm = comm * qty * n_legs

    fills: List[dict] = []
    for leg, p, f in zip(legs, entry_prem, entry_fill):
        fills.append({
            "timestamp": _iso(entry_snap.timestamp), "action": "open", "leg": leg.label,
            "side": "BUY" if leg.side > 0 else "SELL", "qty": qty,
            "model_price": round(p, 4), "price": round(f, 4),
            "commission": round(comm * qty, 2), "slippage": round(abs(f - p) * MULTIPLIER * qty, 2),
            "cash": round(-leg.side * f * MULTIPLIER * qty - comm * qty, 2),
        })

    def mark(snap, spot: float) -> dict:
        """State if the position were closed at this hour, after costs."""
        t = _years(close, snap.timestamp)
        prems, exits, greeks = [], [], {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
        for i, leg in enumerate(legs):
            iv = _iv_for(snap, cfg.expiry, leg.kind, leg.strike)
            if iv is not None:
                ivs[i] = iv  # otherwise keep the last listed vol
            p = bs_price(leg.kind, spot, leg.strike, t, r, q, ivs[i])
            prems.append(p)
            exits.append(max(p - slip, 0.0) if leg.side > 0 else p + slip)
            g = bs_greeks(leg.kind, spot, leg.strike, t, r, q, ivs[i])
            for name in greeks:
                greeks[name] += leg.side * g[name] * MULTIPLIER * qty
        net = sum(l.side * (x - f) for l, x, f in zip(legs, exits, entry_fill)) * MULTIPLIER * qty
        net -= entry_comm + comm * qty * n_legs
        return {"prems": prems, "exits": exits, "net": net, "greeks": greeks,
                "premium": sum(l.side * p for l, p in zip(legs, prems)),
                "hours": (close - snap.timestamp).total_seconds() / 3600.0}

    stop_at = -cfg.stop_loss_pct / 100.0 * base if cfg.stop_loss_pct is not None else None
    target_at = cfg.take_profit_pct / 100.0 * base if cfg.take_profit_pct is not None else None
    trail = cfg.trailing_stop_pct / 100.0 * base if cfg.trailing_stop_pct is not None else None

    ticks: List[dict] = []
    log: List[dict] = []

    def tick(snap, spot, m, peak):
        ticks.append({
            "timestamp": _iso(snap.timestamp), "underlying": round(spot, 4),
            "premium": round(m["premium"], 4), "net": round(m["net"], 2),
            "hours_to_expiry": round(m["hours"], 1),
            "leg_premiums": [round(p, 4) for p in m["prems"]],
            "greeks": {k: round(v, 4) for k, v in m["greeks"].items()},
            "peak": round(peak, 2),
        })

    m0 = mark(entry_snap, s0)
    peak = m0["net"]
    tick(entry_snap, s0, m0, peak)
    log.append({"timestamp": _iso(entry_snap.timestamp), "action": "ENTER",
                "reason": f"Opened {qty} x {STRATEGIES[cfg.strategy]}: "
                          + ", ".join(l.label for l in legs),
                "underlying": round(s0, 4), "premium": round(m0["premium"], 4),
                "net": round(m0["net"], 2)})

    exit_info = None
    last = (entry_snap, s0, m0)
    for i in range(i0 + 1, len(snaps)):
        snap = snaps[i]
        spot = snap.underlying
        if spot is None:
            continue
        if snap.timestamp >= close:
            # Expiry: settle each leg at its intrinsic value at the expiry close price.
            values = [intrinsic(l.kind, spot, l.strike) for l in legs]
            net = sum(l.side * (v - f) for l, v, f in zip(legs, values, entry_fill)) * MULTIPLIER * qty
            net -= entry_comm
            for leg, v in zip(legs, values):
                fills.append({
                    "timestamp": _iso(snap.timestamp), "action": "settle", "leg": leg.label,
                    "side": "SELL" if leg.side > 0 else "BUY", "qty": qty,
                    "model_price": round(v, 4), "price": round(v, 4),
                    "commission": 0.0, "slippage": 0.0,
                    "cash": round(leg.side * v * MULTIPLIER * qty, 2),
                })
            premium = sum(l.side * v for l, v in zip(legs, values))
            ticks.append({"timestamp": _iso(snap.timestamp), "underlying": round(spot, 4),
                          "premium": round(premium, 4), "net": round(net, 2),
                          "hours_to_expiry": 0.0, "leg_premiums": [round(v, 4) for v in values],
                          "greeks": {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0},
                          "peak": round(max(peak, net), 2)})
            exit_info = (snap, spot, "expiry settlement",
                         f"Expired at {spot:.2f}. Each leg settles at its intrinsic value.",
                         premium, net)
            break

        m = mark(snap, spot)
        peak = max(peak, m["net"])
        tick(snap, spot, m, peak)
        last = (snap, spot, m)
        net = m["net"]
        reason = None
        if stop_at is not None and net <= stop_at:
            reason = ("stop loss", f"Net P&L {net:,.2f} fell to the stop at {stop_at:,.2f}")
        elif target_at is not None and net >= target_at:
            reason = ("take profit", f"Net P&L {net:,.2f} reached the target {target_at:,.2f}")
        elif trail is not None and peak > 0 and net <= peak - trail:
            reason = ("trailing stop", f"Net P&L {net:,.2f} fell {peak - net:,.2f} from its peak "
                                       f"{peak:,.2f}, past the trail of {trail:,.2f}")
        elif cfg.time_exit_hours is not None and m["hours"] <= cfg.time_exit_hours:
            reason = ("time exit", f"{m['hours']:.0f} hours to expiry, inside the "
                                   f"{cfg.time_exit_hours:g}-hour exit window")
        if reason:
            _close_fills(fills, snap, legs, m, qty, slip, comm)
            exit_info = (snap, spot, reason[0], reason[1], m["premium"], net)
            break

    if exit_info is None:
        snap, spot, m = last
        _close_fills(fills, snap, legs, m, qty, slip, comm)
        exit_info = (snap, spot, "end of data",
                     "The data ends before expiry, so the position is closed at the last hour.",
                     m["premium"], m["net"])

    snap, spot, why, detail, premium, net = exit_info
    log.append({"timestamp": _iso(snap.timestamp), "action": "EXIT", "reason": f"{why}: {detail}",
                "underlying": round(spot, 4), "premium": round(premium, 4), "net": round(net, 2)})
    commissions = sum(f["commission"] for f in fills)
    slippage = sum(f["slippage"] for f in fills)
    entry_cash = -sum(l.side * f for l, f in zip(legs, entry_fill)) * MULTIPLIER * qty
    return {
        "strategy": cfg.strategy,
        "label": STRATEGIES[cfg.strategy],
        "underlying_symbol": dataset.underlying_symbol,
        "legs": [{"label": l.label, "kind": l.kind, "side": l.side, "strike": round(l.strike, 4),
                  "entry_premium": round(p, 4), "entry_fill": round(f, 4), "iv": round(iv0, 4)}
                 for l, p, f, iv0 in zip(legs, entry_prem, entry_fill,
                                         [_iv_for(entry_snap, cfg.expiry, l.kind, l.strike) for l in legs])],
        "summary": {
            "entry_time": _iso(entry_snap.timestamp),
            "entry_underlying": round(s0, 4),
            "strikes": [round(l.strike, 4) for l in legs],
            "expiry": cfg.expiry.isoformat(),
            "contracts": qty,
            "entry_premium": round(sum(l.side * p for l, p in zip(legs, entry_prem)), 4),
            "entry_cash": round(entry_cash, 2),
            "capital": cfg.capital,
            "capital_at_risk": round(base, 2),
            "exit_time": _iso(snap.timestamp),
            "exit_underlying": round(spot, 4),
            "exit_reason": why,
            "net_pnl": round(net, 2),
            "gross_pnl": round(net + commissions + slippage, 2),
            "commissions": round(commissions, 2),
            "slippage": round(slippage, 2),
            "return_on_risk_pct": round(net / base * 100.0, 2),
            "return_on_capital_pct": round(net / cfg.capital * 100.0, 2),
            "hours_held": round((snap.timestamp - entry_snap.timestamp).total_seconds() / 3600.0, 1),
        },
        "levels": {"stop_at": None if stop_at is None else round(stop_at, 2),
                   "target_at": None if target_at is None else round(target_at, 2),
                   "trail": None if trail is None else round(trail, 2)},
        "ticks": ticks,
        "log": log,
        "fills": fills,
    }


def _close_fills(fills, snap, legs, m, qty, slip, comm) -> None:
    for leg, p, x in zip(legs, m["prems"], m["exits"]):
        fills.append({
            "timestamp": _iso(snap.timestamp), "action": "close", "leg": leg.label,
            "side": "SELL" if leg.side > 0 else "BUY", "qty": qty,
            "model_price": round(p, 4), "price": round(x, 4),
            "commission": round(comm * qty, 2), "slippage": round(abs(x - p) * MULTIPLIER * qty, 2),
            "cash": round(leg.side * x * MULTIPLIER * qty - comm * qty, 2),
        })


def _iso(ts: datetime) -> str:
    return ts.isoformat(timespec="minutes")
