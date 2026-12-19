#!/usr/bin/env python3
"""Replay all three KCB option paths offline with point-in-time inputs."""

from __future__ import annotations

import argparse
import math
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import backtest_v02_recent_intraday as legacy
import backtest_v10_opening_range_b as opening
from kcb_asof_market import MINUTE, OptionArchive, load_contracts, load_daily_inputs, load_etf, select_candidates


ROOT = Path(__file__).resolve().parents[1]
START = "2023-08-30"
END = "2026-07-23"
BASE_START = "2024-06-30"
LEGS = ("opening_primary", "strong_15m_fallback", "put_reversal_0945")
INITIAL = 100_000.0
SLIPPAGE = 0.0003
FEE = 2.0
OPENING_ARGS = SimpleNamespace(
    range_threshold=0.003, put_range_threshold=0.006, breakout_vol_mult=1.30,
    breakout_volmax_mult=0.80, long_exhaustion_price_threshold=0.05, daily_volume_tiered=True,
    strong_position_pct=0.70, normal_position_pct=0.50,
)


@dataclass(frozen=True)
class Signal:
    at: pd.Timestamp
    leg: str
    direction: str
    spot: float
    detail: dict


def opening_signal(date, etf, daily, history):
    direction = daily["daily_direction"]
    if direction not in ("call", "put") or not daily["daily_ref_volume_ratio20"] >= 0.65:
        return None
    if direction == "call" and opening.long_exhaustion_score(history, date, OPENING_ARGS)["long_exhaustion_price"]:
        return None
    frame = etf.loc[:pd.Timestamp(f"{date} 09:43")].reset_index()
    frame["trade_date"] = date
    frame["time"] = frame["datetime"].dt.strftime("%H:%M")
    found = opening.find_opening_breakout(frame, direction, OPENING_ARGS, completed_minutes=True)
    if found is None:
        return None
    at = found["entry_time"]
    if at - MINUTE in etf.index:
        return Signal(at, LEGS[0], direction, float(etf.at[at - MINUTE, "close"]), found)
    return None


def fallback_signals(day15, daily, iv):
    cluster = daily["daily_ref_ma_cluster"]
    prior_volume = daily["daily_ref_volume_ratio20"]
    if (iv is None or not iv["market_iv"] >= 0.20 or not 0 <= iv["iv_rank_252"] < 0.50
            or pd.isna(cluster) or not prior_volume >= 0.65):
        return
    for bar in day15.itertuples():
        at = bar.Index
        clock = at.strftime("%H:%M")
        if not ("09:45" <= clock <= "11:00" or "13:15" <= clock <= "14:15"):
            continue
        if not (bar.progress >= 1.15 and bar.volume_ratio >= 1.80) or bar.high <= bar.low:
            continue
        close_pos = (bar.close - bar.low) / (bar.high - bar.low)
        direction = None
        if (bar.close > bar.prev3_high and bar.ema5 > bar.ema20 and bar.ema20_slope > 0
                and close_pos >= (0.75 if clock == "09:45" else 0.65)):
            direction = "call"
        elif (bar.close < bar.prev3_low and bar.ema5 < bar.ema20 and bar.ema20_slope < 0
              and close_pos <= (0.25 if clock == "09:45" else 0.35)):
            direction = "put"
        if direction is None:
            continue
        breakout = legacy.daily_breakout_direction(daily, bar.close)
        if cluster < 0.015 and (direction != "put" or bar.volume_ratio < 3.0 or breakout != direction):
            continue
        allowed = daily["daily_direction"]
        if direction != (allowed if allowed in ("put", "call") else breakout):
            continue
        yield Signal(at, LEGS[1], direction, float(bar.close), dict(
            volume_ratio=bar.volume_ratio, progress=bar.progress, ma_cluster=cluster,
            market_iv=float(iv["market_iv"]), iv_rank_252=float(iv["iv_rank_252"]), market_iv_date=iv.name,
        ))


