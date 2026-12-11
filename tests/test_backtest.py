import math
import unittest
from datetime import date, datetime

from optsim.backtest import TradeConfig, bs_greeks, bs_price, build_legs, run_trade
from optsim.data import CALL, PUT, Dataset, OptionQuote
from optsim.portfolio import OrderError

EXP = date(2025, 1, 10)
CLOSE = datetime(2025, 1, 10, 16, 0)
T0 = datetime(2025, 1, 6, 9, 0)
VOL = 0.2
SLIP = 0.05
COMM = 0.65


def years(ts):
    return (CLOSE - ts).total_seconds() / (365 * 86400)


def dataset(points):
    """points: (timestamp, spot). Quotes are Black-Scholes at 20% vol with r = q = 0,
    so put-call parity holds and the underlying estimate equals spot."""
    quotes = []
    for ts, spot in points:
        t = years(ts)
        for k in range(80, 121, 5):
            k = float(k)
            for kind in (CALL, PUT):
                quotes.append(OptionQuote(ts, "XYZ", EXP, k, kind, bs_price(kind, spot, k, t, 0, 0, VOL),
                                          None, None, "test", True, VOL))
    return Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0)


def cfg(**kw):
    base = dict(entry=T0, expiry=EXP, strategy="long_call", offset_pct=0.0, capital=100_000,
                sizing_mode="contracts", sizing_value=1, stop_loss_pct=50, take_profit_pct=100,
                trailing_stop_pct=None, time_exit_hours=None, commission=COMM, slippage=SLIP,
                width_pct=5.0)
    base.update(kw)
    return TradeConfig(**base)


def call(spot, k, ts):
    return bs_price(CALL, spot, k, years(ts), 0, 0, VOL)


class BlackScholesTests(unittest.TestCase):
    def test_textbook_values(self):
        # S = K = 100, one year, 20% vol, no rates: d1 = 0.1, d2 = -0.1.
        # Call = 100 N(0.1) - 100 N(-0.1) = 7.9656, and the put equals it by parity.
        self.assertAlmostEqual(bs_price(CALL, 100, 100, 1, 0, 0, 0.2), 7.9656, places=4)
        self.assertAlmostEqual(bs_price(PUT, 100, 100, 1, 0, 0, 0.2), 7.9656, places=4)
        self.assertAlmostEqual(bs_greeks(CALL, 100, 100, 1, 0, 0, 0.2)["delta"], 0.5398, places=4)

    def test_put_call_parity_with_rates(self):
        s, k, t, r, q, v = 100, 105, 0.5, 0.04, 0.013, 0.25
        lhs = bs_price(CALL, s, k, t, r, q, v) - bs_price(PUT, s, k, t, r, q, v)
        self.assertAlmostEqual(lhs, s * math.exp(-q * t) - k * math.exp(-r * t), places=10)

    def test_expired_price_is_intrinsic(self):
        self.assertEqual(bs_price(CALL, 110, 100, 0, 0, 0, 0.2), 10)
        self.assertEqual(bs_price(PUT, 110, 100, 0, 0, 0, 0.2), 0)


class StrikeTests(unittest.TestCase):
    def test_strike_is_price_times_offset(self):
        # The spec example: XYZ at 100 with +5% gives 105; at 103 it gives 108.15.
        self.assertAlmostEqual(build_legs("long_call", 100, 5, 5)[0].strike, 105.0)
        self.assertAlmostEqual(build_legs("long_call", 103, 5, 5)[0].strike, 108.15)


