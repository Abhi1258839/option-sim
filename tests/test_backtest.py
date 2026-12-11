import unittest
from datetime import date, datetime

from optsim.backtest import TradeConfig, formula_price, run_trade
from optsim.data import CALL, PUT, Dataset, OptionQuote
from optsim.portfolio import OrderError

EXP = date(2025, 1, 10)
CLOSE = datetime(2025, 1, 10, 16, 0)
T0 = datetime(2025, 1, 6, 9, 0)
H1 = datetime(2025, 1, 6, 10, 0)
H2 = datetime(2025, 1, 6, 11, 0)
SLIP, COMM = 0.05, 0.65


def chain(ts, spot, prices=None, expiry=EXP, iv=None):
    """One hour of the dataset. Puts default to 30 and calls to 30 + spot - strike, so the
    underlying estimate from put-call parity is exactly spot. prices overrides single
    contracts, {(kind, strike): price}; None leaves that contract out of the hour."""
    prices = prices or {}
    out = []
    for k in range(80, 121, 5):
        k = float(k)
        for kind, default in ((PUT, 30.0), (CALL, 30.0 + spot - k)):
            px = prices.get((kind, k), default)
            if px is not None:
                out.append(OptionQuote(ts, "XYZ", expiry, k, kind, px, None, None, "test", True, iv))
    return out


def dataset(hours):
    quotes = []
    for h in hours:
        quotes += chain(*h)
    return Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0)


def cfg(**kw):
    base = dict(entry=T0, expiry=EXP, strategy="long_call", offset_pct=0.0, capital=100_000,
                sizing_mode="contracts", sizing_value=1, stop_loss_pct=50, take_profit_pct=100,
                trailing_stop_pct=None, time_exit_hours=None, subtrades=True,
                commission=COMM, slippage=SLIP, width_pct=5.0)
    base.update(kw)
    return TradeConfig(**base)


ENTRY = (T0, 100, {(CALL, 100.0): 2.00})  # long 100 call bought at 2.00 + 0.05 = 2.05


