"""Forward-only replay: a clock, a portfolio, and the rules that tie them together."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Dict, List, Optional

from .data import CALL, CLOSE_TIME, PUT, ContractKey, Dataset
from .portfolio import STOCK, OrderError, Portfolio


def intrinsic_value(option_type: str, strike: float, spot: float) -> float:
    if option_type == CALL:
        return max(spot - strike, 0.0)
    return max(strike - spot, 0.0)


class Simulation:
    def __init__(
        self,
        dataset: Dataset,
        starting_cash: float = 100_000.0,
        commission: float = 0.65,
    ) -> None:
        self.dataset = dataset
        self.portfolio = Portfolio(starting_cash, commission)
        self.index = 0
        self.marks: Dict[ContractKey, float] = {}
        self.strategy_of: Dict[ContractKey, str] = {}
        self.settled_by_tag: Dict[str, float] = defaultdict(float)
        self.fills: List[dict] = []
        self.events: List[dict] = []
        self.history: List[dict] = []
        self._process_snapshot()

    # ----- clock -------------------------------------------------------

    @property
    def snapshot(self):
        return self.dataset.snapshots[self.index]

    @property
    def at_end(self) -> bool:
        return self.index >= len(self.dataset.snapshots) - 1

    def step(self, n: int = 1) -> None:
        if n < 1:
            raise OrderError("step count must be at least 1")
        self.index = min(self.index + n, len(self.dataset.snapshots) - 1)
        self._process_snapshot()

    def step_day(self) -> None:
        """Advance to the first snapshot of the next calendar day."""
        snaps = self.dataset.snapshots
        current = snaps[self.index].timestamp.date()
        i = self.index
        while i < len(snaps) - 1 and snaps[i].timestamp.date() == current:
            i += 1
        self.index = i
        self._process_snapshot()

    # ----- trading -----------------------------------------------------

    def _fill_price(self, quote, side: str) -> float:
        if side == "BUY" and quote.ask is not None:
            return quote.ask
        if side == "SELL" and quote.bid is not None:
            return quote.bid
        return quote.price

    def place_order(
        self,
        expiry: Optional[date],
        strike: float,
        option_type: str,
        side: str,
        qty: int,
        strategy: str = "",
    ) -> dict:
        option_type = option_type.upper()
        strategy = (strategy or "").strip()[:60]
        snap = self.snapshot
        if option_type == STOCK:
            if snap.underlying is None:
                raise OrderError("No underlying price at this time")
            key: ContractKey = (None, 0.0, STOCK)
            price = snap.underlying
        else:
            if expiry is None:
                raise OrderError("expiry is required for options")
            if datetime.combine(expiry, CLOSE_TIME) <= snap.timestamp:
                raise OrderError("That contract has already expired")
            key = (expiry, float(strike), option_type)
            quote = snap.quotes.get(key)
            if quote is None:
                raise OrderError("No quote for that contract at this time")
            price = self._fill_price(quote, side.upper())
            self.marks[key] = quote.price
        if key[2] == STOCK:
            self.marks[key] = snap.underlying
        fill = self.portfolio.trade(snap.timestamp, key, side, qty, price, strategy)
        self.strategy_of[key] = strategy
        record = {
            "timestamp": snap.timestamp.isoformat(timespec="minutes"),
            "expiry": key[0].isoformat() if key[0] else None,
            "strike": key[1],
            "option_type": key[2],
            "side": fill.side,
            "qty": fill.qty,
            "price": fill.price,
            "commission": round(fill.commission, 2),
            "strategy": strategy,
            "cash_flow": round(-(1 if fill.side == "BUY" else -1) * fill.qty
                               * (1 if key[2] == STOCK else 100) * fill.price
                               - fill.commission, 2),
        }
        self.fills.append(record)
        return record

    # ----- internals ---------------------------------------------------

    def _process_snapshot(self) -> None:
        snap = self.snapshot
        p = self.portfolio
        for key in list(p.positions):
            if key[2] == STOCK:
                if snap.underlying is not None:
                    self.marks[key] = snap.underlying
                continue
            quote = snap.quotes.get(key)
            if quote is not None:
                self.marks[key] = quote.price
        # Settle options that have expired by the clock. Settlement uses the underlying
        # at the expiry close itself, not at whatever snapshot the clock jumped to.
        for key in list(p.positions):
            expiry, strike, opt = key
            if expiry is None or opt == STOCK:
                continue
            expiry_close = datetime.combine(expiry, CLOSE_TIME)
            if snap.timestamp < expiry_close:
                continue
            idx = self.dataset.index_at_or_after(expiry_close)
            spot = self.dataset.snapshots[idx].underlying if idx is not None else None
            if spot is not None:
                settle = intrinsic_value(opt, strike, spot)
                tag = self.strategy_of.get(key, "") or "(untagged)"
                self.settled_by_tag[tag] += p.positions[key].qty * p.positions[key].multiplier * settle
                realized = p.settle(key, settle)
                self.marks.pop(key, None)
                self.events.append({
                    "timestamp": snap.timestamp.isoformat(timespec="minutes"),
                    "type": "settled",
                    "expiry": expiry.isoformat(),
                    "strike": strike,
                    "option_type": opt,
                    "settle_price": round(settle, 4),
                    "realized": round(realized, 2),
                })
        self.history.append({
            "timestamp": snap.timestamp.isoformat(timespec="minutes"),
            "equity": round(self.equity(), 2),
            "underlying": None if snap.underlying is None else round(snap.underlying, 4),
        })

    def _all_marks(self) -> Dict[ContractKey, float]:
        return {k: self.marks.get(k, p.avg_price) for k, p in self.portfolio.positions.items()}

    def equity(self) -> float:
        return self.portfolio.equity(self._all_marks())

    # ----- views -------------------------------------------------------

    def status(self) -> dict:
        p = self.portfolio
        marks = self._all_marks()
        snaps = self.dataset.snapshots
        return {
            "label": self.dataset.label,
            "is_synthetic": self.dataset.is_synthetic,
            "underlying_symbol": self.dataset.underlying_symbol,
            "timestamp": self.snapshot.timestamp.isoformat(timespec="minutes"),
            "index": self.index,
            "snapshots": len(snaps),
            "start": snaps[0].timestamp.isoformat(timespec="minutes"),
            "end": snaps[-1].timestamp.isoformat(timespec="minutes"),
            "at_end": self.at_end,
            "underlying": None if self.snapshot.underlying is None else round(self.snapshot.underlying, 4),
            "starting_cash": p.starting_cash,
            "cash": round(p.cash, 2),
            "market_value": round(p.market_value(marks), 2),
            "equity": round(p.equity(marks), 2),
            "realized_pnl": round(p.realized_pnl, 2),
            "unrealized_pnl": round(p.unrealized_pnl(marks), 2),
            "net_pnl": round(p.equity(marks) - p.starting_cash, 2),
            "fees": round(p.fees, 2),
            "positions": [
                {
                    "expiry": pos.expiry.isoformat() if pos.expiry else None,
                    "strike": pos.strike,
                    "option_type": pos.option_type,
                    "qty": pos.qty,
                    "avg_price": round(pos.avg_price, 4),
                    "mark": round(marks[k], 4),
                    "unrealized": round((marks[k] - pos.avg_price) * pos.qty * pos.multiplier, 2),
                    "strategy": self.strategy_of.get(k, ""),
                }
                for k, pos in p.positions.items()
            ],
            "strategies": self.strategy_report(),
        }

    def strategy_report(self) -> List[dict]:
        """Net P&L grouped by the strategy tag on each trade.

        A strategy's net is the cash it has moved (trades, fees, settlements)
        plus the mark value of positions still open under its tag.
        """
        cash_by_tag: Dict[str, float] = defaultdict(float)
        trades_by_tag: Dict[str, int] = defaultdict(int)
        for f in self.fills:
            tag = f["strategy"] or "(untagged)"
            cash_by_tag[tag] += f["cash_flow"]
            trades_by_tag[tag] += 1
        marks = self._all_marks()
        open_value: Dict[str, float] = defaultdict(float)
        for k, pos in self.portfolio.positions.items():
            tag = self.strategy_of.get(k, "") or "(untagged)"
            open_value[tag] += marks[k] * pos.qty * pos.multiplier
        tags = set(cash_by_tag) | set(open_value) | set(self.settled_by_tag)
        report = [
            {
                "strategy": tag,
                "trades": trades_by_tag.get(tag, 0),
                "net": round(cash_by_tag.get(tag, 0.0) + open_value.get(tag, 0.0)
                             + self.settled_by_tag.get(tag, 0.0), 2),
            }
            for tag in tags
        ]
        report.sort(key=lambda r: r["net"], reverse=True)
        return report

    def chain(self, expiry: Optional[date] = None) -> dict:
        snap = self.snapshot
        today = snap.timestamp.date()
        expiries = sorted({k[0] for k in snap.quotes if k[0] >= today})
        # Fall back to the nearest live expiry when the requested one has lapsed or is absent.
        if expiries and (expiry is None or expiry not in expiries):
            expiry = expiries[0]
        rows = []
        if expiry is not None:
            strikes = sorted({k[1] for k in snap.quotes if k[0] == expiry})
            for strike in strikes:
                row = {"strike": strike}
                for side, opt in (("call", CALL), ("put", PUT)):
                    q = snap.quotes.get((expiry, strike, opt))
                    key = (expiry, strike, opt)
                    pos = self.portfolio.positions.get(key)
                    row[side] = None if q is None else {
                        "bid": q.bid if q.bid is not None else q.price,
                        "ask": q.ask if q.ask is not None else q.price,
                        "price": q.price,
                    }
                    row[side + "_held"] = pos.qty if pos else 0
                rows.append(row)
        return {
            "timestamp": snap.timestamp.isoformat(timespec="minutes"),
            "underlying": None if snap.underlying is None else round(snap.underlying, 4),
            "expiries": [e.isoformat() for e in expiries],
            "expiry": expiry.isoformat() if expiry else None,
            "rows": rows,
        }
