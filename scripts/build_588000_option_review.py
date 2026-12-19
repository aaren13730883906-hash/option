"""Build a self-contained, read-only 588000 signal event study."""

from __future__ import annotations

import csv
import json
import math
from datetime import date
from functools import lru_cache
from pathlib import Path
from statistics import mean, median

import pandas as pd

import backtest_kcb_option_swing_account as market


DEST = market.ROOT / "research"
NAME = "588000_etf21202_option_review"
WINDOW = 20
HORIZONS = (1, 2, 3, 5, 10, 15, 20)
TARGETS = (30, 50, 100, 200)
EXPIRIES = ("近月", "次月", "首季月")
STRIKES = ("实二", "实一", "平值", "虚一", "虚二")
REFERENCE = "原基准"
SLOTS = [REFERENCE] + [term + level for term in EXPIRIES for level in STRIKES]
SLIP = market.SLIP
FEE = market.FEE


def number(value):
    return None if pd.isna(value) or value in ("", "-") else float(value)


def change(last, first):
    return round(100 * (last / first - 1), 5)


@lru_cache(None)
def risk_sheet(day):
    path = market.LISTINGS / (day.replace("-", "") + ".csv")
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {
            row["SECURITY_ID"]: row for row in csv.DictReader(handle)
            if row["CONTRACT_ID"].startswith("588000C") and row["TRADE_DATE"] == day
        }


def greeks(day, code):
    row = risk_sheet(day).get(code, {})
    return [number(row.get(key)) for key in (
        "IMPLC_VOLATLTY", "DELTA_VALUE", "GAMMA_VALUE", "THETA_VALUE", "VEGA_VALUE"
    )]


def select(day, spot, contracts):
    chain = {}
    for code, row in risk_sheet(day).items():
        identifier = row["CONTRACT_ID"]
        contract = contracts[code]
        if contract.expiry <= day or identifier[11] != "M":
            continue
        assert contract.direction == "看涨" and math.isclose(
            contract.strike, int(identifier[12:17]) / 1000
        )
        assert contract.expiry[2:7].replace("-", "") == identifier[7:11]
        strikes = chain.setdefault(contract.expiry, {})
        assert contract.strike not in strikes
        strikes[contract.strike] = code
    chosen = {}
    for index, expiry in enumerate(sorted(chain)[:3]):
        strikes = sorted(chain[expiry])
        center = min(range(len(strikes)), key=lambda pos: (round(abs(strikes[pos] - spot), 8), pos))
        for offset, level in enumerate(STRIKES, -2):
            if 0 <= center + offset < len(strikes):
                chosen[EXPIRIES[index] + level] = chain[expiry][strikes[center + offset]]
        if index == 1:
            below = [strike for strike in strikes if strike < spot]
            if below:
                chosen[REFERENCE] = chain[expiry][max(below)]
    return chosen


def fills(bars, start, end):
    return next((bar for bar in bars if start <= bar[0][11:] <= end), None)


def price_path(days, code, contract):
    paths = []
    for day in days:
        if day > contract.expiry:
            break
        bars = market.option_tape(code, day[:7]).get(day, [])
        paths.append([(stamp.strftime("%Y-%m-%d %H:%M"), price, volume)
                      for stamp, price, volume in bars])
        assert all(left[0] < right[0] for left, right in zip(paths[-1], paths[-1][1:]))
    return paths


def event_path(days, code, contract):
    paths = price_path(days, code, contract)
    early = fills(paths[0], "14:56", "14:56")
    late = fills(paths[1], "09:46", "09:49") if len(paths) > 1 else None
    entries = [early, late]
    multiplier = contract.multiplier
    paid = [entry[1] * multiplier * (1 + SLIP) + FEE if entry else None for entry in entries]
    states = [dict(peak=None, trough=None, hits={}, bars=0) for entry in entries]
    timeline = []
    for step, bars in enumerate(paths):
        day = days[step]
        sell = fills(bars, "14:50", "14:56") if step else None
        item = dict(exit=sell, risk=greeks(day, code), volume=sum(bar[2] for bar in bars),
                    last=bars[-1] if bars else None, net=[], high=[], low=[], giveback=[])
        for mode, entry in enumerate(entries):
            state = states[mode]
            highest = lowest = None
            net = giveback = None
            if entry:
                for stamp, price, volume in bars:
                    if stamp <= entry[0]:
                        continue
                    value = change(price * multiplier * (1 - SLIP) - FEE, paid[mode])
                    state["bars"] += 1
                    if highest is None or value > highest:
                        highest = value
                    if lowest is None or value < lowest:
                        lowest = value
                    if state["peak"] is None or state["peak"][0] < value:
                        state["peak"] = [value, stamp, step]
                    if state["trough"] is None or state["trough"][0] > value:
                        state["trough"] = [value, stamp, step]
                    if sell and stamp == sell[0]:
                        net = value
                        giveback = round(state["peak"][0] - value, 5)
                    for target in TARGETS:
                        if target not in state["hits"] and value >= target:
                            state["hits"][target] = [stamp, min(0, state["trough"][0]), step]
            item["net"].append(net)
            item["giveback"].append(giveback)
            item["high"].append(highest)
            item["low"].append(lowest)
        timeline.append(item)
    return dict(code=code, expiry=contract.expiry, strike=contract.strike,
                multiplier=multiplier, dte=(date.fromisoformat(contract.expiry) -
                date.fromisoformat(days[0])).days, entries=entries, states=states, path=timeline)


