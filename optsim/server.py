"""FastAPI app: JSON API plus the static UI. Local-first: bind to 127.0.0.1 by default."""

from __future__ import annotations

import threading
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .portfolio import OrderError
from .backtest import STRATEGIES as BACKTEST_STRATEGIES
from .backtest import TradeConfig, default_expiry, listed_expiries, run_trade
from .simulation import Simulation
from .strategies import list_strategies

STATIC_DIR = Path(__file__).parent / "static"


class StepIn(BaseModel):
    n: int = Field(1, ge=1, le=100_000)
    days: bool = False


class OrderIn(BaseModel):
    expiry: Optional[date] = None
    strike: float = 0.0
    option_type: str = Field(..., pattern="^(CALL|PUT|STOCK|call|put|stock)$")
    side: str = Field(..., pattern="^(BUY|SELL|buy|sell)$")
    qty: int = Field(..., ge=1, le=1_000_000)
    strategy: str = Field("", max_length=60)


class RulesIn(BaseModel):
    # take_profit and stop_loss are fractions of the entry premium. None means auto.
    take_profit: Optional[float] = Field(None, ge=0, le=10)
    stop_loss: Optional[float] = Field(None, ge=0, le=10)
    exit_hours: float = Field(24.0, ge=0, le=24 * 365)
    breach_buffer: float = Field(5.0, ge=0, le=100)
    hedge: bool = True


class StrategyIn(BaseModel):
    name: str = Field(..., max_length=40)
    contracts: int = Field(1, ge=1, le=10_000)
    expiry: Optional[date] = None
    run: bool = False
    at: Optional[str] = Field(None, max_length=32)
    rules: RulesIn = Field(default_factory=RulesIn)


class BacktestIn(BaseModel):
    entry: str = Field(..., max_length=32)
    expiry: date
    strategy: str = Field("long_call", max_length=40)
    offset_pct: float = Field(0.0, ge=-50, le=50)
    width_pct: float = Field(5.0, gt=0, le=50)
    capital: float = Field(100_000.0, gt=0, le=1e9)
    sizing_mode: str = Field("percent", pattern="^(percent|contracts)$")
    sizing_value: float = Field(10.0, gt=0, le=1_000_000)
    stop_loss_pct: Optional[float] = Field(50.0, ge=0, le=10_000)
    take_profit_pct: Optional[float] = Field(100.0, ge=0, le=10_000)
    trailing_stop_pct: Optional[float] = Field(None, ge=0, le=10_000)
    time_exit_hours: Optional[float] = Field(None, ge=0, le=24 * 365)
    hedge_loss_pct: Optional[float] = Field(None, ge=0, le=10_000)
    max_subtrades: int = Field(3, ge=0, le=20)
    commission: float = Field(0.65, ge=0, le=100)
    slippage: float = Field(0.05, ge=0, le=100)


def _parse_ts(text: str) -> datetime:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise OrderError("time must look like 2025-03-03T10:00")


def create_app(sim_factory: Callable[[], Simulation]) -> FastAPI:
    app = FastAPI(title="Options replay simulator", version="0.3.0")
    lock = threading.Lock()
    state = {"sim": sim_factory()}

    @app.exception_handler(OrderError)
    async def _order_error(_: Request, exc: OrderError):
        return JSONResponse(status_code=400, content={"error": str(exc)})

    @app.get("/api/status")
    def status():
        with lock:
            return state["sim"].status()

    @app.get("/api/chain")
    def chain(expiry: Optional[date] = Query(None)):
        with lock:
            return state["sim"].chain(expiry)

    @app.get("/api/history")
    def history():
        with lock:
            sim = state["sim"]
            return {"history": sim.history, "fills": sim.fills, "events": sim.events}

    @app.post("/api/step")
    def step(body: StepIn):
        with lock:
            sim = state["sim"]
            if body.days:
                sim.step_day()
            else:
                sim.step(body.n)
            return sim.status()

    @app.post("/api/order")
    def order(body: OrderIn):
        with lock:
            sim = state["sim"]
            fill = sim.place_order(
                expiry=body.expiry,
                strike=body.strike,
                option_type=body.option_type,
                side=body.side,
                qty=body.qty,
                strategy=body.strategy,
            )
            return {"fill": fill, "status": sim.status()}

    @app.get("/api/strategies")
    def strategies():
        return {"strategies": list_strategies()}

    @app.post("/api/strategy")
    def strategy(body: StrategyIn):
        with lock:
            sim = state["sim"]
            batch = sim.open_strategy(body.name, body.contracts, body.expiry, body.run, body.at,
                                         body.rules.model_dump())
            return {"batch": batch, "status": sim.status()}

    @app.get("/api/backtest/meta")
    def backtest_meta(entry: Optional[str] = Query(None, max_length=32)):
        with lock:
            ds = state["sim"].dataset
        ts = _parse_ts(entry) if entry else ds.snapshots[0].timestamp
        expiries = listed_expiries(ds, ts)
        snap = ds.snapshots[ds.index_at_or_after(ts)]
        best = default_expiry(expiries, ts)
        return {
            "symbol": ds.underlying_symbol,
            "start": ds.snapshots[0].timestamp.isoformat(timespec="minutes"),
            "end": ds.snapshots[-1].timestamp.isoformat(timespec="minutes"),
            "entry": ts.isoformat(timespec="minutes"),
            "underlying": None if snap.underlying is None else round(snap.underlying, 4),
            "expiries": [e.isoformat() for e in expiries],
            "default_expiry": best.isoformat() if best else None,
            "strategies": [{"name": k, "label": v} for k, v in BACKTEST_STRATEGIES.items()],
        }

    @app.post("/api/backtest")
    def backtest(body: BacktestIn):
        with lock:
            ds = state["sim"].dataset
        cfg = TradeConfig(
            entry=_parse_ts(body.entry), expiry=body.expiry, strategy=body.strategy,
            offset_pct=body.offset_pct, capital=body.capital, sizing_mode=body.sizing_mode,
            sizing_value=body.sizing_value, stop_loss_pct=body.stop_loss_pct,
            take_profit_pct=body.take_profit_pct, trailing_stop_pct=body.trailing_stop_pct,
            time_exit_hours=body.time_exit_hours, hedge_loss_pct=body.hedge_loss_pct,
            max_subtrades=body.max_subtrades, commission=body.commission,
            slippage=body.slippage, width_pct=body.width_pct,
        )
        return run_trade(ds, cfg)

    @app.post("/api/reset")
    def reset():
        with lock:
            state["sim"] = sim_factory()
            return state["sim"].status()

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
