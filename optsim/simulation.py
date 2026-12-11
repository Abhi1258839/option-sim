"""Forward-only replay: a clock, strategy books, and the rules that tie them together.

The account is the sum of its strategy books. Every trade lands in exactly one book, so
each batch's P&L stays exact even when two batches trade the same contract. Cash and
margin are checked on the merged account.
"""

from __future__ import annotations

import copy
from datetime import date, datetime
from typing import Dict, List, Optional

from .data import CALL, CLOSE_TIME, PUT, ContractKey, Dataset
from .portfolio import MULTIPLIER, STOCK, OrderError, Portfolio, Position, margin_required
from .strategies import STRATEGIES, STRIKE_STEP, resolve

UNTAGGED = "(untagged)"

# Rule defaults. take_profit and stop_loss are fractions of the entry premium, and
# None means auto: credit trades take 50% and stop at 100%, debit trades take 100%
# and stop at 50%. Exits and hedges are checked once per snapshot.
DEFAULT_RULES = {"take_profit": None, "stop_loss": None, "exit_hours": 24.0,
                 "breach_buffer": 5.0, "hedge": True}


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
        self.starting_cash = starting_cash
        self.commission = commission
        self.index = 0
        self.marks: Dict[ContractKey, float] = {}
        self.books: Dict[str, Portfolio] = {}
        self.batches: Dict[str, dict] = {}
        self.batch_count = 0
        self.fills: List[dict] = []
        self.events: List[dict] = []
        self.history: List[dict] = []
        self.decisions: List[dict] = []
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
        self._advance_to(min(self.index + n, len(self.dataset.snapshots) - 1))

    def _advance_to(self, target: int) -> None:
        """Move one snapshot at a time, so every hour is checked by the managers."""
        while self.index < target:
            self.index += 1
            self._process_snapshot()
            self._manage()

    def step_day(self) -> None:
        """Advance to the first snapshot of the next calendar day."""
        snaps = self.dataset.snapshots
        current = snaps[self.index].timestamp.date()
        i = self.index
        while i < len(snaps) - 1 and snaps[i].timestamp.date() == current:
            i += 1
        self._advance_to(i)

    # ----- account view ------------------------------------------------

    @property
    def portfolio(self) -> Portfolio:
        """The account as one merged book, rebuilt from the strategy books."""
        merged = Portfolio(self.starting_cash, self.commission)
        for book in self.books.values():
            merged.cash += book.cash
            merged.realized_pnl += book.realized_pnl
            merged.fees += book.fees
            for key, pos in book.positions.items():
                cur = merged.positions.get(key)
                qty = pos.qty + (cur.qty if cur else 0)
                if qty == 0:
                    merged.positions.pop(key, None)
                    continue
                cost = pos.avg_price * pos.qty + (cur.avg_price * cur.qty if cur else 0.0)
                merged.positions[key] = Position(pos.expiry, pos.strike, pos.option_type,
                                                 qty, cost / qty)
        return merged

    def _book(self, tag: str) -> Portfolio:
        book = self.books.get(tag)
        if book is None:
            book = self.books[tag] = Portfolio(0.0, self.commission)
        return book

    def _held_keys(self) -> List[ContractKey]:
        seen, keys = set(), []
        for book in self.books.values():
            for key in book.positions:
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
        return keys

    def _marks_for(self, portfolio: Portfolio) -> Dict[ContractKey, float]:
        return {k: self.marks.get(k, p.avg_price) for k, p in portfolio.positions.items()}

    def equity(self) -> float:
        p = self.portfolio
        return p.equity(self._marks_for(p))

    def _check_margin(self) -> None:
        p = self.portfolio
        required = margin_required({k: pos.qty for k, pos in p.positions.items()},
                                   self.snapshot.underlying)
        if p.cash < required:
            raise OrderError("Not enough cash to secure this trade")

    # ----- trading -----------------------------------------------------

    def _fill_price(self, quote, side: str) -> float:
        if side == "BUY" and quote.ask is not None:
            return quote.ask
        if side == "SELL" and quote.bid is not None:
            return quote.bid
        return quote.price

    def _checkpoint(self):
        return (copy.deepcopy(self.books), dict(self.marks), len(self.fills), self.index,
                len(self.history), len(self.events), copy.deepcopy(self.batches),
                self.batch_count, len(self.decisions))

    def _restore(self, cp) -> None:
        (self.books, self.marks, n_fills, self.index, n_hist, n_events,
         self.batches, self.batch_count, n_dec) = cp
        del self.fills[n_fills:]
        del self.history[n_hist:]
        del self.events[n_events:]
        del self.decisions[n_dec:]

    def _leg(self, expiry: Optional[date], strike: float, option_type: str,
             side: str, qty: int, tag: str) -> dict:
        snap = self.snapshot
        side = side.upper()
        if option_type == STOCK:
            if snap.underlying is None:
                raise OrderError("No underlying price at this time")
            key: ContractKey = (None, 0.0, STOCK)
            price = snap.underlying
            self.marks[key] = snap.underlying
        else:
            if expiry is None:
                raise OrderError("expiry is required for options")
            if datetime.combine(expiry, CLOSE_TIME) <= snap.timestamp:
                raise OrderError("That contract has already expired")
            key = (expiry, float(strike), option_type)
            quote = snap.quotes.get(key)
            if quote is None:
                raise OrderError("No quote for that contract at this time")
            price = self._fill_price(quote, side)
            self.marks[key] = quote.price
        fill = self._book(tag).trade(snap.timestamp, key, side, qty, price, tag, enforce=False)
        record = {
            "timestamp": snap.timestamp.isoformat(timespec="minutes"),
            "expiry": key[0].isoformat() if key[0] else None,
            "strike": key[1],
            "option_type": key[2],
            "side": fill.side,
            "qty": fill.qty,
            "price": fill.price,
            "commission": round(fill.commission, 2),
            "strategy": tag,
            "cash_flow": round(-(1 if fill.side == "BUY" else -1) * fill.qty
                               * (1 if key[2] == STOCK else MULTIPLIER) * fill.price
                               - fill.commission, 2),
        }
        self.fills.append(record)
        return record

    def _place_legs(self, legs: List[tuple], tag: str, check: bool = True) -> List[dict]:
        """Place every leg or none. Legs are (expiry, strike, option_type, side, qty).

        check=False skips the margin test, which is used for closing trades that only
        reduce risk.
        """
        checkpoint = self._checkpoint()
        try:
            records = [self._leg(e, k, o, s, q, tag) for e, k, o, s, q in legs]
            if check:
                self._check_margin()
        except OrderError:
            self._restore(checkpoint)
            raise
        return records

    def place_order(
        self,
        expiry: Optional[date],
        strike: float,
        option_type: str,
        side: str,
        qty: int,
        strategy: str = "",
    ) -> dict:
        tag = (strategy or "").strip()[:60] or UNTAGGED
        return self._place_legs([(expiry, strike, option_type.upper(), side, qty)], tag)[0]

    def _live_expiries(self) -> List[date]:
        snap = self.snapshot
        return sorted({k[0] for k in snap.quotes
                       if datetime.combine(k[0], CLOSE_TIME) > snap.timestamp})

    def open_strategy(self, name: str, contracts: int = 1,
                      expiry: Optional[date] = None, run: bool = False,
                      at: Optional[str] = None, rules: Optional[dict] = None) -> dict:
        """Open every leg of a strategy as one batch under its own tag, or none of them.

        at is an optional snapshot time such as 2025-01-10T09:00. The clock moves there
        first (forward only), and the default is the current snapshot. With run=True the
        clock then steps to the last leg's expiry, and anything the batch still holds is
        settled at intrinsic value and reported.
        """
        cp = self._checkpoint()
        try:
            return self._open_strategy(name, contracts, expiry, run, at, rules)
        except OrderError:
            self._restore(cp)
            raise

    def _open_strategy(self, name: str, contracts: int, expiry: Optional[date],
                       run: bool, at: Optional[str], rules: Optional[dict]) -> dict:
        if at is not None:
            try:
                when = datetime.fromisoformat(at)
            except ValueError:
                raise OrderError("at must look like 2025-01-10T09:00")
            if when < self.snapshot.timestamp:
                raise OrderError("That time has already passed on the clock")
            idx = self.dataset.index_at_or_after(when)
            if idx is None or self.dataset.snapshots[idx].timestamp != when:
                raise OrderError("No snapshot in the data at that time")
            if idx > self.index:
                self.step(idx - self.index)
        strat = STRATEGIES.get(name)
        if strat is None:
            raise OrderError(f"unknown strategy: {name}")
        if contracts < 1:
            raise OrderError("contracts must be at least 1")
        snap = self.snapshot
        if snap.underlying is None:
            raise OrderError("No underlying price at this time")
        live = self._live_expiries()
        if not live:
            raise OrderError("No live expiry at this time")
        if expiry is None:
            expiry = live[0]
        elif expiry not in live:
            raise OrderError("That expiry is not live at this time")
        strikes = sorted({k[1] for k in snap.quotes if k[0] == expiry})
        if not strikes:
            raise OrderError("No quotes for that expiry")
        atm = min(strikes, key=lambda k: abs(k - snap.underlying))
        far = None
        if any(leg.far for leg in strat.legs):
            later = [e for e in live if e > expiry]
            if not later:
                raise OrderError(f"{strat.label} needs a later expiry, and none is listed")
            far = later[0]

        tag = f"{strat.label} #{self.batch_count + 1}"
        legs = []
        for leg in resolve(strat, atm):
            qty = leg.ratio * contracts
            if leg.kind == STOCK:
                legs.append((None, 0.0, STOCK, leg.side, qty))
            else:
                legs.append((far if leg.far else expiry, leg.strike, leg.kind, leg.side, qty))
        fills = self._place_legs(legs, tag)
        entry_cash = self._book(tag).cash  # premium paid (negative) or received (positive)

        self.batch_count += 1
        batch = {
            "managed": True,
            "rules": self._resolve_rules(rules, entry_cash),
            "entry_cash": round(entry_cash, 2),
            "base": round(abs(entry_cash), 2),
            "hedged": False,
            "batch": tag,
            "strategy": name,
            "label": strat.label,
            "contracts": contracts,
            "expiry": expiry.isoformat(),
            "far_expiry": far.isoformat() if far else None,
            "atm": atm,
            "opened": snap.timestamp.isoformat(timespec="minutes"),
            "legs": fills,
            "closed": False,
            "result": None,
        }
        self.batches[tag] = batch
        if run:
            self._run_batch(tag)
        return batch

    # ----- management: rules checked once per snapshot -----------------

    def _resolve_rules(self, rules: Optional[dict], entry_cash: float) -> dict:
        resolved = dict(DEFAULT_RULES)
        for k, v in (rules or {}).items():
            if k in resolved and v is not None:
                resolved[k] = v
        credit = entry_cash > 0
        if resolved["take_profit"] is None:
            resolved["take_profit"] = 0.5 if credit else 1.0
        if resolved["stop_loss"] is None:
            resolved["stop_loss"] = 1.0 if credit else 0.5
        return resolved

    def _batch_state(self, tag: str):
        """P&L of a batch so far, and hours to its nearest live expiry (None if none)."""
        snap = self.snapshot
        book = self.books[tag]
        mv = sum(self.marks.get(k, p.avg_price) * p.qty * p.multiplier
                 for k, p in book.positions.items())
        expiries = [k[0] for k in book.positions if k[0] is not None]
        hours = None
        if expiries:
            hours = min((datetime.combine(e, CLOSE_TIME) - snap.timestamp).total_seconds() / 3600
                        for e in expiries)
        return book.cash + mv, hours

    def _log(self, tag: str, action: str, reason: str) -> None:
        batch = self.batches.get(tag)
        if action == "blocked" and batch is not None:
            # A blocked action is retried every hour. Log each distinct reason once.
            if batch.get("last_block") == reason:
                return
            batch["last_block"] = reason
        elif batch is not None:
            batch["last_block"] = None
        self.decisions.append({
            "timestamp": self.snapshot.timestamp.isoformat(timespec="minutes"),
            "batch": tag,
            "action": action,
            "reason": reason,
        })

    def _finish_batch(self, tag: str, action: str, reason: str) -> None:
        self.batches[tag]["closed"] = True
        self.batches[tag]["result"] = self._book_row(tag)
        self._log(tag, action, reason)

    def _close_batch(self, tag: str, reason: str) -> None:
        book = self.books[tag]
        legs = [(k[0], k[1], k[2], "SELL" if p.qty > 0 else "BUY", abs(p.qty))
                for k, p in book.positions.items()]
        try:
            self._place_legs(legs, tag, check=False)
        except OrderError as e:
            self._log(tag, "blocked", f"could not close yet: {e}. Will retry next hour.")
            return
        if not self.books[tag].positions:
            self._finish_batch(tag, "close", reason)

    def _hedge(self, tag: str, spot: float) -> None:
        book = self.books[tag]
        shorts = [(k, p) for k, p in book.positions.items() if k[2] == PUT and p.qty < 0]
        if not shorts:
            return
        (expiry, strike, _), pos = min(shorts, key=lambda kp: kp[0][1])
        hedge_strike = strike - 2 * STRIKE_STEP
        qty = abs(pos.qty)
        self.batches[tag]["hedged"] = True  # one attempt per batch
        try:
            fills = self._place_legs([(expiry, hedge_strike, PUT, "BUY", qty)], tag)
        except OrderError as e:
            self._log(tag, "blocked", f"hedge put at {hedge_strike:g} not placed: {e}")
            return
        self._log(tag, "hedge",
                  f"spot {spot:.2f} fell below the short {strike:g} put, so bought {qty} "
                  f"{hedge_strike:g} put(s) at {fills[0]['price']:.2f} as a hedge")

    @staticmethod
    def _breach_reason(book: Portfolio, spot: float, buffer: float) -> Optional[str]:
        for key, pos in book.positions.items():
            _, strike, opt = key
            if pos.qty >= 0 or opt == STOCK:
                continue
            if opt == PUT and spot < strike - buffer:
                return f"spot {spot:.2f} is more than {buffer:g} below the short {strike:g} put"
            if opt == CALL and spot > strike + buffer:
                return f"spot {spot:.2f} is more than {buffer:g} above the short {strike:g} call"
        return None

    def _manage(self) -> None:
        """Check every open managed batch at this snapshot and act on at most one rule."""
        snap = self.snapshot
        for tag in list(self.batches):
            batch = self.batches.get(tag)
            if batch is None or batch["closed"] or not batch.get("managed"):
                continue
            book = self.books.get(tag)
            if book is None or not book.positions:
                self._finish_batch(tag, "expired", "all legs settled at expiry")
                continue
            if all(k[2] == STOCK for k in book.positions):
                self._close_batch(tag, "the options have expired, so the shares are sold now")
                continue
            rules, base = batch["rules"], batch["base"]
            pnl, hours = self._batch_state(tag)
            if hours is not None and hours <= rules["exit_hours"]:
                self._close_batch(tag, f"{hours:.0f} hours to expiry, inside the "
                                       f"{rules['exit_hours']:g}-hour exit window")
                continue
            if base >= 1.0:
                stop_at = -rules["stop_loss"] * base
                target_at = rules["take_profit"] * base
                if pnl <= stop_at:
                    self._close_batch(tag, f"P&L {pnl:,.2f} reached the stop at {stop_at:,.2f}")
                    continue
                if pnl >= target_at:
                    self._close_batch(tag, f"P&L {pnl:,.2f} reached the target {target_at:,.2f}")
                    continue
            spot = snap.underlying
            if spot is None:
                continue
            breach = self._breach_reason(book, spot, rules["breach_buffer"])
            if breach:
                self._close_batch(tag, breach + ", so the position is cut")
                continue
            short_puts = [k[1] for k, p in book.positions.items() if k[2] == PUT and p.qty < 0]
            if rules["hedge"] and not batch["hedged"] and short_puts and spot < min(short_puts):
                self._hedge(tag, spot)

    def _live(self) -> List[dict]:
        rows = []
        for tag, batch in self.batches.items():
            if batch["closed"] or not batch.get("managed") or tag not in self.books:
                continue
            if not self.books[tag].positions:
                continue
            pnl, hours = self._batch_state(tag)
            rules, base = batch["rules"], batch["base"]
            has_levels = base >= 1.0
            rows.append({
                "batch": tag,
                "net": round(pnl, 2),
                "target_at": round(rules["take_profit"] * base, 2) if has_levels else None,
                "stop_at": round(-rules["stop_loss"] * base, 2) if has_levels else None,
                "hours_to_expiry": None if hours is None else round(hours, 1),
                "exit_hours": rules["exit_hours"],
                "hedged": batch["hedged"],
            })
        return rows

    def _spot_at_or_before(self, idx: int) -> float:
        snaps = self.dataset.snapshots
        for i in range(idx, -1, -1):
            if snaps[i].underlying is not None:
                return snaps[i].underlying
        raise OrderError("No underlying price in the data")

    def _run_batch(self, tag: str) -> None:
        batch = self.batches[tag]
        snaps = self.dataset.snapshots
        expiries = [date.fromisoformat(f["expiry"]) for f in batch["legs"] if f["expiry"]]
        target = None
        if expiries:
            target = self.dataset.index_at_or_after(datetime.combine(max(expiries), CLOSE_TIME))
        if target is None:
            target = len(snaps) - 1
        while self.index < target:
            self.step(1)

        spot = self._spot_at_or_before(target)
        ts = self.snapshot.timestamp.isoformat(timespec="minutes")
        book = self.books.get(tag)
        if book is not None:
            for key in list(book.positions):
                expiry, strike, opt = key
                qty = book.positions[key].qty
                price = spot if opt == STOCK else intrinsic_value(opt, strike, spot)
                realized = book.settle(key, price)
                self.events.append({
                    "timestamp": ts,
                    "type": "settled_at_end",
                    "batch": tag,
                    "expiry": expiry.isoformat() if expiry else None,
                    "strike": strike,
                    "option_type": opt,
                    "qty": qty,
                    "settle_price": round(price, 4),
                    "realized": round(realized, 2),
                })
        batch["closed"] = True
        batch["result"] = self._book_row(tag)

    def _process_snapshot(self) -> None:
        snap = self.snapshot
        for key in self._held_keys():
            if key[2] == STOCK:
                if snap.underlying is not None:
                    self.marks[key] = snap.underlying
                continue
            quote = snap.quotes.get(key)
            if quote is not None:
                self.marks[key] = quote.price
        # Settle options that have expired by the clock. Settlement uses the underlying
        # at the expiry close itself, not at whatever snapshot the clock jumped to.
        for key in self._held_keys():
            expiry, strike, opt = key
            if expiry is None or opt == STOCK:
                continue
            expiry_close = datetime.combine(expiry, CLOSE_TIME)
            if snap.timestamp < expiry_close:
                continue
            idx = self.dataset.index_at_or_after(expiry_close)
            spot = self.dataset.snapshots[idx].underlying if idx is not None else None
            if spot is None:
                continue
            settle = intrinsic_value(opt, strike, spot)
            qty = 0
            realized = 0.0
            for book in self.books.values():
                if key in book.positions:
                    qty += book.positions[key].qty
                    realized += book.settle(key, settle)
            self.marks.pop(key, None)
            self.events.append({
                "timestamp": snap.timestamp.isoformat(timespec="minutes"),
                "type": "settled",
                "expiry": expiry.isoformat(),
                "strike": strike,
                "option_type": opt,
                "qty": qty,
                "settle_price": round(settle, 4),
                "realized": round(realized, 2),
            })
        self.history.append({
            "timestamp": snap.timestamp.isoformat(timespec="minutes"),
            "equity": round(self.equity(), 2),
            "underlying": None if snap.underlying is None else round(snap.underlying, 4),
        })

    # ----- views -------------------------------------------------------

    def _book_row(self, tag: str) -> dict:
        book = self.books[tag]
        mv = sum(self.marks.get(k, p.avg_price) * p.qty * p.multiplier
                 for k, p in book.positions.items())
        net = book.cash + mv  # books start at zero cash
        return {
            "strategy": tag,
            "trades": sum(1 for f in self.fills if f["strategy"] == tag),
            "trading_gains": round(net + book.fees, 2),
            "commissions": round(book.fees, 2),
            "net": round(net, 2),
            "open_positions": len(book.positions),
        }

    def strategy_report(self) -> List[dict]:
        """Per strategy tag: trading gains before commissions, commissions, and net P&L.

        Net is the cash the tag has moved (trades, fees, settlements) plus the mark value
        of what it still holds. The tag nets sum to the account's net P&L.
        """
        rows = [self._book_row(tag) for tag in self.books]
        rows.sort(key=lambda r: r["net"], reverse=True)
        return rows

    def status(self) -> dict:
        p = self.portfolio
        marks = self._marks_for(p)
        snaps = self.dataset.snapshots
        positions = []
        for tag, book in self.books.items():
            for key, pos in book.positions.items():
                mark = self.marks.get(key, pos.avg_price)
                positions.append({
                    "expiry": pos.expiry.isoformat() if pos.expiry else None,
                    "strike": pos.strike,
                    "option_type": pos.option_type,
                    "qty": pos.qty,
                    "avg_price": round(pos.avg_price, 4),
                    "mark": round(mark, 4),
                    "unrealized": round((mark - pos.avg_price) * pos.qty * pos.multiplier, 2),
                    "strategy": tag,
                })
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
            "positions": positions,
            "strategies": self.strategy_report(),
            "batches": list(self.batches.values()),
            "live": self._live(),
            "decisions": self.decisions[-200:],
        }

    def chain(self, expiry: Optional[date] = None) -> dict:
        snap = self.snapshot
        today = snap.timestamp.date()
        expiries = sorted({k[0] for k in snap.quotes if k[0] >= today})
        # Fall back to the nearest live expiry when the requested one has lapsed or is absent.
        if expiries and (expiry is None or expiry not in expiries):
            expiry = expiries[0]
        held = self.portfolio.positions
        rows = []
        if expiry is not None:
            strikes = sorted({k[1] for k in snap.quotes if k[0] == expiry})
            for strike in strikes:
                row = {"strike": strike}
                for side, opt in (("call", CALL), ("put", PUT)):
                    q = snap.quotes.get((expiry, strike, opt))
                    key = (expiry, strike, opt)
                    pos = held.get(key)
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
