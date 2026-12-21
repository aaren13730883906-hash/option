#!/usr/bin/env python3
"""Append missing 588000 ETF daily bars from local 1-minute archives."""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import pandas as pd

import backtest_v10_opening_range_b as opening


ROOT = Path(__file__).resolve().parents[1]
ETF_DAILY = ROOT / "data" / "etf_daily_588000_588080.csv"
ETF_1M_ROOT = opening.ETF_1M_ROOT


def archive_days(start: str, end: str) -> list[str]:
    days: list[str] = []
    current = pd.Timestamp(start).to_period("M")
    final = pd.Timestamp(end).to_period("M")
    while current <= final:
        folder = ETF_1M_ROOT / str(current)
        if folder.is_dir():
            for path in sorted(folder.glob("*_1min.zip")):
                day = path.name[:8]
                if start.replace("-", "") <= day <= end.replace("-", ""):
                    days.append(f"{day[:4]}-{day[4:6]}-{day[6:]}")
        current += 1
    return sorted(set(days))


def aggregate_day(day: str) -> dict | None:
    raw = opening.load_etf_1m(ETF_1M_ROOT, day, "588000")
    if raw.empty:
        return None
    return {
        "underlying_code": "588000",
        "underlying_name": "科创50ETF",
        "etf_open": float(raw["open"].iloc[0]),
        "etf_high": float(raw["high"].max()),
        "etf_low": float(raw["low"].min()),
        "etf_close": float(raw["close"].iloc[-1]),
        "etf_volume": float(raw["volume"].sum()) * 100.0,
        "etf_amount": float(raw["amount"].sum()),
        "etf_bar_count": int(len(raw)),
        "trade_date": day,
    }


def add_derived_columns(frame: pd.DataFrame) -> pd.DataFrame:
    out = frame.sort_values("trade_date").reset_index(drop=True)
    out["etf_return"] = out["etf_close"].pct_change()
    for window in [20, 30, 60, 120]:
        out[f"hv_{window}d"] = out["etf_return"].rolling(window).std() * math.sqrt(252)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2026-07-01")
    parser.add_argument("--end", default="2026-11-04")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()

    raw = pd.read_csv(ETF_DAILY, dtype={"underlying_code": str})
    columns = list(raw.columns)
    target = raw[raw["underlying_code"].eq("588000")].copy()
    other = raw[~raw["underlying_code"].eq("588000")].copy()
    existing_dates = set(target["trade_date"].astype(str))

    days = archive_days(args.start, args.end)
    missing = [day for day in days if day not in existing_dates]
    if args.refresh:
        target = target[~target["trade_date"].astype(str).isin(days)]
        missing = days
    rows = []
    for index, day in enumerate(missing, start=1):
        row = aggregate_day(day)
        if row is None:
            print(f"[{index}/{len(missing)}] {day} empty", flush=True)
            continue
        rows.append(row)
        print(
            f"[{index}/{len(missing)}] {day} close={row['etf_close']} "
            f"volume={row['etf_volume']:.0f} bars={row['etf_bar_count']}",
            flush=True,
        )

    if rows:
        appended = pd.DataFrame(rows)
        combined = pd.concat([target, appended], ignore_index=True)
    else:
        combined = target.copy()
    combined = add_derived_columns(combined)
    combined = combined[columns]

    check = target.sort_values("trade_date").reset_index(drop=True)
    merged_check = combined.set_index("trade_date").loc[check["trade_date"]].reset_index()
    for column in ["etf_open", "etf_high", "etf_low", "etf_close", "etf_volume", "etf_amount"]:
        if not merged_check[column].equals(check[column]):
            raise AssertionError(f"Existing ETF values changed in {column}")
    for column in ["etf_return", "hv_20d", "hv_30d", "hv_60d", "hv_120d"]:
        delta = (merged_check[column] - check[column]).abs().max()
        if pd.notna(delta) and delta > 1e-12:
            raise AssertionError(f"Existing derived values changed in {column}: {delta}")

    output = pd.concat([combined, other], ignore_index=True)[columns]
    output.to_csv(ETF_DAILY, index=False)
    print(
        f"appended={len(rows)} total={len(output)} "
        f"588000_end={combined['trade_date'].max()}",
        flush=True,
    )


if __name__ == "__main__":
    main()
