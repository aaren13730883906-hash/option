"""Point-in-time inputs for the 588000 shared-account replay."""

from collections import Counter
from dataclasses import dataclass
from io import StringIO
from itertools import groupby

import pandas as pd

import backtest_kcb_1759_asof as intraday
import kcb_asof_market as market
import replay_588000_drawdown as swing


START = "2023-06-05"
END = "2026-06-30"
ROOT = intraday.opening.ETF_1M_ROOT


@dataclass
class Session:
    day: str
    daily: pd.Series
    day15: pd.DataFrame
    etf_open: float
    signals: list
    tapes: dict
    holiday: bool


def daily_inputs():
    history, _, iv = market.load_daily_inputs()
    first = history.trade_date.min().strftime("%Y-%m-%d")
    prior = sorted(path.name[:8] for path in ROOT.glob("2023-??/*_1min.zip")
                   if path.name[:8] < first.replace("-", ""))[-26:]
    assert len(prior) == 26 and prior[-1] == START.replace("-", "")
    warmup = []
    for key in prior:
        day = pd.Timestamp(key).strftime("%Y-%m-%d")
        raw = intraday.opening.load_etf_1m(ROOT, day, "588000")
        assert not raw.empty and raw.trade_date.eq(day).all()
        warmup.append(dict(trade_date=pd.Timestamp(day), underlying_code="588000",
                           etf_open=raw.open.iloc[0], etf_close=raw.close.iloc[-1],
                           etf_high=raw.high.max(), etf_low=raw.low.min(),
                           etf_volume=raw.volume.sum(), etf_amount=raw.amount.sum()))
    history = pd.concat([pd.DataFrame(warmup), history], ignore_index=True)
    assert history.trade_date.is_monotonic_increasing and history.trade_date.is_unique
    history["etf_volume"] = market.volume_shares(history.etf_volume, history.etf_amount, history.etf_close)
    assert history.etf_volume.notna().all()
    daily = intraday.legacy.load_daily_direction("588000", StringIO(history.to_csv(index=False))).set_index("trade_date")
    return history, daily, iv


def inputs():
    history, daily, iv = daily_inputs()
    sessions = daily.index[daily.index <= END].tolist()
    dates = [day for day in sessions if START <= day]
    assert dates == [START] + [day for day in swing.SESSIONS if START < day <= END]
    assert dates[-1] == END and daily.index[daily.index.get_loc(END) + 1] == "2026-07-01"
    etfs, opens, bars15 = market.load_etf(ROOT, sessions)
    contracts = market.load_contracts()
    archive = market.OptionArchive(contracts)
    coverage, ready = [], []
    swing_contracts = swing.market.load_contracts()
    for month, group in groupby(dates, key=lambda day: day[:7]):
        archive.load_month(month)
        assert archive.source == "monthly_archive", month
        for day in group:
            tapes = archive.days.get(day, {})
            ref = daily.loc[day]
            previous = ref.daily_ref_date
            assert previous < day and ref.daily_ref_volume_ratio20 > 0
            prior_iv = iv.loc[previous] if previous in iv.index else None
            rank_ok = prior_iv is not None and pd.notna(prior_iv.iv_rank_252)
            bars = etfs[day]
            frame = bars15[day]
            assert len(bars) == 240 and len(frame) == 16 and tapes, (day, len(bars), len(frame), len(tapes))
            first = intraday.opening_signal(day, bars, ref, history)
            signals = [first] if first else []
            signals.extend(intraday.fallback_signals(frame, ref, prior_iv))
            signals.sort(key=lambda signal: (signal.at, intraday.LEGS.index(signal.leg)))
            if day in swing.SIGNALS:
                event = swing.SIGNALS[day]
                spot = float(bars.at[pd.Timestamp(day + " 14:54"), "close"])
                assert spot == event["signal"]["close_1455"]
                code = swing.review.select(day, spot, swing_contracts)["近月实二"]
                assert code == event["chosen"]["近月实二"] and code in tapes
            next_day = daily.index[daily.index.get_loc(day) + 1]
            holiday = swing.days(day, next_day) - 1 >= swing.original.LONG_BREAK
            ready.append(Session(day, ref, frame, opens[day], signals, dict(tapes) if signals else {}, holiday))
            coverage.append(dict(day=day, etf_minutes=len(bars), etf_intervals=len(frame), contracts=len(tapes),
                                 contract_minutes=sum(len(tape) for tape in tapes.values()),
                                 iv_day=previous, iv_ready=rank_ok, holiday=holiday, opening=int(bool(first)),
                                 fallback=len(signals) - int(bool(first)), swing=int(day in swing.SIGNALS)))
        print(month, len(coverage), "sessions", flush=True)
    assert len(ready) == len(dates)
    return ready, contracts, coverage


if __name__ == "__main__":
    prepared, _, inventory = inputs()
    print("first valid IV", next(row for row in inventory if row["iv_ready"]))
    print("signals", Counter(signal.leg for day in prepared for signal in day.signals))