def sizing(signal, chosen, daily):
    if signal.leg == LEGS[0]:
        return opening.early_position_pct(signal.detail, chosen, daily, OPENING_ARGS)
    if signal.leg == LEGS[2]:
        return 0.20, "normal_put_reversal"
    detail = signal.detail
    pct, strength = legacy.position_pct_for_signal(detail["iv_rank_252"], detail["volume_ratio"], 1.80)
    if detail["ma_cluster"] < 0.022:
        pct, strength = legacy.reduce_position(pct, strength, "cluster")
    if daily["daily_ref_volume_ratio20"] < 0.80:
        pct *= 0.70
        strength += "_daily_volume_reduced"
    shadow = "upper" if signal.direction == "call" else "lower"
    if daily[f"daily_ref_{shadow}_shadow_ratio"] > 0.45:
        pct, strength = legacy.reduce_position(pct, strength, f"{shadow}_shadow")
    pct = min(pct * 2.5, 0.50)
    if detail["ma_cluster"] < 0.015 or (signal.direction == "put" and chosen["implied_volatility"] >= 0.70):
        pct = min(pct, 0.25)
    return pct, strength


@dataclass
class Position:
    capital: float
    multiplier: int
    fills: list[dict] = field(default_factory=list)
    open_qty: int = 0
    bought: int = 0
    premium: float = 0.0
    proceeds: float = 0.0
    fees: float = 0.0

    def buy(self, at, price, qty, reason):
        if qty <= 0:
            return
        fill = price + SLIPPAGE
        self.open_qty += qty
        self.bought += qty
        self.premium += qty * fill * self.multiplier
        self.fees += qty * FEE
        self.fills.append(dict(at=at, side="buy", qty=qty, raw_price=price, price=fill, reason=reason))
        if self.premium + self.fees > self.capital + 1e-6:
            raise AssertionError("Buy exceeded cash balance")

    def sell(self, at, price, qty, reason):
        if not 0 < qty <= self.open_qty:
            raise AssertionError("Sell exceeded the open position")
        fill = max(price - SLIPPAGE, 0.0001)
        self.open_qty -= qty
        self.proceeds += qty * fill * self.multiplier
        self.fees += qty * FEE
        self.fills.append(dict(at=at, side="sell", qty=qty, raw_price=price, price=fill, reason=reason))

    def lots(self, budget, price):
        return max(0, math.floor(budget / ((price + SLIPPAGE) * self.multiplier + FEE)))

    def raw_basis(self):
        return self.premium / (self.bought * self.multiplier) - SLIPPAGE


def pick_order(signal, candidates, daily, capital):
    for chosen in candidates:
        pct, strength = sizing(signal, chosen, daily)
        pos = Position(capital, chosen["multiplier"])
        first_budget = capital * pct * (0.65 if signal.leg == LEGS[0] else 1.0)
        qty = pos.lots(first_budget, chosen["signal_option_price"])
        if signal.leg == LEGS[2] and qty > math.floor(chosen["volume15"] * 0.05):
            continue
        if qty == 0:
            return None, "signal_budget"
        return (chosen, pct, strength, qty), ""
    return None, "capacity" if candidates else "no_eligible_contract"


def underlying_reversed(etf15, at, direction):
    index = etf15.index.searchsorted(at, side="right") - 1
    if index < 0:
        return False
    row = etf15.iloc[index]
    return (row["close"] < row["ema20"] and row["ema20_slope"] < 0 if direction == "call"
            else row["close"] > row["ema20"] and row["ema20_slope"] > 0)


