"""Single-signal, offline KCB execution. All option timestamps are minute starts."""

from __future__ import annotations

import math
from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import pandas as pd

from backtest_kcb_1759_asof import FEE, LEGS, SLIPPAGE, replay_position, sizing
from kcb_asof_market import MINUTE, in_session, select_candidates


TICK = Decimal("0.0001")


def _price(raw, side, extra_bps):
    base = Decimal(str(round(float(raw), 12)))
    slip = Decimal(str(SLIPPAGE)) + base * Decimal(str(extra_bps)) / 10_000
    if side == "buy":
        return (base + slip).quantize(TICK, rounding=ROUND_CEILING)
    return max(TICK, (base - slip).quantize(TICK, rounding=ROUND_FLOOR))


def _exit_orders(signal, chosen, tape, day15, daily, initial, qty):
    _, strength = sizing(signal, chosen, daily)
    fraction = 0.65 if signal.leg == LEGS[0] else 1.0
    cash = qty * ((initial + SLIPPAGE) * chosen["multiplier"] + FEE) + 1e-6
    order = (chosen, 1.0 / fraction, strength, qty)

    def risk(bars):
        touch_tolerance = 1e-14
        bars = bars.assign(low=bars.low - touch_tolerance, high=bars.high + touch_tolerance)
        result, reason = replay_position(signal, order, bars, day15, daily, cash)
        if result is None:
            raise RuntimeError(f"Unexpected replay rejection: {reason}")
        trade, events = result
        if trade["contracts"] != qty or any(e["side"] != "sell" for e in events[1:]):
            raise AssertionError("Risk replay changed the single entry")
        return trade, events[1:]

    _, exits = risk(tape)
    for event in exits:
        at, raw, reason = event["at"], event["raw_price"], event["reason"]
        if reason in ("tp1", "tp2"):
            at -= MINUTE
            raw = max(raw, float(tape.at[at, "open"]))
        elif reason in ("hard_stop", "trailing_stop"):
            prev = at - MINUTE
            at_open = at in tape.index and tape.at[at, "volume"] > 0 and tape.at[at, "open"] == raw
            if at_open and prev >= signal.at + MINUTE and prev in tape.index and tape.at[prev, "low"] <= raw:
                prior, _ = risk(tape.loc[:prev])
                at_open = prior["open_contracts"] > 0
            if not at_open:
                at = prev
        yield at, raw, event["qty"], reason


def simulate(signal, tapes, contracts, day15, daily, etf_open, budget, extra_bps=0, cap=0):
    """Return (trade or None, fills, reason) for an already qualified Signal."""
    if signal.leg not in LEGS[:2]:
        return None, [], "disabled_leg"
    if not math.isfinite(extra_bps) or extra_bps < 0 or not math.isfinite(cap) or cap < 0 or int(cap) != cap:
        raise ValueError("Expected nonnegative extra_bps and an integer cap >= 0")
    if not math.isfinite(budget) or budget <= 0:
        return None, [], "fill_budget"
    cap = int(cap)
    candidates = select_candidates(tapes, contracts, signal.at, signal.direction, signal.leg,
                                   signal.spot, etf_open, Counter())
    if not candidates:
        return None, [], "no_eligible_contract"
    chosen = candidates[0]
    code, multiplier = chosen["option_code"], chosen["multiplier"]
    cash = Decimal(str(budget))
    fee = Decimal(str(FEE))
    signal_price = _price(chosen["signal_option_price"], "buy", extra_bps)
    planned = int(cash // (signal_price * multiplier + fee))
    if not planned:
        return None, [], "signal_budget"
    if cap:
        planned = min(planned, cap)
    date = signal.at.normalize()
    entry = signal.at + MINUTE
    tape = tapes[code]
    tape = tape.loc[(tape.index.normalize() == date) & in_session(tape.index)]
    if entry not in tape.index or not tape.at[entry, "volume"] > 0:
        return None, [], "missing_entry_print"
    initial = float(tape.at[entry, "open"])
    price = _price(initial, "buy", extra_bps)
    qty = min(planned, int(cash // (price * multiplier + fee)))
    volume = float(tape.at[entry, "volume"])
    if not qty:
        return None, [], "fill_budget"

    fills = [dict(time=entry, side="buy", qty=qty, price=float(price), volume=volume, reason="entry")]
    premium = price * multiplier * qty
    proceeds = Decimal(0)
    remaining = qty
    prints = tape.loc[entry:]
    prints = prints.loc[prints.volume > 0]
    cursor = 0
    sold_by_minute = Counter()
    for at, raw, size, reason in _exit_orders(signal, chosen, tape, day15, daily, initial, qty):
        cursor = max(cursor, prints.index.searchsorted(at))
        while size and cursor < len(prints):
            stamp = prints.index[cursor]
            volume = float(prints.at[stamp, "volume"])
            available = cap - sold_by_minute[stamp] if cap else size
            if available <= 0:
                cursor += 1
                continue
            sold = min(size, available)
            execution = raw if stamp == at else float(prints.at[stamp, "open"])
            price = _price(execution, "sell", extra_bps)
            fills.append(dict(time=stamp, side="sell", qty=sold, price=float(price), volume=volume, reason=reason))
            proceeds += sold * multiplier * price
            remaining -= sold
            sold_by_minute[stamp] += sold
            size -= sold
            if size:
                cursor += 1

    unresolved = "unresolved_no_exit_print" if remaining else ""
    trade = dict(
        trade_date=f"{date:%Y-%m-%d}", strategy_leg=signal.leg, direction=signal.direction,
        option_code=code, entry_time=entry, exit_time=pd.NaT if remaining else fills[-1]["time"],
        net_pnl=None if remaining else float(proceeds - premium - 2 * qty * fee),
        contracts=qty, premium=float(premium), exit_reason=unresolved or fills[-1]["reason"],
        dte=chosen["dte"], strike=chosen["strike"], expiry=chosen["expiry"], open_contracts=remaining,
    )
    return trade, fills, unresolved
