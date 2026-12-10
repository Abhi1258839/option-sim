import math
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from optsim.data import CALL, PUT, Dataset, OptionQuote, estimate_underlying, load_dataset
from optsim.portfolio import MULTIPLIER, OrderError, Portfolio, STOCK
from optsim.server import create_app
from optsim.simulation import Simulation, intrinsic_value

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2025, 1, 6, 9, 0)
EXP = date(2025, 1, 10)


def q(ts, exp, strike, opt, price, bid=None, ask=None, synth=True):
    return OptionQuote(ts, "TEST", exp, float(strike), opt, price, bid, ask, "test", synth)


def parity_chain(ts, spot, exp, strikes, rate=0.0, div=0.0, synth=True):
    """Calls and puts priced by put-call parity so the underlying estimate is exact."""
    t = (datetime.combine(exp, datetime.min.time().replace(hour=16)) - ts).total_seconds() / (365 * 86400)
    out = []
    for k in strikes:
        c = spot * math.exp(-div * t) - k * math.exp(-rate * t) + 2.0
        p = 2.0
        out.append(q(ts, exp, k, CALL, round(c, 4), synth=synth))
        out.append(q(ts, exp, k, PUT, round(p, 4), synth=synth))
    return out


def make_dataset(snapshots_quotes):
    quotes = []
    for qs in snapshots_quotes:
        quotes.extend(qs)
    return Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0)


class PortfolioTests(unittest.TestCase):
    def test_long_round_trip_pnl(self):
        p = Portfolio(10_000, commission_per_contract=0)
        key = (EXP, 100.0, CALL)
        p.trade(T0, key, "BUY", 2, 3.0)
        self.assertAlmostEqual(p.cash, 10_000 - 2 * 3.0 * MULTIPLIER)
        p.trade(T0, key, "SELL", 2, 4.0)
        self.assertAlmostEqual(p.realized_pnl, 2 * 1.0 * MULTIPLIER)
        self.assertAlmostEqual(p.equity({}), 10_000 + 200)
        self.assertEqual(p.positions, {})

    def test_equity_matches_start_plus_realized_plus_unrealized(self):
        p = Portfolio(50_000, commission_per_contract=0.65)
        key = (EXP, 100.0, PUT)
        p.trade(T0, key, "SELL", 3, 2.0)  # cash-secured put: 100 * 3 = 30,000 collateral
        marks = {key: 1.5}
        self.assertAlmostEqual(p.equity(marks), p.starting_cash + p.realized_pnl + p.unrealized_pnl(marks))

    def test_naked_call_rejected(self):
        p = Portfolio(100_000)
        with self.assertRaises(OrderError):
            p.trade(T0, (EXP, 100.0, CALL), "SELL", 1, 2.0)

    def test_short_put_needs_collateral(self):
        p = Portfolio(1_000)
        with self.assertRaises(OrderError):
            p.trade(T0, (EXP, 100.0, PUT), "SELL", 1, 2.0)  # needs 10,000

    def test_insufficient_cash_for_long(self):
        p = Portfolio(100)
        with self.assertRaises(OrderError):
            p.trade(T0, (EXP, 100.0, CALL), "BUY", 1, 2.0)

    def test_short_shares_rejected(self):
        p = Portfolio(100_000, commission_per_contract=0)
        with self.assertRaises(OrderError):
            p.trade(T0, (None, 0.0, STOCK), "SELL", 5, 50.0)

    def test_flip_long_to_short_realizes_then_reopens_position(self):
        p = Portfolio(100_000, commission_per_contract=0)
        key = (EXP, 100.0, PUT)
        p.trade(T0, key, "BUY", 2, 3.0)
        p.trade(T0, key, "SELL", 3, 5.0)  # closes 2 long at +2 each, opens 1 short
        self.assertEqual(p.positions[key].qty, -1)
        self.assertAlmostEqual(p.positions[key].avg_price, 5.0)
        self.assertAlmostEqual(p.realized_pnl, 2 * 2.0 * MULTIPLIER)

    def test_qty_validation(self):
        p = Portfolio(100_000)
        with self.assertRaises(OrderError):
            p.trade(T0, (EXP, 100.0, CALL), "BUY", 0, 1.0)
        with self.assertRaises(OrderError):
            p.trade(T0, (EXP, 100.0, CALL), "BUY", 1.5, 1.0)

    def test_settle_expired_long_call(self):
        p = Portfolio(10_000, commission_per_contract=0)
        key = (EXP, 100.0, CALL)
        p.trade(T0, key, "BUY", 1, 2.0)
        realized = p.settle(key, intrinsic_value(CALL, 100.0, 105.0))
        self.assertAlmostEqual(realized, (5.0 - 2.0) * MULTIPLIER)
        self.assertAlmostEqual(p.cash, 10_000 - 200 + 500)