def load_market():
    daily = pd.read_csv(market.DAILY).query("underlying_code == 588000").set_index("trade_date").sort_index()
    assert daily.index.is_unique and daily.etf_close.gt(0).all()
    for length in (5, 10, 20):
        daily[f"ma{length}"] = daily.etf_close.rolling(length).mean()
    iv = pd.read_csv(market.DATA / "kcb_market_iv_daily.csv").query("underlying_code == 588000")
    return daily.join(iv.set_index("trade_date")[["market_iv", "iv_percentile_252"]], validate="1:1")


def build_event(row, daily, contracts, indices):
    day = pd.Timestamp(str(row.signal_date)).date().isoformat()
    index = daily.index.get_loc(day)
    days = list(daily.index[index:index + WINDOW + 1])
    assert len(days) == WINDOW + 1 and days[1].replace("-", "") == str(row.next_trade_date)
    assert index >= 65 and market.etf_prices(day)["14:55"] == row.close_1455
    previous = daily.iloc[index - 1]
    window = daily.iloc[index - 45:index + WINDOW + 1]
    chart = []
    for stamp, bar in window.iterrows():
        chart.append([stamp, *[number(bar[key]) for key in (
            "etf_open", "etf_high", "etf_low", "etf_close", "etf_volume",
            "ma5", "ma10", "ma20", "market_iv", "iv_percentile_252"
        )]])
    prior = {length: change(row.close_1455, daily.etf_close.iloc[index - length])
             for length in (5, 10, 20, 45)}
    slopes = [round(getattr(row, key) - previous[key], 6) for key in ("ma5", "ma10", "ma20")]
    for length in (5, 10, 20):
        average = (daily.etf_close.iloc[index - length + 1:index].sum() + row.close_1455) / length
        assert abs(average - getattr(row, f"ma{length}")) < 1e-6, (day, length, average)
    etf = []
    for step, stamp in enumerate(days):
        prices = [(minute, value) for minute, value in market.etf_prices(stamp).items()
                  if (step or minute > "14:55") and minute <= "15:00" and value > 0]
        assert prices
        high = max(prices, key=lambda item: item[1])
        low = min(prices, key=lambda item: item[1])
        etf.append(dict(close=change(daily.etf_close.loc[stamp], row.close_1455),
                        high=[change(high[1], row.close_1455), stamp + " " + high[0], step],
                        low=[change(low[1], row.close_1455), stamp + " " + low[0], step]))
    chosen = select(day, row.close_1455, contracts)
    options = {code: event_path(days, code, contracts[code]) for code in sorted(set(chosen.values()))}
    print(day, len(options), chosen.get(REFERENCE), flush=True)
    return dict(day=day, signal=row._asdict(), prior=prior, slopes=slopes,
                breakout=change(row.close_1455, daily.etf_high.iloc[index - 20:index].max()),
                previous=index - max((pos for pos in indices if pos < index), default=index) or None,
                following=min((pos for pos in indices if pos > index), default=index) - index or None,
                chart=chart, etf=etf, chosen=chosen, options=options)


def paired(events, step):
    pairs = []
    for event in events:
        contract = event["options"][event["chosen"][REFERENCE]]
        if len(contract["path"]) > step:
            values = contract["path"][step]["net"]
            if all(value is not None for value in values):
                pairs.append(values)
    return dict(n=len(pairs), means=[round(mean(values), 2) for values in zip(*pairs)],
                medians=[round(median(values), 2) for values in zip(*pairs)],
                wins=[sum(value > 0 for value in values) for values in zip(*pairs)])


def main():
    daily = load_market()
    contracts = market.load_contracts()
    signals = pd.read_csv(DEST / "588000_etf21202_signals_rule.csv", dtype={"anchor_date": str}).fillna("")
    assert signals.signal_date.is_unique and signals.signal_date.is_monotonic_increasing
    assert signals.rule_signal.eq(1).all() and signals.etf_symbol.eq("588000.SH").all()
    indices = [daily.index.get_loc(pd.Timestamp(str(day)).date().isoformat()) for day in signals.signal_date]
    events = [build_event(row, daily, contracts, indices) for row in signals.itertuples(index=False)]
    summary = {step: paired(events, step) for step in HORIZONS}
    result = dict(events=events, summary=summary, slots=SLOTS, horizons=HORIZONS, targets=TARGETS,
                  slip=SLIP, fee=FEE, window=WINDOW)
    content = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    (DEST / f"{NAME}.json").write_text(content, encoding="utf-8")
    render(content)
    print(summary)


def render(content):
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    assert template.count("__REVIEW_DATA__") == 1
    html = template.replace("__REVIEW_DATA__", content.replace("</", "<\\/"))
    (DEST / f"{NAME}.html").write_text(html, encoding="utf-8")


if __name__ == "__main__":
    main()
