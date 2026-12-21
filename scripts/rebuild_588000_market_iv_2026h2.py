#!/usr/bin/env python3
"""Extend 588000 market IV through 2026-11-04 without changing existing rows."""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

import analyze_iv_regime as iv_regime


ROOT = Path(__file__).resolve().parents[1]
OPTION_DAILY = ROOT / "data" / "kcb_option_daily.csv"
MARKET_IV = ROOT / "data" / "kcb_market_iv_daily.csv"
COLUMNS = [
    "underlying_code",
    "trade_date",
    "market_iv",
    "atm_iv_mean",
    "sample_contracts",
    "avg_abs_moneyness",
    "iv_rank_252",
    "iv_percentile_252",
]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2026-07-01")
    parser.add_argument("--end", default="2026-11-04")
    args = parser.parse_args()

    existing = pd.read_csv(MARKET_IV, dtype={"underlying_code": str})
    existing["trade_date"] = existing["trade_date"].astype(str)

    daily = pd.read_csv(
        OPTION_DAILY,
        dtype={"option_code": str, "contract_id": str, "underlying_code": str},
    )
    features = iv_regime.add_time_features(daily)
    market = iv_regime.build_market_iv(features)
    market["trade_date"] = market["trade_date"].dt.strftime("%Y-%m-%d")
    market = market[COLUMNS].sort_values(["underlying_code", "trade_date"]).reset_index(drop=True)

    old_kcb = existing[
        existing["underlying_code"].eq("588000") & existing["trade_date"].lt(args.start)
    ].sort_values("trade_date").reset_index(drop=True)
    new_kcb_all = market[market["underlying_code"].eq("588000")].reset_index(drop=True)
    recomputed_old = new_kcb_all[new_kcb_all["trade_date"].lt(args.start)].reset_index(drop=True)
    if len(recomputed_old) != len(old_kcb):
        raise AssertionError(f"Old 588000 row count changed: {len(old_kcb)} -> {len(recomputed_old)}")
    if not recomputed_old["trade_date"].equals(old_kcb["trade_date"]):
        raise AssertionError("Old 588000 trade_date sequence changed")
    for column in ["market_iv", "atm_iv_mean", "sample_contracts", "avg_abs_moneyness", "iv_rank_252", "iv_percentile_252"]:
        left = pd.to_numeric(recomputed_old[column], errors="coerce")
        right = pd.to_numeric(old_kcb[column], errors="coerce")
        if not ((left.isna() & right.isna()) | ((left - right).abs() <= 1e-12)).all():
            raise AssertionError(f"Old 588000 values changed in {column}")

    other = existing[~existing["underlying_code"].eq("588000")].copy()
    new_kcb = new_kcb_all[new_kcb_all["trade_date"].between(args.start, args.end)].copy()
    expected_days = (
        daily[
            daily["underlying_code"].eq("588000")
            & daily["trade_date"].astype(str).between(args.start, args.end)
        ]["trade_date"].astype(str).nunique()
    )
    if len(new_kcb) != expected_days:
        raise AssertionError(f"Market IV dates {len(new_kcb)} != option daily sessions {expected_days}")
    if new_kcb["market_iv"].isna().any() or new_kcb["iv_rank_252"].isna().any():
        missing = new_kcb.loc[new_kcb["market_iv"].isna() | new_kcb["iv_rank_252"].isna(), "trade_date"].tolist()
        raise AssertionError(f"Missing IV or rank on {missing}")

    combined = pd.concat([old_kcb, other, new_kcb], ignore_index=True)[COLUMNS]
    combined = combined.sort_values(["underlying_code", "trade_date"]).reset_index(drop=True)
    combined.to_csv(MARKET_IV, index=False)
    print(
        combined.groupby("underlying_code")["trade_date"].agg(["min", "max", "count"]).to_string(),
        flush=True,
    )
    print(new_kcb.tail(5).to_string(index=False), flush=True)


if __name__ == "__main__":
    main()
