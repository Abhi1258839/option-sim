"""Single-trade options backtest on the existing hourly dataset.

Every hour from entry to expiry it reads the dataset's own option prices and the
underlying price at that hour. The dataset lists each expiry on only one or two days, so
on an hour where a held contract is not listed, its price is filled with the formula the
dataset itself was built from (Black-Scholes with the dataset's rate and dividend yield)
at that hour's listed implied vol for the same strike and the nearest listed expiry. Each
hour is marked data or filled. Then it then decides: close the whole trade (stop loss, take
profit, trailing stop, time exit), close a subtrade, open a subtrade, or hold. A subtrade
is a protective option that belongs to the main trade. It opens when the loss reaches the
hedge level and closes on its own when the price recovers past the entry price. Nothing is modeled and nothing looks
ahead. If no rule closes the trade, it settles at expiry at intrinsic value.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional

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


def intrinsic(kind: str, spot: float, strike: float) -> float:
    return max(spot - strike, 0.0) if kind == CALL else max(strike - spot, 0.0)


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def formula_price(kind: str, s: float, k: float, t: float, r: float, q: float, sigma: float) -> float:
    """The dataset's own pricing formula (Black-Scholes), used only to fill unlisted hours."""
    if t <= 0 or sigma <= 0:
        return intrinsic(kind, s, k)
    sq = sigma * math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / sq
    d2 = d1 - sq
    if kind == CALL:
        return s * math.exp(-q * t) * _cdf(d1) - k * math.exp(-r * t) * _cdf(d2)
    return k * math.exp(-r * t) * _cdf(-d2) - s * math.exp(-q * t) * _cdf(-d1)


def _fill_vol(snap, expiry: date, kind: str, strike: float) -> Optional[float]:
    """That hour's listed implied vol: same type, nearest expiry, then nearest strike."""
    best, best_d = None, None
    for (e, k, o), quote in snap.quotes.items():
        if o != kind or quote.iv is None:
            continue
        d = (abs((e - expiry).days), abs(k - strike))
        if best_d is None or d < best_d:
            best, best_d = quote.iv, d
    return best


@dataclass(frozen=True)
class TradeConfig:
    entry: datetime
    expiry: date
    strategy: str = "long_call"
    offset_pct: float = 0.0  # strike = underlying x (1 + offset / 100), nearest listed
    capital: float = 100_000.0
    sizing_mode: str = "percent"  # "percent" of capital at risk, or fixed "contracts"
    sizing_value: float = 10.0
    stop_loss_pct: Optional[float] = 50.0  # all rule levels are percent of capital at risk
    take_profit_pct: Optional[float] = 100.0
    trailing_stop_pct: Optional[float] = None
    time_exit_hours: Optional[float] = None  # close when this close to expiry
    subtrades: bool = True  # hedge when the price crosses the trade's strike
    max_subtrades: int = 3
    commission: float = 0.65  # per contract per leg, each fill
    slippage: float = 0.05  # per share, against you on each fill
    width_pct: float = 5.0  # spread width as percent of the entry price


@dataclass
class Leg:
    kind: str
    side: int  # +1 long, -1 short
    strike: float
    sub: int = 0  # 0 for the main trade, n for subtrade n
    qty: int = 0  # contracts held on this leg

    @property
    def key(self):
        return self.kind, self.strike, self.sub

    @property
    def trade(self) -> str:
        return f"Sub {self.sub}" if self.sub else "Main"

    @property
    def label(self) -> str:
        return f"{'Long' if self.side > 0 else 'Short'} {self.kind.lower()} {self.strike:g}"


def _strikes(snap, expiry: date, kind: str) -> List[float]:
    return sorted({k for (e, k, o) in snap.quotes if e == expiry and o == kind})


def _nearest(strikes: List[float], target: float) -> float:
    return min(strikes, key=lambda k: (abs(k - target), k))


def _beyond(strikes: List[float], target: float, than: float, up: bool) -> float:
    pool = [k for k in strikes if (k > than if up else k < than)]
    if not pool:
        raise OrderError("Not enough listed strikes for the spread width")
    return _nearest(pool, target)


