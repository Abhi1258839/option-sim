"""Hosted entry point for Render (and any other host).

Reads settings from environment variables so the same code runs locally and in the cloud:
  OPTSIM_DATASET     synthetic (default) or daily
  OPTSIM_DATA_FILE   optional path to a CSV; defaults to data/ for the dataset
  OPTSIM_CASH        starting cash, default 100000
  OPTSIM_COMMISSION  per option contract, default 0.65

Start command: uvicorn optsim.web:app --host 0.0.0.0 --port $PORT
"""

import os
from pathlib import Path

from .__main__ import DEFAULT_FILES, build_app

kind = os.environ.get("OPTSIM_DATASET", "synthetic")
if kind not in DEFAULT_FILES:
    raise RuntimeError(f"OPTSIM_DATASET must be one of {sorted(DEFAULT_FILES)}")
data_file = Path(os.environ.get("OPTSIM_DATA_FILE") or DEFAULT_FILES[kind])
if not data_file.exists():
    raise RuntimeError(f"data file not found: {data_file}")

app, _dataset = build_app(
    kind,
    data_file,
    cash=float(os.environ.get("OPTSIM_CASH", "100000")),
    commission=float(os.environ.get("OPTSIM_COMMISSION", "0.65")),
)