class SingleTradeTests(unittest.TestCase):
    """Every expected number below is worked out by hand from the prices in the fixture.
    Opening the 100 call costs 2.05 x 100 + 0.65 = 205.65. Capital at risk is 205."""

    def check(self, res, net, reason):
        s = res["summary"]
        self.assertEqual(s["exit_reason"], reason)
        self.assertAlmostEqual(s["net_pnl"], net, places=2)
        # Every dollar of P&L comes from a recorded fill.
        self.assertAlmostEqual(sum(f["cash"] for f in res["fills"]), net, places=2)

    def test_held_to_expiry_settles_at_intrinsic(self):
        # Mid hour at 1.80: net -205.65 + 175 - 0.65 = -31.30, above the -102.50 stop.
        # Expiry at 110: the call settles at 10, so -205.65 + 1000 = 794.35.
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): 1.80}), (CLOSE, 110)]), cfg())
        self.check(res, 794.35, "expiry settlement")
        self.assertEqual(res["ticks"][1]["net"], -31.30)
        self.assertEqual(res["summary"]["exit_time"], "2025-01-10T16:00")

    def test_stop_loss(self):
        # Price 0.90 sells at 0.85: -205.65 + 85 - 0.65 = -121.30, past the -102.50 stop.
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): 0.90}), (CLOSE, 100)]), cfg())
        self.check(res, -121.30, "stop loss")
        self.assertEqual(res["levels"]["stop_at"], -102.50)
        self.assertEqual(res["summary"]["exit_time"], "2025-01-06T10:00")

    def test_take_profit(self):
        # Price 4.20 sells at 4.15: -205.65 + 415 - 0.65 = 208.70, past the 205 target.
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): 4.20}), (CLOSE, 100)]), cfg())
        self.check(res, 208.70, "take profit")

    def test_trailing_stop(self):
        # Peak at 3.00: 88.70. Next hour 2.40: 28.70. Drop of 60 is past the 41 trail (20% of 205).
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): 3.00}),
                                 (H2, 100, {(CALL, 100.0): 2.40}), (CLOSE, 100)]),
                        cfg(take_profit_pct=None, trailing_stop_pct=20))
        self.check(res, 28.70, "trailing stop")

    def test_time_exit(self):
        # 7 hours before expiry with a 24-hour window: sells at 1.95, -205.65 + 195 - 0.65.
        late = datetime(2025, 1, 10, 9, 0)
        res = run_trade(dataset([ENTRY, (late, 100, {(CALL, 100.0): 2.00}), (CLOSE, 100)]),
                        cfg(stop_loss_pct=None, time_exit_hours=24))
        self.check(res, -11.30, "time exit")

    def test_subtrade_opens_below_strike_and_closes_back_above(self):
        # H1: underlying 97 is below the 100 call strike, so Sub 1 buys the 100 put at
        # 2.00 + 0.05 = 2.05.
        # H2: underlying 101 is back above the strike, so Sub 1 sells at 0.50 - 0.05 = 0.45.
        # Sub 1 P&L: -205.65 + 45 - 0.65 = -161.30.
        # Expiry at 110: main call settles at 10, main P&L -205.65 + 1000 = 794.35.
        # Total: 794.35 - 161.30 = 633.05.
        res = run_trade(dataset([ENTRY,
                                 (H1, 97, {(CALL, 100.0): 1.40, (PUT, 100.0): 2.00}),
                                 (H2, 101, {(CALL, 100.0): 2.10, (PUT, 100.0): 0.50}),
                                 (CLOSE, 110)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.check(res, 633.05, "expiry settlement")
        self.assertEqual([(e["trade"], e["action"]) for e in res["log"]],
                         [("Main", "ENTER"), ("Sub 1", "OPEN SUB"), ("Sub 1", "CLOSE SUB"), ("Main", "EXIT")])
        sub = res["subtrades"][0]
        self.assertEqual((sub["leg"], sub["opened"], sub["closed"], sub["pnl"]),
                         ("Long put 100", "2025-01-06T10:00", "2025-01-06T11:00", -161.30))
        self.assertEqual(res["summary"]["main_pnl"], 794.35)
        # Right after opening Sub 1: cash -411.30, call sells at 1.35, put at 1.95, two exits of 0.65.
        self.assertEqual(res["log"][1]["net"], -82.60)

    def test_open_subtrade_closes_with_the_main_trade(self):
        # Sub 1 opens at H1 as above. At expiry (90) the call is worth 0 and the 100 put 10.
        # Main -205.65. Sub -205.65 + 1000 = 794.35. Total 588.70.
        res = run_trade(dataset([ENTRY, (H1, 97, {(CALL, 100.0): 1.40, (PUT, 100.0): 2.00}),
                                 (CLOSE, 90)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.check(res, 588.70, "expiry settlement")
        sub = res["subtrades"][0]
        self.assertEqual(sub["pnl"], 794.35)
        self.assertIn("closed with the main trade", sub["close_reason"])

    def test_subtrade_cost_is_capped_at_main_risk(self):
        # 10 main calls risk 2,050. The 100 put fills at 4.95 + 0.05 = 5.00, so 500 a contract:
        # floor(2,050 / 500) = 4 puts, not 10. Cost 2,000, under the 2,050 cap.
        res = run_trade(dataset([ENTRY, (H1, 97, {(CALL, 100.0): 1.40, (PUT, 100.0): 4.95}),
                                 (CLOSE, 90)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None, sizing_value=10))
        sub = res["subtrades"][0]
        self.assertEqual((sub["qty"], sub["cost"]), (4, 2000.0))
        opened = [f for f in res["fills"] if f["trade"] == "Sub 1"][0]
        self.assertEqual(opened["qty"], 4)
        # Main: 10 x (-205.65) = -2,056.50. Sub: -2,000 - 2.60 + 4 x 1,000 = 1,997.40. Total -59.10.
        self.check(res, -59.10, "expiry settlement")

    def test_no_subtrade_when_one_contract_costs_more_than_the_risk(self):
        # One 100 put at 2.95 + 0.05 = 3.00 costs 300, more than the 205 at risk: no subtrade.
        res = run_trade(dataset([ENTRY, (H1, 97, {(CALL, 100.0): 1.40, (PUT, 100.0): 2.95}),
                                 (CLOSE, 90)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.assertEqual(res["subtrades"], [])
        self.assertEqual([e["action"] for e in res["log"]], ["ENTER", "NO SUB", "EXIT"])
        self.check(res, -205.65, "expiry settlement")

    def test_no_subtrade_while_price_is_not_against_the_trade(self):
        # Loss from time decay alone, underlying unchanged: no protective put is bought.
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): 1.40}), (CLOSE, 100)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.assertEqual(res["subtrades"], [])

    def test_bull_call_spread(self):
        # Long 100 call at 2.05, short 105 call at 0.45. Cash -205.65 + 44.35 = -161.30.
        # At 110 the spread pays 10 - 5 = 5, so +500: net 338.70.
        res = run_trade(dataset([(T0, 100, {(CALL, 100.0): 2.00, (CALL, 105.0): 0.50}), (CLOSE, 110)]),
                        cfg(strategy="bull_call_debit", stop_loss_pct=None, take_profit_pct=None))
        self.check(res, 338.70, "expiry settlement")
        self.assertEqual(res["summary"]["strikes"], [100.0, 105.0])

    def test_iron_condor(self):
        # Sell 105 call and 95 put at 1.00 (fill 0.95), buy 110 call and 90 put at 0.40 (0.45).
        # Cash 2 x (95 - 0.65) - 2 x (45 + 0.65) = 97.40. Expiry at 100 keeps it all.
        # Capital at risk: width 500 - credit 100 = 400.
        res = run_trade(dataset([(T0, 100, {(CALL, 105.0): 1.00, (CALL, 110.0): 0.40,
                                            (PUT, 95.0): 1.00, (PUT, 90.0): 0.40}), (CLOSE, 100)]),
                        cfg(strategy="iron_condor", offset_pct=5, stop_loss_pct=None, take_profit_pct=None))
        self.check(res, 97.40, "expiry settlement")
        self.assertEqual(res["summary"]["strikes"], [105.0, 110.0, 95.0, 90.0])
        self.assertEqual(res["summary"]["capital_at_risk"], 400.0)

    def test_iron_condor_hedges_the_short_strike_it_crosses(self):
        # Same condor. H1: underlying 107 is above the 105 short call, so Sub 1 buys the 105
        # call at 2.00 + 0.05 = 2.05. H2: back to 104, below 105, so it sells at 0.80 - 0.05.
        res = run_trade(dataset([(T0, 100, {(CALL, 105.0): 1.00, (CALL, 110.0): 0.40,
                                            (PUT, 95.0): 1.00, (PUT, 90.0): 0.40}),
                                 (H1, 107, {(CALL, 105.0): 2.00}),
                                 (H2, 104, {(CALL, 105.0): 0.80}), (CLOSE, 100)]),
                        cfg(strategy="iron_condor", offset_pct=5, stop_loss_pct=None, take_profit_pct=None))
        self.assertEqual(res["levels"]["hedge_strikes"],
                         [{"strike": 105.0, "when": "above", "buys": "CALL"},
                          {"strike": 95.0, "when": "below", "buys": "PUT"}])
        sub = res["subtrades"][0]
        # Sub: -205.65 + 75 - 0.65 = -131.30. Condor keeps 97.40. Total -33.90.
        self.assertEqual((sub["leg"], sub["pnl"]), ("Long call 105", -131.30))
        self.check(res, -33.90, "expiry settlement")

    def test_strike_snaps_to_nearest_listed(self):
        # 100 x 1.03 = 103, and the nearest listed strike is 105.
        res = run_trade(dataset([(T0, 100), (CLOSE, 100)]), cfg(offset_pct=3, stop_loss_pct=None))
        self.assertEqual(res["summary"]["target_strike"], 103.0)
        self.assertEqual(res["summary"]["strikes"], [105.0])

    def test_percent_sizing(self):
        # 10% of 10,000 is 1,000 at risk, and one contract risks 205: 4 contracts.
        res = run_trade(dataset([ENTRY, (CLOSE, 100)]),
                        cfg(capital=10_000, sizing_mode="percent", sizing_value=10))
        self.assertEqual(res["summary"]["contracts"], 4)

    def test_missing_hour_reuses_last_price(self):
        res = run_trade(dataset([ENTRY, (H1, 100, {(CALL, 100.0): None}), (CLOSE, 100)]),
                        cfg(stop_loss_pct=None))
        self.assertEqual(res["ticks"][1]["note"], "last price reused")
        self.assertEqual(res["ticks"][1]["leg_prices"], [2.0])

    def test_unlisted_hour_is_filled_with_the_datasets_formula(self):
        # At H1 the held 2025-01-10 expiry is not in the data, but 2025-01-17 is, at 20% vol.
        # The 100 call is priced with the dataset's formula (r = q = 0 in this fixture)
        # for the time left to 2025-01-10 16:00, and the hour is marked filled.
        later = date(2025, 1, 17)
        quotes = chain(T0, 100, {(CALL, 100.0): 2.00}) + chain(H1, 100, expiry=later, iv=0.2) \
            + chain(CLOSE, 100)
        res = run_trade(Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        t = (CLOSE - H1).total_seconds() / (365 * 86400)
        p = formula_price(CALL, 100, 100, t, 0, 0, 0.2)
        tick = res["ticks"][1]
        self.assertEqual(tick["note"], "filled")
        self.assertAlmostEqual(tick["leg_prices"][0], round(p, 4), places=4)
        self.assertAlmostEqual(tick["net"], round(-205.65 + (p - 0.05) * 100 - 0.65, 2), places=2)

    def test_formula_matches_textbook(self):
        # S = K = 100, one year, 20% vol, no rates: 7.9656 for both call and put.
        self.assertAlmostEqual(formula_price(CALL, 100, 100, 1, 0, 0, 0.2), 7.9656, places=4)
        self.assertAlmostEqual(formula_price(PUT, 100, 100, 1, 0, 0, 0.2), 7.9656, places=4)

    def test_every_hour_is_a_tick(self):
        hours = [datetime(2025, 1, 6, h, 0) for h in range(9, 17)]
        res = run_trade(dataset([(h, 100, {(CALL, 100.0): 2.00}) for h in hours] + [(CLOSE, 100)]),
                        cfg(stop_loss_pct=None, take_profit_pct=None))
        self.assertEqual([t["timestamp"] for t in res["ticks"]][:8],
                         [h.isoformat(timespec="minutes") for h in hours])

    def test_bad_inputs(self):
        ds = dataset([ENTRY, (CLOSE, 100)])
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(entry=datetime(2025, 1, 6, 9, 30)))
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(expiry=date(2025, 1, 3)))
        with self.assertRaises(OrderError):
            run_trade(ds, cfg(capital=10, sizing_mode="percent", sizing_value=10))


class BacktestServerTests(unittest.TestCase):
    def test_meta_and_run_over_http(self):
        from fastapi.testclient import TestClient
        from optsim.server import create_app
        from optsim.simulation import Simulation
        ds = dataset([ENTRY, (CLOSE, 110)])
        client = TestClient(create_app(lambda: Simulation(ds, 100_000, 0.65)))
        meta = client.get("/api/backtest/meta", params={"entry": "2025-01-06T09:00"}).json()
        self.assertEqual(meta["expiries"], ["2025-01-10"])
        r = client.post("/api/backtest", json={"entry": "2025-01-06T09:00", "expiry": "2025-01-10",
                                               "strategy": "long_call", "sizing_mode": "contracts",
                                               "sizing_value": 1})
        self.assertEqual(r.status_code, 200)
        self.assertAlmostEqual(r.json()["summary"]["net_pnl"], 794.35, places=2)
        bad = client.post("/api/backtest", json={"entry": "2025-01-06T09:30", "expiry": "2025-01-10"})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
