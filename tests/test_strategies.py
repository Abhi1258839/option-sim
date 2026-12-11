import unittest
from datetime import date, datetime

from optsim.data import CALL, PUT, Dataset, OptionQuote
from optsim.portfolio import OrderError
from optsim.server import create_app
from optsim.simulation import Simulation
from optsim.strategies import STRATEGIES, list_strategies, payoff_at_expiry, resolve

ATM = 100.0
EXP = date(2025, 1, 10)
FAR = date(2025, 1, 17)


def c(s, k):
    return max(s - k, 0.0)


def p(s, k):
    return max(k - s, 0.0)


# Expected value per share at expiry, with ATM = 100 and a $5 strike step.
EXPECTED = {
    "long_call": lambda s: c(s, 100),
    "long_put": lambda s: p(s, 100),
    "short_put": lambda s: -p(s, 100),
    "short_call": lambda s: -c(s, 100),
    "protective_put": lambda s: s + p(s, 90),
    "collar": lambda s: s + p(s, 90) - c(s, 110),
    "bull_call_spread": lambda s: c(s, 100) - c(s, 110),
    "bear_put_spread": lambda s: p(s, 100) - p(s, 90),
    "bull_put_credit_spread": lambda s: -p(s, 100) + p(s, 90),
    "bear_call_credit_spread": lambda s: -c(s, 100) + c(s, 110),
    "long_straddle": lambda s: c(s, 100) + p(s, 100),
    "short_straddle": lambda s: -(c(s, 100) + p(s, 100)),
    "long_strangle": lambda s: c(s, 105) + p(s, 95),
    "short_strangle": lambda s: -(c(s, 105) + p(s, 95)),
    "long_butterfly": lambda s: c(s, 95) - 2 * c(s, 100) + c(s, 105),
    "short_butterfly": lambda s: -(c(s, 95) - 2 * c(s, 100) + c(s, 105)),
    "iron_butterfly": lambda s: -c(s, 100) - p(s, 100) + c(s, 110) + p(s, 90),
    "iron_condor": lambda s: -p(s, 95) + p(s, 90) - c(s, 105) + c(s, 110),
    "ratio_call_spread": lambda s: c(s, 100) - 2 * c(s, 110),
    "ratio_put_spread": lambda s: p(s, 100) - 2 * p(s, 90),
}
HOLD = {"exit_hours": 0, "hedge": False}  # hold to expiry, as the fixed-expiry tests assume
SPOTS = (80.0, 88.0, 100.0, 103.0, 112.0, 120.0)


class PayoffTests(unittest.TestCase):
    def test_every_strategy_has_an_expected_payoff(self):
        calendar_like = {"calendar_spread", "diagonal_spread"}
        self.assertEqual(set(EXPECTED) | calendar_like, set(STRATEGIES))

    def test_expiry_payoff_matches_hand_formula(self):
        for name, expected in EXPECTED.items():
            legs = resolve(STRATEGIES[name], ATM)
            for s in SPOTS:
                with self.subTest(strategy=name, spot=s):
                    # The payoff is in dollars per contract, so it is 100 times the per-share value.
                    self.assertAlmostEqual(payoff_at_expiry(legs, s), 100 * expected(s), places=6)

    def test_time_spreads_value_the_far_leg_at_its_time_value(self):
        far_value = lambda kind, strike: 3.0  # noqa: E731
        cases = {
            "calendar_spread": lambda s: 3.0 - c(s, 100),
            "diagonal_spread": lambda s: 3.0 - c(s, 105),
        }
        for name, expected in cases.items():
            legs = resolve(STRATEGIES[name], ATM)
            for s in SPOTS:
                with self.subTest(strategy=name, spot=s):
                    self.assertAlmostEqual(payoff_at_expiry(legs, s, far_value),
                                           100 * expected(s), places=6)

    def test_iron_condor_worked_example(self):
        # Spot 80 at expiry: short 95 put loses 15, long 90 put gains 10, so -5 a share.
        legs = resolve(STRATEGIES["iron_condor"], ATM)
        self.assertAlmostEqual(payoff_at_expiry(legs, 80.0), -500.0)

    def test_catalogue_lists_every_strategy_with_legs(self):
        catalogue = list_strategies()
        self.assertEqual({s["name"] for s in catalogue}, set(STRATEGIES))
        self.assertTrue(all(s["legs"] for s in catalogue))


def chain(ts, spot, exp, put_px=30.0, strikes=range(80, 121, 5)):
    """Puts at a flat price and calls by parity, so the underlying estimate equals spot."""
    out = []
    for k in strikes:
        k = float(k)
        out.append(OptionQuote(ts, "TEST", exp, k, PUT, put_px, None, None, "test", True))
        out.append(OptionQuote(ts, "TEST", exp, k, CALL, put_px + spot - k, None, None, "test", True))
    return out


def dataset():
    path = [
        (datetime(2025, 1, 6, 9, 0), 100.0),
        (datetime(2025, 1, 6, 10, 0), 100.0),
        (datetime(2025, 1, 10, 9, 0), 104.0),
        (datetime(2025, 1, 10, 16, 0), 108.0),
        (datetime(2025, 1, 11, 9, 0), 110.0),
    ]
    quotes = []
    for ts, spot in path:
        quotes += chain(ts, spot, EXP)
        quotes += chain(ts, spot, FAR)
    return Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0)