def build_legs(strategy: str, snap, expiry: date, spot: float, offset_pct: float,
               width_pct: float) -> List[Leg]:
    """Pick listed strikes nearest to the targets, at the entry hour."""
    calls, puts = _strikes(snap, expiry, CALL), _strikes(snap, expiry, PUT)
    if not calls or not puts:
        raise OrderError("No listed strikes for that expiry at the entry time")
    k0 = spot * (1 + offset_pct / 100.0)
    w = spot * width_pct / 100.0
    if strategy == "long_call":
        return [Leg(CALL, 1, _nearest(calls, k0))]
    if strategy == "long_put":
        return [Leg(PUT, 1, _nearest(puts, k0))]
    if strategy == "bull_call_debit":
        k1 = _nearest(calls, k0)
        return [Leg(CALL, 1, k1), Leg(CALL, -1, _beyond(calls, k1 + w, k1, up=True))]
    if strategy == "bear_put_debit":
        k1 = _nearest(puts, k0)
        return [Leg(PUT, 1, k1), Leg(PUT, -1, _beyond(puts, k1 - w, k1, up=False))]
    if strategy == "iron_condor":
        kc = _nearest(calls, spot * (1 + abs(offset_pct) / 100.0))
        kp = _nearest(puts, spot * (1 - abs(offset_pct) / 100.0))
        return [Leg(CALL, -1, kc), Leg(CALL, 1, _beyond(calls, kc + w, kc, up=True)),
                Leg(PUT, -1, kp), Leg(PUT, 1, _beyond(puts, kp - w, kp, up=False))]
    raise OrderError(f"unknown strategy: {strategy}")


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


