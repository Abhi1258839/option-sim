"""Run the simulator: python -m optsim --dataset synthetic"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from .data import load_dataset
from .server import create_app
from .simulation import Simulation

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FILES = {
    "synthetic": ROOT / "data" / "SYNTHETIC_expanded_hourly_option_prices.csv",
    "daily": ROOT / "data" / "SPY_daily_options_2022.csv",
}


def build_app(dataset_kind: str, path: Path, cash: float, commission: float):
    dataset = load_dataset(dataset_kind, path)

    def factory() -> Simulation:
        return Simulation(dataset, starting_cash=cash, commission=commission)

    return create_app(factory), dataset


def main() -> None:
    parser = argparse.ArgumentParser(description="Forward-only options replay simulator")
    parser.add_argument("--dataset", choices=sorted(DEFAULT_FILES), default="synthetic")
    parser.add_argument("--file", type=Path, help="CSV path (defaults to data/ for the dataset)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cash", type=float, default=100_000.0, help="starting cash")
    parser.add_argument("--commission", type=float, default=0.65, help="per option contract")
    args = parser.parse_args()

    path = args.file or DEFAULT_FILES[args.dataset]
    if not path.exists():
        raise SystemExit(f"data file not found: {path}\nSee README.md for where to put the CSVs.")

    app, dataset = build_app(args.dataset, path, args.cash, args.commission)
    print(dataset.label)
    print(f"{len(dataset.snapshots)} snapshots. Open http://{args.host}:{args.port}/")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