def replay_position(signal, order, tape, etf15, daily, capital):
    chosen, target, strength, planned = order
    pos = Position(capital, chosen["multiplier"])
    entry = signal.at + MINUTE
    if entry not in tape.index or tape.at[entry, "volume"] <= 0:
        return None, "missing_entry_print"
    initial = float(tape.at[entry, "open"])
    opening_leg = signal.leg == LEGS[0]
    reversal = signal.leg == LEGS[2]
    first_budget = capital * target * (0.65 if opening_leg else 1.0)
    qty = min(planned, pos.lots(first_budget, initial))
    if qty <= 0:
        return None, "fill_budget"
    pos.buy(entry, initial, qty, "entry")
    date = signal.at.normalize()
    confirm_at = date + pd.Timedelta(hours=9, minutes=45)
    add_at = confirm_at + MINUTE
    no_follow_at = date + pd.Timedelta(hours=10, minutes=30)
    cutoff = date + pd.Timedelta(hours=14, minutes=45 if reversal else 55)
    quick = reversal and signal.spot >= daily["daily_ref_ma20"] * 1.03
    strong = strength.startswith("strong")
    soft_pct = 0.75 if opening_leg else 0.82
    soft_at = confirm_at + 5 * MINUTE if opening_leg else entry
    confirmed = None if opening_leg else True
    pending = ""
    add_qty = 0
    tp1_done = False
    peak = initial
    trailing = 0.0
    prices = tape.assign(ema5=tape["close"].ewm(span=5, adjust=False).mean())
    at_cutoff = "eod_1445" if reversal else "eod_1455"

    for bar in prices.loc[entry:].itertuples():
        start = bar.Index
        end = start + MINUTE
        basis = pos.raw_basis()
        if start >= cutoff:
            pending = at_cutoff
        if opening_leg and confirmed is None and start >= confirm_at:
            row = etf15.loc[confirm_at] if confirm_at in etf15.index else None
            bound = signal.detail["opening_high" if signal.direction == "call" else "opening_low"]
            confirmed = row is not None and bool(
                row["close"] > max(bound, row["ema5"]) if signal.direction == "call"
                else row["close"] < min(bound, row["ema5"])
            )
            if not confirmed and not pending:
                pending = "opening_confirm_fail"
            if confirmed and confirm_at - MINUTE in tape.index:
                ref_price = float(tape.at[confirm_at - MINUTE, "close"])
                if tape.at[confirm_at - MINUTE, "volume"] > 0 and ref_price <= initial * 1.03:
                    add_qty = pos.lots(capital * target * 0.35, ref_price)

        if bar.volume <= 0:
            continue
        if pending and (pending != "opening_confirm_fail" or start >= add_at):
            pos.sell(start, bar.open, pos.open_qty, pending)
            break

        hard = basis * 0.70
        stop, stop_reason = hard, "hard_stop"
        if strong and tp1_done:
            rate = 0.35 if start < no_follow_at else 0.25
            trailing = max(trailing, peak * (1 - rate))
            if trailing > hard:
                stop, stop_reason = trailing, "trailing_stop"
        if bar.open <= stop:
            pos.sell(start, bar.open, pos.open_qty, stop_reason)
            break
        if start == add_at and add_qty and not pending and not tp1_done and bar.open <= initial * 1.03:
            allocated = min(capital * target * 0.35, capital - pos.premium - pos.fees)
            pos.buy(start, bar.open, min(add_qty, pos.lots(allocated, bar.open)), "opening_add")
            basis = pos.raw_basis()
            stop = basis * 0.70
        if bar.low <= stop:
            pos.sell(end, stop, pos.open_qty, stop_reason)
            break
        if pending or not confirmed or (opening_leg and start < add_at):
            continue
        if quick and bar.high >= basis * 1.10:
            pos.sell(end, basis * 1.10, pos.open_qty, "trend_quick_tp_10pct")
            break
        if not tp1_done and bar.high >= basis * (1.50 if strong else 1.35):
            tp1_done = True
            qty = pos.bought // (3 if strong else 2)
            if qty:
                pos.sell(end, basis * (1.50 if strong else 1.35), qty, "tp1")
        if not strong and bar.high >= basis * 3.0:
            pos.sell(end, basis * 3.0, pos.open_qty, "tp2")
            break
        peak = max(peak, bar.high)
        if start >= soft_at and not tp1_done and bar.low <= basis * soft_pct and (
                bar.close < bar.ema5 or underlying_reversed(etf15, end, signal.direction)):
            pending = "soft_stop_next_open"
        elif reversal and end == no_follow_at and peak < basis * 1.05 and bar.close <= basis * 0.97:
            pending = "no_follow_next_open"

    last = pos.fills[-1]
    net = pos.proceeds - pos.premium - pos.fees if pos.open_qty == 0 else None
    trade = {
        **chosen, **signal.detail, "trade_date": f"{date:%Y-%m-%d}", "strategy_leg": signal.leg,
        "direction": signal.direction, "signal_time": signal.at, "etf_quote_available_at": signal.at,
        "etf_close": signal.spot, "daily_ref_date": daily["daily_ref_date"],
        "prev_ma20": daily["daily_ref_ma20"], "entry_time": entry, "entry_price": initial,
        "entry_fill": pos.fills[0]["price"], "signal_strength": strength, "position_pct": target,
        "contracts": pos.bought, "planned_first_contracts": planned,
        "volume_share": pos.bought / chosen["volume15"] if chosen["volume15"] else None,
        "opening_confirm_pass": confirmed if opening_leg else None,
        "exit_time": last["at"] if net is not None else pd.NaT,
        "exit_reason": last["reason"] if net is not None else "unresolved_no_exit_print",
        "open_contracts": pos.open_qty, "premium": pos.premium, "sale_proceeds": pos.proceeds,
        "fee": pos.fees, "net_pnl": net, "capital_before": capital,
        "capital_after": capital + net if net is not None else None,
    }
    return (trade, pos.fills), ""


