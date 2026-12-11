import unittest
from datetime import date, datetime

from optsim.data import CALL, PUT, Dataset, OptionQuote
from optsim.simulation import Simulation

EXP = date(2025, 1, 10)


def chain(ts, spot, put_px, strikes=range(80, 121, 5)):
    """Puts at put_px and calls by parity, so the underlying estimate equals spot."""
    out = []
    for k in strikes:
        k = float(k)
        out.append(OptionQuote(ts, "TEST", EXP, k, PUT, put_px, None, None, "test", True))
        out.append(OptionQuote(ts, "TEST", EXP, k, CALL, put_px + spot - k, None, None, "test", True))
    return out


def path(points):
    """points: (timestamp, spot, put price). Returns a dataset with one chain per point."""
    quotes = []
    for ts, spot, put_px in points:
        quotes += chain(ts, spot, put_px)
    return Dataset("test", True, quotes, rate=0.0, dividend_yield=0.0)


T0 = datetime(2025, 1, 6, 9, 0)
T1 = datetime(2025, 1, 6, 10, 0)
T2 = datetime(2025, 1, 6, 11, 0)


class ManagementTests(unittest.TestCase):
    def open_short_put(self, ds, rules=None):
        sim = Simulation(ds, starting_cash=100_000, commission=0)
        batch = sim.open_strategy("short_put", 1, rules=rules)
        return sim, batch["batch"]

    def test_stop_loss_closes_when_loss_reaches_stop(self):
        # Short put collects 3,000 at 30. Stop is -100% of that premium, so -3,000.
        # At 50 the P&L is -2,000 (hold). At 62 it is -3,200 (stop).
        ds = path([(T0, 100, 30), (T1, 100, 50), (T2, 100, 62)])
        sim, tag = self.open_short_put(ds)
        sim.step(1)
        self.assertFalse(sim.batches[tag]["closed"])
        sim.step(1)
        self.assertTrue(sim.batches[tag]["closed"])
        self.assertEqual(sim.books[tag].positions, {})
        last = sim.decisions[-1]
        self.assertEqual(last["action"], "close")
        self.assertIn("stop", last["reason"])

    def test_take_profit_closes_when_target_reached(self):
        # Target is 50% of the 3,000 credit, so 1,500. At put 10 the P&L is +2,000.
        ds = path([(T0, 100, 30), (T1, 100, 10)])
        sim, tag = self.open_short_put(ds)
        sim.step(1)
        self.assertTrue(sim.batches[tag]["closed"])
        self.assertIn("target", sim.decisions[-1]["reason"])

    def test_time_exit_closes_inside_the_window(self):
        # Jan 10 09:00 is 7 hours before the 16:00 expiry, inside the 24-hour window.
        ds = path([(T0, 100, 30), (datetime(2025, 1, 10, 9, 0), 100, 30),
                   (datetime(2025, 1, 10, 16, 0), 100, 30)])
        sim, tag = self.open_short_put(ds)
        sim.step(1)
        self.assertTrue(sim.batches[tag]["closed"])
        self.assertIn("exit window", sim.decisions[-1]["reason"])

    def test_breach_cuts_a_short_put_below_its_strike(self):
        # Spot 93 is more than the 5-dollar buffer below the 100 put.
        ds = path([(T0, 100, 30), (T1, 93, 30)])
        sim, tag = self.open_short_put(ds, rules={"hedge": False})
        sim.step(1)
        self.assertTrue(sim.batches[tag]["closed"])
        self.assertIn("cut", sim.decisions[-1]["reason"])

    def test_hedge_buys_a_put_once_when_price_drops_below_the_strike(self):
        # Spot 97 is below the 100 short put but inside the buffer, so buy a 90 put.
        ds = path([(T0, 100, 30), (T1, 97, 30), (T2, 96, 30)])
        sim, tag = self.open_short_put(ds)
        sim.step(1)
        strikes = sorted((k[1], p.qty) for k, p in sim.books[tag].positions.items())
        self.assertEqual(strikes, [(90.0, 1), (100.0, -1)])
        self.assertTrue(sim.batches[tag]["hedged"])
        sim.step(1)  # a second drop must not buy another hedge
        self.assertEqual(sum(1 for d in sim.decisions if d["action"] == "hedge"), 1)

    def test_hedge_can_be_turned_off(self):
        ds = path([(T0, 100, 30), (T1, 97, 30)])
        sim, tag = self.open_short_put(ds, rules={"hedge": False})
        sim.step(1)
        self.assertEqual(len(sim.books[tag].positions), 1)
        self.assertFalse(any(d["action"] == "hedge" for d in sim.decisions))

    def test_auto_rules_depend_on_credit_or_debit(self):
        sim = Simulation(path([(T0, 100, 30)]), starting_cash=100_000, commission=0)
        credit = sim.open_strategy("short_put", 1)
        debit = sim.open_strategy("long_put", 1)
        self.assertEqual((credit["rules"]["take_profit"], credit["rules"]["stop_loss"]), (0.5, 1.0))
        self.assertEqual((debit["rules"]["take_profit"], debit["rules"]["stop_loss"]), (1.0, 0.5))

    def test_live_state_shows_levels_and_hours(self):
        ds = path([(T0, 100, 30), (T1, 100, 30)])
        sim, tag = self.open_short_put(ds)
        row = [r for r in sim.status()["live"] if r["batch"] == tag][0]
        self.assertEqual(row["stop_at"], -3000.0)
        self.assertEqual(row["target_at"], 1500.0)
        self.assertGreater(row["hours_to_expiry"], 24)

    def test_manual_order_is_not_managed(self):
        ds = path([(T0, 100, 30), (T1, 40, 30)])
        sim = Simulation(ds, starting_cash=100_000, commission=0)
        sim.place_order(EXP, 100.0, "PUT", "SELL", 1, strategy="manual")
        sim.step(1)  # a 60 point drop would breach a managed batch, but not a manual one
        self.assertEqual(len(sim.books["manual"].positions), 1)
        self.assertEqual(sim.decisions, [])


if __name__ == "__main__":
    unittest.main()