class EstimateTests(unittest.TestCase):
    def test_parity_recovers_underlying(self):
        qs = parity_chain(T0, 500.0, EXP, [490, 500, 510], rate=0.04, div=0.013)
        est = estimate_underlying(T0, {x.key: x for x in qs}, 0.04, 0.013)
        self.assertAlmostEqual(est, 500.0, places=2)

    def test_expanded_chain_has_full_strike_ladder(self):
        f = ROOT / "data" / "SYNTHETIC_expanded_hourly_option_prices.csv"
        if not f.exists():
            self.skipTest("data file not present")
        ds = load_dataset("synthetic", f)
        sim = Simulation(ds, 100_000, 0)
        self.assertGreaterEqual(len(sim.chain()["rows"]), 9)
        for _ in range(20):
            sim.step(1)
        self.assertGreaterEqual(len(sim.chain()["rows"]), 9)

    def test_intrinsic(self):
        self.assertEqual(intrinsic_value(CALL, 100, 110), 10)
        self.assertEqual(intrinsic_value(PUT, 100, 110), 0)


class SimulationTests(unittest.TestCase):
    def setUp(self):
        self.ts = [T0, datetime(2025, 1, 6, 10, 0), datetime(2025, 1, 10, 9, 0),
                   datetime(2025, 1, 10, 16, 0), datetime(2025, 1, 11, 9, 0)]
        snaps = [parity_chain(ts, 100.0 + i * 5, EXP, [100.0]) for i, ts in enumerate(self.ts)]
        self.ds = make_dataset(snaps)
        self.sim = Simulation(self.ds, starting_cash=10_000, commission=0)

    def test_fill_and_mark(self):
        call_key = (EXP, 100.0, CALL)
        self.sim.place_order(EXP, 100.0, "CALL", "BUY", 1, strategy="long call")
        self.assertIn(call_key, self.sim.portfolio.positions)
        self.sim.step(1)
        st = self.sim.status()
        self.assertEqual(len(st["positions"]), 1)
        self.assertEqual(st["strategies"][0]["strategy"], "long call")

    def test_cannot_trade_missing_contract(self):
        with self.assertRaises(OrderError):
            self.sim.place_order(EXP, 999.0, "CALL", "BUY", 1)

    def test_settlement_at_expiry(self):
        self.sim.place_order(EXP, 100.0, "PUT", "SELL", 1)  # collateral 10,000 == cash
        self.sim.step(3)  # reaches expiry close at 16:00 with spot 115
        self.assertEqual(self.sim.portfolio.positions, {})
        self.assertEqual(len(self.sim.events), 1)
        self.assertEqual(self.sim.events[0]["type"], "settled")

    def test_settlement_uses_expiry_close_even_when_clock_jumps_past(self):
        self.sim.place_order(EXP, 100.0, "CALL", "BUY", 1)
        self.sim.step(4)  # jumps past 16:00 on expiry; spot at 16:00 is 115, next day is 120
        self.assertEqual(self.sim.events[0]["settle_price"], 15.0)

    def test_strategy_nets_sum_to_account_net_pnl(self):
        self.sim = Simulation(self.ds, starting_cash=50_000, commission=0.65)
        self.sim.place_order(EXP, 100.0, "CALL", "BUY", 1, strategy="a")
        self.sim.place_order(EXP, 100.0, "PUT", "SELL", 1, strategy="b")
        self.sim.step(2)
        self.sim.place_order(None, 0, "STOCK", "BUY", 3, strategy="a")
        self.sim.step(3)  # past expiry: both options settle
        st = self.sim.status()
        total = round(sum(r["net"] for r in st["strategies"]), 2)
        self.assertAlmostEqual(total, st["net_pnl"], places=2)

    def test_step_day_moves_to_next_date(self):
        self.sim.step_day()
        self.assertEqual(self.sim.snapshot.timestamp.date(), date(2025, 1, 10))

    def test_forward_only_clamps_at_end(self):
        self.sim.step(100)
        self.assertTrue(self.sim.at_end)

    def test_stock_trade_marks_to_underlying(self):
        self.sim.place_order(None, 0, "STOCK", "BUY", 10)
        self.sim.step(1)
        pos = self.sim.status()["positions"][0]
        self.assertEqual(pos["option_type"], STOCK)
        self.assertAlmostEqual(pos["mark"], 105.0, places=2)