class StrategyEngineTests(unittest.TestCase):
    def test_iron_condor_runs_to_expiry_with_exact_net(self):
        sim = Simulation(dataset(), starting_cash=100_000, commission=0.65)
        batch = sim.open_strategy("iron_condor", contracts=1, run=True, rules=HOLD)
        self.assertEqual(len(batch["legs"]), 4)
        self.assertTrue(batch["closed"])
        # Credit at 0: +30 -30 +25 -20 = +5 a share. Expiry at 108: short 105 call is -3.
        # Gross is 500 - 300 = 200. Four legs at 0.65 each is 2.60 of commissions.
        row = batch["result"]
        self.assertAlmostEqual(row["trading_gains"], 200.0, places=2)
        self.assertAlmostEqual(row["commissions"], 2.60, places=2)
        self.assertAlmostEqual(row["net"], 197.40, places=2)
        self.assertEqual(sim.portfolio.positions, {})
        self.assertEqual(sum(r["net"] for r in sim.strategy_report()), sim.status()["net_pnl"])

    def test_calendar_settles_near_leg_then_closes_far_leg_at_data_end(self):
        sim = Simulation(dataset(), starting_cash=100_000, commission=0)
        batch = sim.open_strategy("calendar_spread", contracts=1, run=True, rules=HOLD)
        # Near 100 call sold at 30 and far 100 call bought at 30 cancel at entry.
        # At near expiry (spot 108) the short call is -8, so -800.
        # The far call has no listed expiry in the data, so it closes at the last price
        # (110) for +10 a share, or +1000.
        self.assertAlmostEqual(batch["result"]["net"], 200.0, places=2)
        kinds = {e["type"] for e in sim.events}
        self.assertIn("settled", kinds)
        self.assertIn("settled_at_end", kinds)

    def test_two_batches_on_the_same_contract_keep_separate_numbers(self):
        sim = Simulation(dataset(), starting_cash=100_000, commission=0)
        sim.place_order(EXP, 100.0, "CALL", "BUY", 1, strategy="A")
        sim.place_order(EXP, 100.0, "CALL", "SELL", 1, strategy="B")
        sim.step(3)  # past expiry: both settle at 108
        rows = {r["strategy"]: r["net"] for r in sim.strategy_report()}
        # A bought the 100 call at 30 (-3000) and it settles at 8 (+800): net -2200.
        # B sold the same call at 30 (+3000) and it settles at 8 (-800): net +2200.
        self.assertAlmostEqual(rows["A"], -2200.0, places=2)
        self.assertAlmostEqual(rows["B"], 2200.0, places=2)

    def test_uncovered_short_call_needs_margin(self):
        poor = Simulation(dataset(), starting_cash=5_000, commission=0)
        with self.assertRaises(OrderError):
            poor.open_strategy("short_call", 1)
        rich = Simulation(dataset(), starting_cash=100_000, commission=0)
        rich.open_strategy("short_call", 1)
        self.assertEqual(len(rich.portfolio.positions), 1)

    def test_failed_batch_leaves_no_partial_legs(self):
        # Three short straddles at spot 100 need 30,000 of margin. The premium brings
        # the account to 23,000, so the whole batch is refused and no leg may remain.
        sim = Simulation(dataset(), starting_cash=5_000, commission=0)
        with self.assertRaises(OrderError):
            sim.open_strategy("short_straddle", 3)
        self.assertEqual(sim.books, {})
        self.assertEqual(sim.fills, [])
        self.assertEqual(sim.batches, {})

    def test_entry_time_moves_clock_and_opens_there(self):
        # Opening at 09:00 on Jan 10 with spot 104: ATM is 105 (nearest listed strike).
        # Puts at 30 and calls at 130 - K. Short 100 put +30, long 95 put -30,
        # short 110 call +24, long 115 call -19: +5 a share. Expiry at 108 leaves
        # every leg out of the money, so the gross is +500 and the net 497.40.
        sim = Simulation(dataset(), starting_cash=100_000, commission=0.65)
        batch = sim.open_strategy("iron_condor", 1, run=True, at="2025-01-10T09:00", rules=HOLD)
        self.assertEqual(batch["opened"], "2025-01-10T09:00")
        self.assertEqual(batch["atm"], 105.0)
        self.assertAlmostEqual(batch["result"]["trading_gains"], 500.0, places=2)
        self.assertAlmostEqual(batch["result"]["net"], 497.40, places=2)

    def test_entry_time_must_be_forward_and_in_the_data(self):
        sim = Simulation(dataset(), starting_cash=100_000, commission=0)
        sim.step(2)  # clock at Jan 6 10:00
        with self.assertRaises(OrderError):
            sim.open_strategy("long_call", 1, at="2025-01-06T09:00")
        with self.assertRaises(OrderError):
            sim.open_strategy("long_call", 1, at="2025-01-06T12:30")
        with self.assertRaises(OrderError):
            sim.open_strategy("long_call", 1, at="not a time")
        self.assertEqual(sim.index, 2)  # a rejected open leaves the clock where it was
        self.assertEqual(sim.books, {})

    def test_unknown_strategy_rejected(self):
        sim = Simulation(dataset(), starting_cash=100_000, commission=0)
        with self.assertRaises(OrderError):
            sim.open_strategy("moon_shot", 1)


class StrategyServerTests(unittest.TestCase):
    def test_list_and_run_over_http(self):
        from fastapi.testclient import TestClient
        client = TestClient(create_app(lambda: Simulation(dataset(), 100_000, 0.65)))
        names = [s["name"] for s in client.get("/api/strategies").json()["strategies"]]
        self.assertIn("iron_condor", names)
        r = client.post("/api/strategy", json={"name": "iron_condor", "contracts": 2, "run": True, "rules": {"exit_hours": 0, "hedge": False}})
        self.assertEqual(r.status_code, 200)
        batch = r.json()["batch"]
        self.assertTrue(batch["closed"])
        self.assertAlmostEqual(batch["result"]["net"], 2 * 197.40, places=2)
        bad = client.post("/api/strategy", json={"name": "nope"})
        self.assertEqual(bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
