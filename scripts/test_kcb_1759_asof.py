"""Regression checks for the timing and cash accounting of the KCB replay."""

from collections import Counter
import unittest

import pandas as pd

from backtest_kcb_1759_asof import LEGS, OPENING_ARGS, Signal, blocked, pick_order, replay_position
from backtest_v10_opening_range_b import find_opening_breakout
from build_generated_cyb_option_daily import bs_price
from kcb_asof_market import MINUTE, Contract, minute_rows, select_candidates


DATE = pd.Timestamp("2024-07-01")
SIGNAL = DATE + pd.Timedelta(hours=9, minutes=45)
TAPE_PRICES = dict(open=0.04, high=0.041, low=0.039, close=0.04, volume=200)
DAILY = pd.Series(dict(daily_ref_date="2024-06-28", daily_ref_ma20=1.01, daily_ref_volume_ratio20=1.0))


def tape(start, end, **overrides):
    index = pd.date_range(start, end, freq="min", name="datetime")
    return pd.DataFrame({**TAPE_PRICES, **overrides}, index=index)


class ReplayTests(unittest.TestCase):
    def test_minute_labels_have_the_same_completed_interval(self):
        start_label = tape(SIGNAL - MINUTE, SIGNAL - MINUTE).reset_index()
        end_label = start_label.assign(datetime=SIGNAL)
        pd.testing.assert_frame_equal(
            minute_rows(start_label, end_labelled=False), minute_rows(end_label, end_labelled=True))

    def test_opening_confirmation_requires_the_third_minute_to_finish(self):
        starts = [f"09:{minute:02d}" for minute in [30, 31, 32, 33, 34, 39, 40, 42, 43]]
        index = pd.DatetimeIndex([pd.Timestamp(f"2024-07-01 {clock}") for clock in starts], name="datetime")
        bars = tape(index[0], index[-1]).loc[index].reset_index()
        bars["trade_date"] = "2024-07-01"
        bars["time"] = starts
        bars.loc[5:, ["open", "high", "low", "close", "volume"]] = [0.060, 0.061, 0.059, 0.060, 500]
        self.assertIsNone(find_opening_breakout(bars.iloc[:-1], "call", OPENING_ARGS, completed_minutes=True))
        signal = find_opening_breakout(bars, "call", OPENING_ARGS, completed_minutes=True)
        self.assertEqual(signal["entry_time"], pd.Timestamp("2024-07-01 09:44"))

    def test_put_selection_is_invariant_to_future_bars_and_listings(self):
        expiry = DATE + pd.Timedelta(days=28)
        contract = Contract("10000000", expiry, 1.0, "put", 10000, "Put")
        days = (expiry + pd.Timedelta(hours=15) - SIGNAL) / pd.Timedelta(days=1)
        price = bs_price(1.0, contract.strike, 0.02, 0.40, days, contract.direction)
        visible = tape(SIGNAL - 15 * MINUTE, SIGNAL - MINUTE, close=price, high=price + 0.001)
        later = tape(SIGNAL, SIGNAL + 5 * MINUTE, close=0.20, volume=40000)
        later_codes = {str(code): Contract(str(code), expiry, 0.99, "put", 10000, "Future")
                       for code in range(10000001, 10000004)}
        contracts = {contract.code: contract, **later_codes}
        original = select_candidates({contract.code: visible}, contracts, SIGNAL, "put", LEGS[2],
                                     1.0, 0.99, Counter())
        mutated = select_candidates({contract.code: pd.concat([visible, later]), **dict.fromkeys(later_codes, later)},
                                    contracts, SIGNAL, "put", LEGS[2], 1.0, 0.99, Counter())
        self.assertEqual(len(original), 1)
        self.assertAlmostEqual(original[0]["implied_volatility"], 0.40)
        self.assertEqual(original, mutated)

    def test_order_ranking_never_retries_after_missing_later_fill(self):
        signal = Signal(SIGNAL, LEGS[2], "put", 1.0, {})
        candidate = dict(option_code="10000000", multiplier=10000, signal_option_price=0.04, volume15=2000)
        lower = dict(candidate, option_code="10000001")
        order, _ = pick_order(signal, [candidate, lower], DAILY, 100000)
        self.assertIs(order[0], candidate)
        result, reason = replay_position(signal, order, tape(SIGNAL + 2 * MINUTE, SIGNAL + 5 * MINUTE),
                                         pd.DataFrame(), DAILY, 100000)
        self.assertIsNone(result)
        self.assertEqual(reason, "missing_entry_print")

    def test_soft_stop_waits_until_the_next_open(self):
        signal = Signal(SIGNAL, LEGS[2], "put", 1.0, {})
        candidate = dict(option_code="10000000", multiplier=10000, signal_option_price=0.04, volume15=2000)
        prices = tape(SIGNAL - 5 * MINUTE, SIGNAL + 4 * MINUTE)
        prices.loc[SIGNAL + MINUTE, ["low", "close"]] = [0.031, 0.032]
        prices.loc[SIGNAL + 2 * MINUTE, "open"] = 0.033
        result, _ = replay_position(signal, (candidate, 0.20, "normal", 10), prices,
                                    pd.DataFrame(index=pd.DatetimeIndex([])), DAILY, 100000)
        trade, fills = result
        self.assertEqual(trade["exit_reason"], "soft_stop_next_open")
        self.assertEqual(fills[-1]["at"], SIGNAL + 2 * MINUTE)
        self.assertEqual(fills[-1]["raw_price"], 0.033)

    def test_same_bar_stop_wins_over_tp_and_no_trailing_hindsight(self):
        signal = Signal(SIGNAL, LEGS[1], "call", 1.0, {})
        candidate = dict(option_code="10000000", multiplier=10000, signal_option_price=0.04, volume15=2000)
        day15 = pd.DataFrame(index=pd.DatetimeIndex([]))
        prices = tape(SIGNAL + MINUTE, SIGNAL + 3 * MINUTE)
        prices.loc[SIGNAL + MINUTE, ["high", "low"]] = [0.10, 0.020]
        result, _ = replay_position(signal, (candidate, 0.20, "strong", 12), prices, day15, DAILY, 100000)
        self.assertEqual([row["reason"] for row in result[1]], ["entry", "hard_stop"])
        prices.loc[SIGNAL + MINUTE, "low"] = 0.039
        result, _ = replay_position(signal, (candidate, 0.20, "strong", 12), prices, day15, DAILY, 100000)
        trade, fills = result
        self.assertEqual([row["reason"] for row in fills], ["entry", "tp1", "trailing_stop"])
        self.assertEqual(fills[-1]["at"], SIGNAL + 2 * MINUTE)
        self.assertEqual(fills[-1]["raw_price"], 0.04)
        self.assertAlmostEqual(trade["capital_after"], 100000 + trade["sale_proceeds"] - trade["premium"] - trade["fee"])

    def test_cutoff_fills_at_first_available_open_without_later_tp(self):
        signal = Signal(SIGNAL, LEGS[2], "put", 1.0, {})
        candidate = dict(option_code="10000000", multiplier=10000, signal_option_price=0.04, volume15=2000)
        cutoff = DATE + pd.Timedelta(hours=14, minutes=45)
        prices = pd.concat([tape(SIGNAL + MINUTE, SIGNAL + MINUTE),
                            tape(cutoff, cutoff, volume=0), tape(cutoff + 2 * MINUTE, cutoff + 2 * MINUTE, high=0.20)])
        result, _ = replay_position(signal, (candidate, 0.20, "normal", 12), prices,
                                    pd.DataFrame(index=pd.DatetimeIndex([])), DAILY, 100000)
        self.assertEqual([row["reason"] for row in result[1]], ["entry", "eod_1445"])
        self.assertEqual(result[1][-1]["at"], cutoff + 2 * MINUTE)

    def test_route_is_decided_in_time_order(self):
        put = Signal(SIGNAL, LEGS[2], "put", 1.0, {})
        late = Signal(SIGNAL + pd.Timedelta(hours=4), LEGS[1], "call", 1.0, {})
        self.assertEqual(blocked(put, None, 0, None, None, 0.02), "")
        previous = dict(exit_time=SIGNAL + 10 * MINUTE, strategy_leg=LEGS[2], direction="put")
        self.assertEqual(blocked(late, previous, 0, None, None, 0.02), "another_path_already_traded")
        self.assertEqual(blocked(put, None, 0, SIGNAL + MINUTE, None, 0.02), "order_in_flight")

    def test_opening_add_uses_a_separate_price_and_number_of_contracts(self):
        signal = Signal(SIGNAL - 4 * MINUTE, LEGS[0], "call", 1.0, {"opening_high": 0.95})
        candidate = dict(option_code="10000000", multiplier=10000, signal_option_price=0.04, volume15=2000)
        cutoff = DATE + pd.Timedelta(hours=14, minutes=55)
        prices = pd.concat([tape(signal.at - MINUTE, SIGNAL + MINUTE), tape(cutoff, cutoff)])
        prices.loc[SIGNAL + MINUTE, ["open", "high"]] = [0.041, 0.042]
        day15 = pd.DataFrame({"close": [1.0], "ema5": [0.97]}, index=[SIGNAL])
        result, _ = replay_position(signal, (candidate, 0.50, "normal", 80), prices, day15, DAILY, 100000)
        trade, fills = result
        self.assertEqual([row["reason"] for row in fills], ["entry", "opening_add", "eod_1455"])
        self.assertEqual(fills[1]["at"], SIGNAL + MINUTE)
        self.assertLess(fills[1]["qty"], fills[0]["qty"])
        self.assertEqual(fills[-1]["qty"], sum(row["qty"] for row in fills[:2]))
        self.assertAlmostEqual(trade["premium"], sum(row["qty"] * row["price"] * 10000 for row in fills[:2]))
        self.assertEqual(trade["fee"], fills[-1]["qty"] * 4)


if __name__ == "__main__":
    unittest.main()