def day_signals(date, etf1, day15, etf_open, history, daily, iv):
    signals = []
    if date >= BASE_START:
        first = opening_signal(date, etf1, daily, history)
        if first:
            signals.append(first)
        signals.extend(fallback_signals(day15, daily, iv))
    at = pd.Timestamp(f"{date} 09:45")
    if etf_open > 0 and at in day15.index:
        spot = float(day15.at[at, "close"])
        move = spot / etf_open - 1
        if move >= 0.005:
            signals.append(Signal(at, LEGS[2], "put", spot, {"etf_intraday_return": move}))
    return sorted(signals, key=lambda signal: (signal.at, LEGS.index(signal.leg)))


def blocked(signal, last, fallback_entries, order_pending_until, cooldown_until, cluster):
    if order_pending_until is not None and signal.at <= order_pending_until:
        return "order_in_flight"
    if last is None:
        return ""
    if pd.isna(last["exit_time"]) or signal.at <= last["exit_time"]:
        return "position_in_flight"
    if signal.leg != LEGS[1] or last["strategy_leg"] != signal.leg:
        return "another_path_already_traded"
    if fallback_entries >= (1 if cluster < 0.015 else 2) or signal.direction != last["direction"]:
        return "fallback_daily_limit"
    if cooldown_until is not None and signal.at < cooldown_until:
        return "take_profit_cooldown"
    return ""


def run(args):
    history, daily, iv = load_daily_inputs()
    all_dates = daily.index.tolist()
    dates = [date for date in all_dates if args.start <= date <= args.end]
    if not dates:
        raise ValueError("The requested range has no ETF trading dates")
    first_index = all_dates.index(dates[0])
    history_dates = all_dates[max(0, first_index - 20):first_index] + dates
    etf, etf_open, etf15 = load_etf(args.etf_1m_root, history_dates)
    contracts = load_contracts()
    archive = OptionArchive(contracts, allow_partial=args.allow_partial_cache)
    capital = INITIAL
    trades, fills, audit, coverage = [], [], [], []
    counts = Counter()
    empty_etf = pd.DataFrame(index=pd.DatetimeIndex([]))
    for date in dates:
        month = date[:7]
        if archive.month != month:
            if args.verbose:
                print(f"Reading {month}", flush=True)
            archive.load_month(month)
        tapes = archive.days.get(date, {})
        day15 = etf15.get(date, empty_etf)
        coverage.append(dict(trade_date=date, etf_minutes=len(etf.get(date, ())),
                             etf_15m_bars=len(day15), option_source=archive.source, option_tapes=len(tapes)))
        if not tapes or day15.empty or not math.isfinite(capital):
            continue
        ref = daily.loc[date]
        previous_date = ref["daily_ref_date"]
        prior_iv = iv.loc[previous_date] if previous_date in iv.index else None
        last, order_pending_until, cooldown_until = None, None, None
        fallback_entries = 0
        signals = day_signals(date, etf[date], day15, etf_open.get(date, math.nan), history, ref, prior_iv)
        for signal in signals:
            record = {
                **signal.detail, "trade_date": date, "signal_time": signal.at, "strategy_leg": signal.leg,
                "direction": signal.direction, "etf_close": signal.spot,
            }
            reason = blocked(signal, last, fallback_entries, order_pending_until, cooldown_until,
                             ref["daily_ref_ma_cluster"])
            if reason:
                audit.append({**record, "decision": reason})
                continue
            candidates = select_candidates(tapes, contracts, signal.at, signal.direction, signal.leg, signal.spot,
                                           etf_open.get(date, math.nan), counts)
            if last is not None:
                candidates = [row for row in candidates if row["option_code"] == last["option_code"]]
            order, reason = pick_order(signal, candidates, ref, capital)
            record["eligible_candidates"] = len(candidates)
            if order is None:
                audit.append({**record, "decision": reason})
                continue
            chosen = order[0]
            record.update(chosen)
            order_pending_until = signal.at + MINUTE
            result, reason = replay_position(signal, order, tapes[chosen["option_code"]], day15, ref, capital)
            audit.append({**record, "decision": reason or "filled"})
            if result is None:
                continue
            trade, events = result
            trade_id = len(trades) + 1
            trade.update(trade_id=trade_id, option_source=archive.source)
            trades.append(trade)
            fills.extend(dict(trade_id=trade_id, **event) for event in events)
            last = trade
            if trade["capital_after"] is None:
                capital = math.nan
                break
            capital = trade["capital_after"]
            if signal.leg == LEGS[1]:
                fallback_entries += 1
                if trade["exit_reason"].startswith("tp"):
                    cooldown_until = trade["exit_time"] + 30 * MINUTE
    return pd.DataFrame(trades), pd.DataFrame(fills), pd.DataFrame(audit), pd.DataFrame(coverage), counts


