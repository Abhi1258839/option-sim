"""Expand the synthetic chain so every expiry has a full strike ladder.

Method (still synthetic, not market data):
  1. Underlying at each hourly timestamp is estimated from put-call parity in the original file.
  2. Sigma is the median implied vol already in the original file at that timestamp.
  3. For each expiry the file lists at that timestamp, strikes run from ATM-20 to ATM+20 in $5 steps.
  4. Prices are Black-Scholes with r=4% and q=1.3%, the same parameters the original file states.
Run: python tools/expand_synthetic.py <original.csv> <output.csv>
"""
import csv
import math
import sys
from collections import defaultdict
from datetime import date, datetime, time
from pathlib import Path
from statistics import median

from optsim.data import CLOSE_TIME, load_dataset

R, Q = 0.04, 0.013


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(spot, strike, t, sigma, opt):
    if t <= 0:
        return max(spot - strike, 0.0) if opt == "CALL" else max(strike - spot, 0.0)
    d1 = (math.log(spot / strike) + (R - Q + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    if opt == "CALL":
        return spot * math.exp(-Q * t) * norm_cdf(d1) - strike * math.exp(-R * t) * norm_cdf(d2)
    return strike * math.exp(-R * t) * norm_cdf(-d2) - spot * math.exp(-Q * t) * norm_cdf(-d1)


def main(src: Path, dst: Path) -> None:
    ds = load_dataset("synthetic", src)
    ivs = defaultdict(list)
    expiries = defaultdict(set)
    with open(src) as fh:
        rows = csv.DictReader(l for l in fh if not l.startswith("#"))
        for r in rows:
            ts = datetime.strptime(r["timestamp"], "%Y-%m-%d %H:%M")
            ivs[ts].append(float(r["implied_vol"]))
            expiries[ts].add(date.fromisoformat(r["expiry"]))
    count = 0
    with open(dst, "w", newline="") as out:
        out.write("# SYNTHETIC DATA - NOT REAL MARKET DATA. For testing only.\n")
        out.write("# Expanded from SYNTHETIC_hourly_option_prices.csv: full $5 strike ladder per expiry.\n")
        out.write("# Underlying from put-call parity in the original file. Black-Scholes, r=4%, q=1.3%.\n")
        w = csv.writer(out)
        w.writerow(["timestamp", "underlying", "strike", "expiry", "option_type", "implied_vol", "price", "data_type"])
        for snap in ds.snapshots:
            ts = snap.timestamp
            if snap.underlying is None or ts not in ivs:
                continue
            sigma = median(ivs[ts])
            atm = round(snap.underlying / 5) * 5
            for exp in sorted(expiries[ts]):
                t = (datetime.combine(exp, CLOSE_TIME) - ts).total_seconds() / (365 * 86400)
                for k in range(atm - 20, atm + 21, 5):
                    for opt in ("CALL", "PUT"):
                        px = max(bs_price(snap.underlying, k, t, sigma, opt), 0.01)
                        w.writerow([ts.strftime("%Y-%m-%d %H:%M"), "SYNTHETIC_UNDERLYING", f"{k:.2f}",
                                    exp.isoformat(), opt, f"{sigma:.4f}", f"{px:.2f}", "SYNTHETIC"])
                        count += 1
    print(f"wrote {count} rows to {dst}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
