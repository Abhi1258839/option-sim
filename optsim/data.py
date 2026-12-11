"""Market data loading.

Everything the simulator consumes is an OptionQuote. To add a vendor feed
(Databento, ORATS, ...), write a provider with a `quotes()` generator that
yields OptionQuote rows, plus `label` and `is_synthetic` attributes. Nothing
else needs to change.
"""

from __future__ import annotations

import bisect
import csv
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Iterable, Iterator, Optional, Protocol

CLOSE_TIME = time(16, 0)
CALL = "CALL"
PUT = "PUT"
SECONDS_PER_YEAR = 365.0 * 86400.0

ContractKey = tuple  # (expiry: date, strike: float, option_type: str)


@dataclass(frozen=True)
class OptionQuote:
    timestamp: datetime
    underlying: str
    expiry: date
    strike: float
    option_type: str  # CALL or PUT
    price: float  # mid for bid/ask sources, the single price otherwise
    bid: Optional[float]
    ask: Optional[float]
    source: str
    is_synthetic: bool
    iv: Optional[float] = None  # implied volatility when the source lists it

    @property
    def key(self) -> ContractKey:
        return (self.expiry, self.strike, self.option_type)


class MarketDataProvider(Protocol):
    label: str
    is_synthetic: bool

    def quotes(self) -> Iterator[OptionQuote]: ...


def _csv_rows(path: Path) -> Iterator[dict]:
    with open(path, newline="") as fh:
        lines = (line for line in fh if not line.startswith("#"))
        yield from csv.DictReader(lines)


def _opt_float(value: str) -> Optional[float]:
    value = (value or "").strip()
    return float(value) if value else None


@dataclass
class SyntheticCsvProvider:
    """Hourly synthetic option prices. NOT real market data."""

    path: Path
    label: str = "SYNTHETIC option prices. Not real market data."
    is_synthetic: bool = True

    def quotes(self) -> Iterator[OptionQuote]:
        for row in _csv_rows(self.path):
            yield OptionQuote(
                timestamp=datetime.strptime(row["timestamp"], "%Y-%m-%d %H:%M"),
                underlying=row["underlying"],
                expiry=date.fromisoformat(row["expiry"]),
                strike=float(row["strike"]),
                option_type=row["option_type"].strip().upper(),
                price=float(row["price"]),
                bid=None,
                ask=None,
                source="synthetic",
                is_synthetic=True,
                iv=_opt_float(row.get("implied_vol", "")),
            )


@dataclass
class DailyCsvProvider:
    """End-of-day option quotes with bid and ask. Sparse real-data sample."""

    path: Path
    label: str = "SPY end-of-day option quotes (partial 2022 sample, real data)"
    is_synthetic: bool = False

    def quotes(self) -> Iterator[OptionQuote]:
        for row in _csv_rows(self.path):
            price = _opt_float(row["close_or_mid"])
            bid = _opt_float(row["bid"])
            ask = _opt_float(row["ask"])
            if price is None:
                continue  # skip rows with no usable price
            yield OptionQuote(
                timestamp=datetime.combine(date.fromisoformat(row["date"]), CLOSE_TIME),
                underlying=row["underlying"],
                expiry=date.fromisoformat(row["expiry"]),
                strike=float(row["strike"]),
                option_type=row["option_type"].strip().upper(),
                price=price,
                bid=bid,
                ask=ask,
                source=row["source"],
                is_synthetic=False,
            )


def estimate_underlying(
    ts: datetime,
    quotes: dict,
    rate: float,
    dividend_yield: float,
) -> Optional[float]:
    """Estimate the underlying price at ts from put-call parity.

    C - P = S*exp(-qT) - K*exp(-rT), so S = (C - P + K*exp(-rT)) * exp(qT).
    The median over every strike and expiry that has both a call and a put.
    The result is an estimate, not a quoted price.
    """
    calls = {(q.expiry, q.strike): q.price for q in quotes.values() if q.option_type == CALL}
    puts = {(q.expiry, q.strike): q.price for q in quotes.values() if q.option_type == PUT}
    estimates = []
    for (expiry, strike), call_px in calls.items():
        put_px = puts.get((expiry, strike))
        if put_px is None:
            continue
        seconds = (datetime.combine(expiry, CLOSE_TIME) - ts).total_seconds()
        t = max(seconds / SECONDS_PER_YEAR, 1e-4)
        estimates.append(
            (call_px - put_px + strike * math.exp(-rate * t)) * math.exp(dividend_yield * t)
        )
    if not estimates:
        return None
    return statistics.median(estimates)


@dataclass
class Snapshot:
    timestamp: datetime
    quotes: dict  # ContractKey -> OptionQuote
    underlying: Optional[float]


class Dataset:
    """All quotes grouped into time-ordered snapshots."""

    def __init__(
        self,
        label: str,
        is_synthetic: bool,
        quotes: Iterable[OptionQuote],
        rate: float,
        dividend_yield: float,
    ) -> None:
        grouped: dict = defaultdict(dict)
        symbol = None
        for q in quotes:
            grouped[q.timestamp][q.key] = q
            symbol = q.underlying
        if not grouped:
            raise ValueError("no quotes loaded")
        self.label = label
        self.is_synthetic = is_synthetic
        self.rate = rate
        self.dividend_yield = dividend_yield
        self.underlying_symbol = symbol
        self.snapshots = [
            Snapshot(ts, grouped[ts], estimate_underlying(ts, grouped[ts], rate, dividend_yield))
            for ts in sorted(grouped)
        ]
        self._timestamps = [s.timestamp for s in self.snapshots]

    def index_at_or_after(self, ts: datetime) -> Optional[int]:
        """Index of the first snapshot at or after ts, or None if the data ends before ts."""
        i = bisect.bisect_left(self._timestamps, ts)
        return i if i < len(self._timestamps) else None


def load_dataset(kind: str, path: Path) -> Dataset:
    if kind == "synthetic":
        provider = SyntheticCsvProvider(path)
        # Matches the rate and yield in the synthetic file's header.
        return Dataset(provider.label, True, provider.quotes(), rate=0.04, dividend_yield=0.013)
    if kind == "daily":
        provider = DailyCsvProvider(path)
        # Approximate 2022 rate and SPY dividend yield. The underlying is an estimate.
        return Dataset(provider.label, False, provider.quotes(), rate=0.01, dividend_yield=0.015)
    raise ValueError(f"unknown dataset kind: {kind}")
