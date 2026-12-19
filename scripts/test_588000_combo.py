"""Independent checks for the archived shared-account simulation."""

from collections import Counter
import json
import unittest

from backtest_588000_combo import CAPITAL, DEST, OPEN, FAST, SWING
from replay_588000_drawdown import INDEX


class AccountAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (DEST / "replay.json").is_file():
            raise unittest.SkipTest("Run backtest_588000_combo.py first")
        data = json.loads((DEST / "replay.json").read_text(encoding="utf-8"))
        cls.results = data["results"]
        cls.coverage = data["coverage"]

    def test_dates_and_signals(self):
        coverage = self.coverage
        dates = [row["day"] for row in coverage]
        self.assertEqual((dates[0], dates[-1], len(set(dates))), ("2023-06-05", "2026-06-30", 743))
        self.assertTrue(all(row["etf_minutes"] == 240 and row["contracts"] > 0 for row in coverage))
        self.assertFalse(any(row["fallback"] and not row["iv_ready"] for row in coverage))
        decisions = self.results[0]["decisions"]
        self.assertEqual(Counter(row["leg"] for row in decisions), {
            OPEN: sum(row["opening"] for row in coverage), FAST: sum(row["fallback"] for row in coverage),
            SWING: sum(row["swing"] for row in coverage)})
        self.assertEqual([row["day"] for row in self.results[0]["curve"]], dates)

    def test_all_cash_flows(self):
        for result in self.results:
            cash = Counter(main=50000, add=25000)
            fees, total = 0, 0
            for trade in result["trades"]:
                orders = trade["fills"]
                self.assertEqual(sum(row["qty"] for row in orders[1:]), orders[0]["qty"])
                self.assertLessEqual(trade["cost"], 25000 if trade["fund"] == "add" else 50000)
                for order in orders:
                    ticks = round(order["price"] * 10000)
                    self.assertAlmostEqual(ticks, order["price"] * 10000)
                    flow = ticks * order["qty"] * (-1 if order["side"] == "buy" else 1)
                    cash[trade["fund"]] += flow - 2 * order["qty"]
                    total += flow
                    fees += order["qty"] * 2
                self.assertEqual(sum(row["change"] for row in orders), trade["pnl"])
            self.assertEqual(dict(cash), result["summary"]["balances"])
            self.assertEqual(total - fees, result["summary"]["pnl"])
            self.assertEqual(sum(cash.values()), result["curve"][-1]["equity"])
            self.assertAlmostEqual((total - fees) / CAPITAL * 100, result["summary"]["ret"])

    def test_exposure_and_calendar(self):
        holidays = {row["day"] for row in self.coverage if row["holiday"]}
        base = self.results[0]
        for index, trade in enumerate(base["trades"]):
            prior = base["trades"][:index]
            held = [item for item in prior if item["exit"] > trade["entry"]]
            self.assertNotIn(trade["day"], holidays)
            if trade["fund"] == "main":
                self.assertFalse(held)
                self.assertNotIn(trade["day"], {item["day"] for item in prior})
            else:
                self.assertEqual([item["day"] for item in held], [trade["parent"]])
                self.assertEqual(held[0]["leg"], SWING)
                self.assertGreaterEqual(trade["old_pct"], 20)
            if trade["leg"] == SWING:
                self.assertGreaterEqual(INDEX[trade["expiry"]] - INDEX[trade["exit"][:10]], 3)
            else:
                self.assertEqual(trade["day"], trade["exit"][:10])
                self.assertTrue(10 <= trade["dte"] <= 35)
        self.assertEqual(self.results[1]["summary"]["end"], 330188)

    def test_daily_risk(self):
        for result in self.results:
            peak, worst = CAPITAL, 0
            for row in result["curve"]:
                if not row["held"]:
                    self.assertEqual(row["equity"], row["main"] + row["reserve"])
                peak = max(peak, row["equity"])
                decline = 100 * (peak - row["equity"]) / peak
                self.assertAlmostEqual(decline, row["drawdown"])
                worst = max(worst, decline)
            self.assertAlmostEqual(worst, result["summary"]["daily"]["pct"])


if __name__ == "__main__":
    unittest.main()