class SingleTradeTests(unittest.TestCase):
    def assert_cash_matches_net(self, res):
        # Every dollar of P&L must come from a recorded fill.
        self.assertAlmostEqual(sum(f["cash"] for f in res["fills"]), res["summary"]["net_pnl"], places=1)

    def test_long_call_held_to_expiry_settles_at_intrinsic(self):
        mid = datetime(2025, 1, 8, 9, 0)
        res = run_trade(dataset([(T0, 100), (mid, 100), (CLOSE, 110)]), cfg(stop_loss_pct=95))
        s = res["summary"]
        self.assertEqual(s["exit_reason"], "expiry settlement")
        # Bought at the model price plus slippage; settles at 110 - 100 = 10 per share.
        fill = call(100, 100, T0) + SLIP
        expected = (10 - fill) * 100 - COMM
        self.assertAlmostEqual(s["net_pnl"], round(expected, 2), places=2)
        self.assertEqual(s["exit_time"], "2025-01-10T16:00")
        self.assert_cash_matches_net(res)

    def test_stop_loss_closes_at_that_hours_price(self):
        hit = datetime(2025, 1, 6, 10, 0)
        res = run_trade(dataset([(T0, 100), (hit, 80), (CLOSE, 100)]), cfg())
        s = res["summary"]
        self.assertEqual(s["exit_reason"], "stop loss")
        self.assertEqual(s["exit_time"], "2025-01-06T10:00")
        entry_fill = call(100, 100, T0) + SLIP
        exit_fill = max(call(80, 100, hit) - SLIP, 0.0)
        expected = (exit_fill - entry_fill) * 100 - 2 * COMM
        self.assertAlmostEqual(s["net_pnl"], round(expected, 2), places=2)
        # The stop is 50% of the capital at risk, which is the premium paid.
        self.assertAlmostEqual(res["levels"]["stop_at"], -0.5 * entry_fill * 100, places=2)
        self.assert_cash_matches_net(res)

    def test_take_profit_closes_when_target_reached(self):
        hit = datetime(2025, 1, 6, 10, 0)
        res = run_trade(dataset([(T0, 100), (hit, 120), (CLOSE, 100)]), cfg())
        s = res["summary"]
        self.assertEqual(s["exit_reason"], "take profit")
        expected = ((call(120, 100, hit) - SLIP) - (call(100, 100, T0) + SLIP)) * 100 - 2 * COMM
        self.assertAlmostEqual(s["net_pnl"], round(expected, 2), places=2)
        self.assert_cash_matches_net(res)

    def test_trailing_stop_exits_after_a_pullback_from_the_peak(self):
        up, back = datetime(2025, 1, 6, 10, 0), datetime(2025, 1, 6, 11, 0)
        res = run_trade(dataset([(T0, 100), (up, 110), (back, 105), (CLOSE, 100)]),
                        cfg(take_profit_pct=None, trailing_stop_pct=20))
        self.assertEqual(res["summary"]["exit_reason"], "trailing stop")
        self.assertEqual(res["summary"]["exit_time"], "2025-01-06T11:00")
        self.assert_cash_matches_net(res)

    def test_time_exit_closes_inside_the_window(self):
        late = datetime(2025, 1, 10, 9, 0)  # 7 hours before the 16:00 expiry
        res = run_trade(dataset([(T0, 100), (late, 100), (CLOSE, 100)]),
                        cfg(stop_loss_pct=None, time_exit_hours=24))
        self.assertEqual(res["summary"]["exit_reason"], "time exit")
        self.assertEqual(res["summary"]["exit_time"], "2025-01-10T09:00")
        self.assert_cash_matches_net(res)

    def test_bull_call_spread_settles_at_spread_payoff(self):
        res = run_trade(dataset([(T0, 100), (CLOSE, 110)]),
                        cfg(strategy="bull_call_debit", stop_loss_pct=None, take_profit_pct=None))
        # Long 100 call, short 105 call. At 110 the spread is worth 10 - 5 = 5 per share.
        long_fill = call(100, 100, T0) + SLIP
        short_fill = max(call(100, 105, T0) - SLIP, 0.0)  # a sale can't fill below zero
        expected = (5 - (long_fill - short_fill)) * 100 - 2 * COMM
        self.assertAlmostEqual(res["summary"]["net_pnl"], round(expected, 2), places=2)
        self.assert_cash_matches_net(res)

    def test_iron_condor_risk_is_width_minus_credit(self):
        res = run_trade(dataset([(T0, 100), (CLOSE, 100)]),
                        cfg(strategy="iron_condor", offset_pct=5, stop_loss_pct=None,
                            take_profit_pct=None, slippage=0.0))  # 4-day wings are cents
        legs = res["legs"]
        self.assertEqual([round(l["strike"], 2) for l in legs], [105.0, 110.0, 95.0, 90.0])
        credit = sum(-l["side"] * l["entry_fill"] for l in legs) * 100
        self.assertGreater(credit, 0)
        self.assertAlmostEqual(res["summary"]["capital_at_risk"], round(500 - credit, 2), places=2)
        # Expiry at 100 is between the short strikes, so the whole credit is kept.
        self.assertAlmostEqual(res["summary"]["net_pnl"], round(credit - 4 * COMM, 2), places=2)
        self.assert_cash_matches_net(res)

    def test_gross_minus_costs_is_net(self):
        res = run_trade(dataset([(T0, 100), (CLOSE, 110)]), cfg(strategy="bull_call_debit"))
        s = res["summary"]
        self.assertAlmostEqual(s["gross_pnl"] - s["commissions"] - s["slippage"], s["net_pnl"], places=1)

    def test_percent_sizing(self):
        res = run_trade(dataset([(T0, 100), (CLOSE, 100)]),
                        cfg(capital=10_000, sizing_mode="percent", sizing_value=10))
        per_contract = (call(100, 100, T0) + SLIP) * 100
        self.assertEqual(res["summary"]["contracts"], int(1_000 // per_contract))

    def test_hourly_ticks_cover_every_hour_until_exit(self):
        hours = [datetime(2025, 1, 6, h, 0) for h in range(9, 17)]
        res = run_trade(dataset([(h, 100) for h in hours] + [(CLOSE, 100)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.assertEqual([t["timestamp"] for t in res["ticks"]][:8],
                         [h.isoformat(timespec="minutes") for h in hours])
        self.assertEqual(res["ticks"][-1]["timestamp"], "2025-01-10T16:00")
        self.assertEqual([e["action"] for e in res["log"]], ["ENTER", "EXIT"])

    def test_bad_inputs_are_rejected(self):
        ds = dataset([(T0, 100), (CLOSE, 100)])
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(entry=datetime(2025, 1, 6, 9, 30)))  # not an hourly snapshot
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(expiry=date(2025, 1, 3)))  # before entry
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(capital=10, sizing_mode="percent", sizing_value=10))


class BacktestServerTests(unittest.TestCase):
    def test_meta_and_run_over_http(self):
        from fastapi.testclient import TestClient
        from optsim.server import create_app
        from optsim.simulation import Simulation
        ds = dataset([(T0, 100), (CLOSE, 110)])
        client = TestClient(create_app(lambda: Simulation(ds, 100_000, 0.65)))
        meta = client.get("/api/backtest/meta", params={"entry": "2025-01-06T09:00"}).json()
        self.assertEqual(meta["expiries"], ["2025-01-10"])
        self.assertEqual(len(meta["strategies"]), 5)
        r = client.post("/api/backtest", json={"entry": "2025-01-06T09:00", "expiry": "2025-01-10",
                                               "strategy": "long_call", "sizing_mode": "contracts",
                                               "sizing_value": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["summary"]["exit_reason"], "expiry settlement")
        bad = client.post("/api/backtest", json={"entry": "2025-01-06T09:30", "expiry": "2025-01-10"})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