def _iso(ts: datetime) -> str:
    return ts.isoformat(timespec="minutes")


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
    slip, comm = cfg.slippage, cfg.commission

    legs = build_legs(cfg.strategy, entry_snap, cfg.expiry, s0, cfg.offset_pct, cfg.width_pct)
    last_price = {}  # leg key -> last price used
    source = {}  # leg key -> "data", "filled" or "last" for the hour just read

    def read(snap, leg: Leg) -> Optional[float]:
        q = snap.quotes.get((cfg.expiry, leg.strike, leg.kind))
        if q is not None:
            last_price[leg.key], source[leg.key] = q.price, "data"
            return q.price
        vol = _fill_vol(snap, cfg.expiry, leg.kind, leg.strike)
        if vol is not None and snap.underlying is not None:
            t = max((close - snap.timestamp).total_seconds() / SECONDS_PER_YEAR, 0.0)
            p = formula_price(leg.kind, snap.underlying, leg.strike, t,
                              dataset.rate, dataset.dividend_yield, vol)
            last_price[leg.key], source[leg.key] = p, "filled"
            return p
        source[leg.key] = "last"
        return last_price.get(leg.key)

    def buy_fill(snap, leg, price):  # what an opening trade pays or receives per share
        q = snap.quotes.get((cfg.expiry, leg.strike, leg.kind))
        if leg.side > 0:
            return (q.ask if q is not None and q.ask is not None else price) + slip
        return max((q.bid if q is not None and q.bid is not None else price) - slip, 0.0)

    def exit_fill(leg, price):  # what closing pays or receives per share
        return max(price - slip, 0.0) if leg.side > 0 else price + slip

    fills: List[dict] = []
    entry_fill = {}

    def open_leg(snap, leg, action):
        qty = leg.qty
        price = read(snap, leg)
        if price is None:
            raise OrderError(f"No price in the data for {leg.label} at {_iso(snap.timestamp)}")
        fill = buy_fill(snap, leg, price)
        entry_fill[leg.key] = fill
        fills.append({"timestamp": _iso(snap.timestamp), "trade": leg.trade, "action": action,
                      "leg": leg.label,
                      "side": "BUY" if leg.side > 0 else "SELL", "qty": qty,
                      "data_price": round(price, 4), "source": source.get(leg.key, "data"),
                      "price": round(fill, 4), "commission": round(comm * qty, 2),
                      "slippage": round(abs(fill - price) * MULTIPLIER * qty, 2),
                      "cash": round(-leg.side * fill * MULTIPLIER * qty - comm * qty, 2)})

    # Size the trade from the entry prices: capital at risk is the worst expiry outcome.
    probe = []
    for leg in legs:
        price = read(entry_snap, leg)
        if price is None:
            raise OrderError(f"No price in the data for {leg.label} at entry")
        probe.append(buy_fill(entry_snap, leg, price))
    cash_pc = -sum(l.side * f for l, f in zip(legs, probe)) * MULTIPLIER
    points = [0.0] + [l.strike for l in legs] + [max(l.strike for l in legs) * 10]
    risk_pc = max(-min(cash_pc + sum(l.side * intrinsic(l.kind, x, l.strike) for l in legs) * MULTIPLIER
                       for x in points), 0.0)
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

    for leg in legs:
        leg.qty = qty
        open_leg(entry_snap, leg, "open")

    def cash() -> float:
        return sum(f["cash"] for f in fills)

    def state(snap):
        """Read every leg's price at this hour; net P&L if closed now, after costs."""
        prices = [read(snap, leg) for leg in legs]
        value = sum(l.side * exit_fill(l, p) * l.qty for l, p in zip(legs, prices)) * MULTIPLIER
        net = cash() + value - comm * sum(l.qty for l in legs)
        premium = sum(l.side * p for l, p in zip(legs, prices))
        return prices, premium, net

    stop_at = None if cfg.stop_loss_pct is None else -cfg.stop_loss_pct / 100.0 * base
    target_at = None if cfg.take_profit_pct is None else cfg.take_profit_pct / 100.0 * base
    trail = None if cfg.trailing_stop_pct is None else cfg.trailing_stop_pct / 100.0 * base
    triggers = hedge_triggers(cfg.strategy, legs) if cfg.subtrades else []

    ticks: List[dict] = []
    log: List[dict] = []

    def record(snap, spot, prices, premium, net, peak, note=""):
        ticks.append({"timestamp": _iso(snap.timestamp), "underlying": round(spot, 4),
                      "leg_prices": [None if p is None else round(p, 4) for p in prices],
                      "premium": round(premium, 4), "net": round(net, 2), "peak": round(peak, 2),
                      "hours_to_expiry": round((close - snap.timestamp).total_seconds() / 3600, 1),
                      "note": note})

    def add_log(snap, spot, action, reason, premium, net, trade="Main"):
        log.append({"timestamp": _iso(snap.timestamp), "trade": trade, "action": action,
                    "reason": reason,
                    "underlying": round(spot, 4), "premium": round(premium, 4), "net": round(net, 2)})

    prices, premium, net = state(entry_snap)
    peak = net
    record(entry_snap, s0, prices, premium, net, peak, "data")
    add_log(entry_snap, s0, "ENTER", f"Opened {qty} x {STRATEGIES[cfg.strategy]}: "
            + ", ".join(l.label for l in legs) + " at the data's prices", premium, net)

    subs = {}  # subtrade number -> its record
    exit_info = None
    last = (entry_snap, s0)
    for i in range(i0 + 1, len(snaps)):
        snap = snaps[i]
        spot = snap.underlying
        if spot is None:
            continue
        if snap.timestamp >= close:
            # Expiry: each leg settles at its intrinsic value at the expiry close price.
            values = [intrinsic(l.kind, spot, l.strike) for l in legs]
            for leg, v in zip(legs, values):
                fills.append({"timestamp": _iso(snap.timestamp), "trade": leg.trade,
                              "action": "settle", "leg": leg.label,
                              "side": "SELL" if leg.side > 0 else "BUY", "qty": leg.qty,
                              "data_price": round(v, 4), "source": "intrinsic", "price": round(v, 4), "commission": 0.0,
                              "slippage": 0.0, "cash": round(leg.side * v * MULTIPLIER * leg.qty, 2)})
            net = cash()
            premium = sum(l.side * v for l, v in zip(legs, values))
            peak = max(peak, net)
            record(snap, spot, values, premium, net, peak, "expiry")
            exit_info = (snap, spot, "expiry settlement",
                         f"Expired with the underlying at {spot:.2f}. Each leg settles at intrinsic value.",
                         premium, net)
            break

        prices, premium, net = state(snap)
        peak = max(peak, net)
        kinds = {source.get(l.key) for l in legs}
        note = "last price reused" if "last" in kinds else "filled" if "filled" in kinds else "data"
        record(snap, spot, prices, premium, net, peak, note)
        last = (snap, spot)
        hours = (close - snap.timestamp).total_seconds() / 3600
        reason = None
        if stop_at is not None and net <= stop_at:
            reason = ("stop loss", f"Net P&L {net:,.2f} fell to the stop at {stop_at:,.2f}")
        elif target_at is not None and net >= target_at:
            reason = ("take profit", f"Net P&L {net:,.2f} reached the target {target_at:,.2f}")
        elif trail is not None and peak > 0 and net <= peak - trail:
            reason = ("trailing stop", f"Net P&L {net:,.2f} fell {peak - net:,.2f} from its peak "
                                       f"{peak:,.2f}, past the trail of {trail:,.2f}")
        elif cfg.time_exit_hours is not None and hours <= cfg.time_exit_hours:
            reason = ("time exit", f"{hours:.0f} hours to expiry, inside the "
                                   f"{cfg.time_exit_hours:g}-hour exit window")
        if reason:
            for leg, p in zip(legs, prices):
                x = exit_fill(leg, p)
                fills.append({"timestamp": _iso(snap.timestamp), "trade": leg.trade, "action": "close", "leg": leg.label,
                              "side": "SELL" if leg.side > 0 else "BUY", "qty": leg.qty,
                              "data_price": round(p, 4), "source": source.get(leg.key), "price": round(x, 4),
                              "commission": round(comm * leg.qty, 2),
                              "slippage": round(abs(x - p) * MULTIPLIER * leg.qty, 2),
                              "cash": round(leg.side * x * MULTIPLIER * leg.qty - comm * leg.qty, 2)})
            exit_info = (snap, spot, reason[0], reason[1], premium, cash())
            break

        # Subtrades. First close any whose reason has gone: the price is back across the strike.
        for leg in [l for l in legs if l.sub]:
            if _crossed(leg.kind, leg.strike, spot):
                continue
            p = read(snap, leg)
            x = exit_fill(leg, p)
            fills.append({"timestamp": _iso(snap.timestamp), "trade": leg.trade, "action": "close",
                          "leg": leg.label, "side": "SELL", "qty": leg.qty,
                          "data_price": round(p, 4), "source": source.get(leg.key), "price": round(x, 4),
                          "commission": round(comm * leg.qty, 2),
                          "slippage": round(abs(x - p) * MULTIPLIER * leg.qty, 2),
                          "cash": round(x * MULTIPLIER * leg.qty - comm * leg.qty, 2)})
            legs.remove(leg)
            sub_pnl = sum(f["cash"] for f in fills if f["trade"] == leg.trade)
            subs[leg.sub].update(closed=_iso(snap.timestamp), close_reason="price back across the strike",
                                 pnl=round(sub_pnl, 2))
            _, premium, net = state(snap)
            add_log(snap, spot, "CLOSE SUB",
                    f"Underlying {spot:.2f} is back {'above' if leg.kind == PUT else 'below'} "
                    f"the strike {leg.strike:g}, so the "
                    f"protective {leg.kind.lower()} {leg.strike:g} is sold at {x:.2f}. "
                    f"Subtrade P&L {sub_pnl:+,.2f}", premium, net, trade=leg.trade)

        # Then open a subtrade when the price crosses the trade's strike and none is open.
        hit = [(k, K) for k, K in triggers if _crossed(k, K, spot)]
        if hit and len(subs) < cfg.max_subtrades and not any(l.sub for l in legs):
            n = len(subs) + 1
            kind, strike = hit[0]
            hedge = Leg(kind, 1, strike, sub=n)
            # Size the subtrade: no more contracts than the main trade, and its cost
            # may not exceed the main trade's capital at risk.
            hp = read(snap, hedge)
            if hp is None:
                continue
            per = buy_fill(snap, hedge, hp) * MULTIPLIER  # premium paid per contract
            hedge.qty = min(qty, int(base // per)) if per > 0 else qty
            if hedge.qty < 1:
                if not any(e["action"] == "NO SUB" for e in log):
                    add_log(snap, spot, "NO SUB",
                            f"One {hedge.kind.lower()} {hedge.strike:g} costs {per:,.2f}, more than the "
                            f"main trade's capital at risk {base:,.2f}, so no subtrade is opened",
                            premium, net, trade=hedge.trade)
                continue
            try:
                open_leg(snap, hedge, "open")
            except OrderError:
                continue
            legs.append(hedge)
            subs[n] = {"trade": hedge.trade, "leg": hedge.label, "opened": _iso(snap.timestamp),
                       "qty": hedge.qty, "cost": round(entry_fill[hedge.key] * MULTIPLIER * hedge.qty, 2),
                       "fill": round(entry_fill[hedge.key], 4), "closed": None,
                       "close_reason": None, "pnl": None}
            _, premium, net = state(snap)
            add_log(snap, spot, "OPEN SUB",
                    f"Underlying {spot:.2f} crossed {'below' if kind == PUT else 'above'} the strike "
                    f"{strike:g}, so bought {hedge.qty} x "
                    f"{hedge.kind.lower()} {hedge.strike:g} at {entry_fill[hedge.key]:.2f} as protection "
                    f"(cost {entry_fill[hedge.key] * MULTIPLIER * hedge.qty:,.2f}, capped at the main "
                    f"trade's risk {base:,.2f})",
                    premium, net, trade=hedge.trade)

    if exit_info is None:
        snap, spot = last
        prices, premium, _ = state(snap)
        for leg, p in zip(legs, prices):
            x = exit_fill(leg, p)
            fills.append({"timestamp": _iso(snap.timestamp), "trade": leg.trade, "action": "close", "leg": leg.label,
                          "side": "SELL" if leg.side > 0 else "BUY", "qty": leg.qty,
                          "data_price": round(p, 4), "source": source.get(leg.key), "price": round(x, 4),
                          "commission": round(comm * leg.qty, 2),
                          "slippage": round(abs(x - p) * MULTIPLIER * leg.qty, 2),
                          "cash": round(leg.side * x * MULTIPLIER * leg.qty - comm * leg.qty, 2)})
        exit_info = (snap, spot, "end of data",
                     "The data ends before expiry, so the trade is closed at the last hour.",
                     premium, cash())

    snap, spot, why, detail, premium, net = exit_info
    for n, rec in subs.items():
        if rec["closed"] is None:
            rec.update(closed=_iso(snap.timestamp), close_reason=f"closed with the main trade ({why})")
        rec["pnl"] = round(sum(f["cash"] for f in fills if f["trade"] == rec["trade"]), 2)
    add_log(snap, spot, "EXIT", f"{why}: {detail}"
            + (" Open subtrades close with it." if any(l.sub for l in legs) else ""), premium, net)
    commissions = sum(f["commission"] for f in fills)
    slippage = sum(f["slippage"] for f in fills)
    main = [l for l in legs if not l.sub]
    return {
        "strategy": cfg.strategy,
        "label": STRATEGIES[cfg.strategy],
        "underlying_symbol": dataset.underlying_symbol,
        "legs": [{"label": l.label, "kind": l.kind, "side": l.side, "strike": l.strike,
                  "entry_fill": round(entry_fill[l.key], 4)} for l in legs if not l.sub],
        "subtrades": list(subs.values()),
        "summary": {
            "entry_time": _iso(entry_snap.timestamp),
            "entry_underlying": round(s0, 4),
            "target_strike": round(s0 * (1 + cfg.offset_pct / 100.0), 4),
            "strikes": [l.strike for l in main],
            "expiry": cfg.expiry.isoformat(),
            "contracts": qty,
            "entry_premium": round(sum(l.side * entry_fill[l.key] for l in main), 4),
            "capital": cfg.capital,
            "capital_at_risk": round(base, 2),
            "subtrades": len(subs),
            "main_pnl": round(sum(f["cash"] for f in fills if f["trade"] == "Main"), 2),
            "exit_time": _iso(snap.timestamp),
            "exit_underlying": round(spot, 4),
            "exit_reason": why,
            "net_pnl": round(net, 2),
            "gross_pnl": round(net + commissions + slippage, 2),
            "commissions": round(commissions, 2),
            "slippage": round(slippage, 2),
            "return_on_risk_pct": round(net / base * 100.0, 2),
            "return_on_capital_pct": round(net / cfg.capital * 100.0, 2),
            "hours_held": round((snap.timestamp - entry_snap.timestamp).total_seconds() / 3600, 1),
        },
        "levels": {"stop_at": None if stop_at is None else round(stop_at, 2),
                   "target_at": None if target_at is None else round(target_at, 2),
                   "trail": None if trail is None else round(trail, 2),
                   "hedge_strikes": [{"strike": K, "when": "below" if k == PUT else "above",
                                      "buys": k} for k, K in triggers]},
        "ticks": ticks,
        "log": log,
        "fills": fills,
    }


def hedge_triggers(strategy: str, legs: List[Leg]):
    """The strikes that trigger a subtrade, as (option to buy, strike).

    A PUT entry means: when the price falls below the strike, buy a put at that strike.
    A CALL entry means: when the price rises above the strike, buy a call at that strike.
    Bullish trades watch their long call's strike, bearish trades their long put's strike,
    and an iron condor watches both short strikes.
    """
    if strategy in ("long_call", "bull_call_debit"):
        return [(PUT, next(l.strike for l in legs if l.kind == CALL and l.side > 0))]
    if strategy in ("long_put", "bear_put_debit"):
        return [(CALL, next(l.strike for l in legs if l.kind == PUT and l.side > 0))]
    return [(CALL, next(l.strike for l in legs if l.kind == CALL and l.side < 0)),
            (PUT, next(l.strike for l in legs if l.kind == PUT and l.side < 0))]


def _crossed(kind: str, strike: float, spot: float) -> bool:
    """True while the price is on the losing side of a trigger strike."""
    return spot < strike if kind == PUT else spot > strike