def summarize(trades, decisions, coverage, counts):
    stats = []
    realized = trades.dropna(subset=["capital_after"]) if not trades.empty else trades
    curve = pd.Series([INITIAL, *realized.get("capital_after", [])])
    for leg in ("portfolio", *LEGS):
        group = realized if leg == "portfolio" or realized.empty else realized[realized["strategy_leg"].eq(leg)]
        net = float(group["net_pnl"].sum()) if len(group) else 0.0
        unresolved = len(trades) - len(realized)
        complete = leg == "portfolio" and unresolved == 0
        stats.append(dict(
            strategy_leg=leg, trades=len(group), net_pnl=net,
            win_rate=float(group["net_pnl"].gt(0).mean()) if len(group) else None,
            final_capital=float(curve.iloc[-1]) if complete else None,
            total_return=float(curve.iloc[-1] / INITIAL - 1) if complete else None,
            max_closed_trade_drawdown=float((1 - curve / curve.cummax()).max()) if complete else None,
            unresolved_positions=unresolved if leg == "portfolio" else None,
        ))
    data = dict(
        first_session=coverage.iloc[0]["trade_date"], last_session=coverage.iloc[-1]["trade_date"],
        sessions=len(coverage), etf_sessions=coverage["etf_minutes"].gt(0).sum(),
        archive_sessions=(coverage["option_source"].eq("monthly_archive") & coverage["option_tapes"].gt(0)).sum(),
        partial_sessions=(coverage["option_source"].eq("partial_cache") & coverage["option_tapes"].gt(0)).sum(),
        missing_option_sessions=coverage["option_tapes"].eq(0).sum(),
        **counts,
    )
    if not decisions.empty:
        data.update({f"decision_{key}": value for key, value in decisions["decision"].value_counts().items()})
    return pd.DataFrame(stats), pd.DataFrame([data])


def compare_historical(trades, destination):
    path = ROOT / "research" / "putrev_selection_capacity_aware_momentum_to_20260723_trades.csv"
    if not path.is_file() or trades.empty:
        return
    old = pd.read_csv(path, dtype={"option_code": str})
    capital_path = path.with_name(path.name.replace("_trades.csv", "_capital.csv"))
    if capital_path.is_file():
        capital = pd.read_csv(capital_path)
        keys = ["trade_date", "entry_time", "contract_id"]
        old = old.merge(capital[keys + ["net_pnl", "skipped"]], how="inner", on=keys, validate="one_to_one")
        old = old[~old["skipped"]]
    fields = ["trade_date", "strategy_leg", "entry_time", "exit_time", "direction", "option_code",
              "delta", "implied_volatility", "entry_price", "exit_reason", "net_pnl"]
    key = ["trade_date", "strategy_leg"]
    comparison = []
    for frame in (old, trades):
        frame = frame.reindex(columns=fields).sort_values("entry_time")
        frame["sequence"] = frame.groupby(key).cumcount() + 1
        comparison.append(frame)
    comparison[0].merge(comparison[1], on=key + ["sequence"], how="outer",
                        suffixes=("_historical", "_asof"), indicator=True).to_csv(destination, index=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    parser.add_argument("--etf-1m-root", type=Path, default=opening.ETF_1M_ROOT)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "build" / "kcb_1759_asof")
    parser.add_argument("--allow-partial-cache", action="store_true", help="Coverage diagnostic only")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    trades, fills, decisions, coverage, counts = run(args)
    summary, diagnostics = summarize(trades, decisions, coverage, counts)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, table in (("summary", summary), ("trades", trades), ("fills", fills),
                        ("decisions", decisions), ("coverage", coverage), ("diagnostics", diagnostics)):
        table.to_csv(args.output_dir / f"{name}.csv", index=False)
    compare_historical(trades, args.output_dir / "historical_comparison.csv")
    print(summary.to_string(index=False))
    print(diagnostics.to_string(index=False))


if __name__ == "__main__":
    main()