class DataFileTests(unittest.TestCase):
    def test_synthetic_fixture_loads(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.csv"
            f.write_text("# SYNTHETIC\n"
                         "timestamp,underlying,strike,expiry,option_type,implied_vol,price,data_type\n"
                         "2025-01-06 09:00,SYN,100.00,2025-01-10,CALL,0.2,1.5,SYNTHETIC\n")
            ds = load_dataset("synthetic", f)
            self.assertTrue(ds.is_synthetic)
            self.assertEqual(len(ds.snapshots), 1)

    def test_real_synthetic_file_if_present(self):
        f = ROOT / "data" / "SYNTHETIC_expanded_hourly_option_prices.csv"
        if not f.exists():
            self.skipTest("data file not present")
        ds = load_dataset("synthetic", f)
        self.assertGreater(len(ds.snapshots), 1000)
        self.assertTrue(all(s.underlying is not None for s in ds.snapshots[:50]))


class ServerTests(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        ts = [T0, datetime(2025, 1, 6, 10, 0)]
        self.ds = make_dataset([parity_chain(t, 100.0, EXP, [100.0]) for t in ts])
        app = create_app(lambda: Simulation(self.ds, 10_000, 0))
        self.client = TestClient(app)

    def test_status_and_order(self):
        st = self.client.get("/api/status").json()
        self.assertTrue(st["is_synthetic"])
        r = self.client.post("/api/order", json={"expiry": "2025-01-10", "strike": 100,
                                                 "option_type": "CALL", "side": "BUY",
                                                 "qty": 1, "strategy": "test"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["fill"]["side"], "BUY")

    def test_bad_order_returns_400(self):
        r = self.client.post("/api/order", json={"expiry": "2025-01-10", "strike": 50,
                                                 "option_type": "CALL", "side": "BUY", "qty": 1})
        self.assertEqual(r.status_code, 400)
        self.assertIn("No quote", r.json()["error"])

    def test_validation_rejects_bad_type(self):
        r = self.client.post("/api/order", json={"expiry": "2025-01-10", "strike": 100,
                                                 "option_type": "FUTURE", "side": "BUY", "qty": 1})
        self.assertEqual(r.status_code, 422)

    def test_index_served(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn(b"Options replay simulator", r.content)

    def test_reset(self):
        self.client.post("/api/step", json={"n": 1})
        r = self.client.post("/api/reset", json={})
        self.assertEqual(r.json()["index"], 0)


if __name__ == "__main__":
    unittest.main()
