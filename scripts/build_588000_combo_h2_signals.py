#!/usr/bin/env python3
"""Confirm 2026H2 combo signals using the exact daily/15m rules."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

import backtest_kcb_1759_asof as intraday
import kcb_combo_inputs as combo
import kcb_asof_market as market


ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "research"
SWING_RULE = RESEARCH / "588000_etf21202_signals_rule.csv"
START = "2026-07-01"
END = "2026-11-04"


def native(value):
    if isinstance(value, pd.Timestamp):
        return value.isoformat(sep=" ")
    if hasattr(value, "item"):
        return value.item()
    if pd.isna(value):
        return None
    return value


def native_mapping(mapping: dict) -> dict:
    return {key: native(value) for key, value in mapping.items()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    args = parser.parse_args()

    history, daily, iv = combo.daily_inputs()
    sessions = daily.index.tolist()
    target_dates = [day for day in sessions if args.start <= day <= args.end]
    print(
        f"loading ETF bars for {len(sessions)} sessions, target={len(target_dates)}",
        flush=True,
    )
    etfs, opens, bars15 = market.load_etf(combo.ROOT, sessions)

    signals = []
    daily_status = []
    for index, day in enumerate(target_dates, start=1):
        ref = daily.loc[day]
        previous = ref["daily_ref_date"]
        prior_iv = iv.loc[previous] if previous in iv.index else None
        bars = etfs.get(day)
        frame = bars15.get(day)
        if bars is None or frame is None:
            raise RuntimeError(f"Missing ETF bars on {day}")
        first = intraday.opening_signal(day, bars, ref, history)
        day_signals = [first] if first else []
        day_signals.extend(intraday.fallback_signals(frame, ref, prior_iv))
        day_signals.sort(key=lambda signal: (signal.at, intraday.LEGS.index(signal.leg)))
        for signal in day_signals:
            signals.append(
                {
                    "day": day,
                    "at": signal.at.isoformat(sep=" "),
                    "leg": signal.leg,
                    "direction": signal.direction,
                    "spot": float(signal.spot),
                    "detail": native_mapping(signal.detail),
                    "etf_open": float(opens[day]),
                    "daily_direction": ref["daily_direction"],
                    "daily_ref_date": previous,
                    "daily_ref_volume_ratio20": native(ref["daily_ref_volume_ratio20"]),
                    "daily_ref_ma_cluster": native(ref["daily_ref_ma_cluster"]),
                    "prior_market_iv": None if prior_iv is None else native(prior_iv["market_iv"]),
                    "prior_iv_rank_252": None if prior_iv is None else native(prior_iv["iv_rank_252"]),
                }
            )
        if first or len(day_signals) > int(bool(first)):
            print(
                f"[{index}/{len(target_dates)}] {day} "
                + ", ".join(f"{item.leg}:{item.direction}@{item.at:%H:%M}" for item in day_signals),
                flush=True,
            )
        daily_status.append(
            {
                "day": day,
                "etf_minutes": int(len(bars)),
                "etf_intervals": int(len(frame)),
                "daily_direction": ref["daily_direction"],
                "prior_iv_date": previous,
                "prior_market_iv": None if prior_iv is None else native(prior_iv["market_iv"]),
                "prior_iv_rank_252": None if prior_iv is None else native(prior_iv["iv_rank_252"]),
                "opening": int(bool(first)),
                "fallback": len(day_signals) - int(bool(first)),
            }
        )

    swing_rule = pd.read_csv(SWING_RULE, dtype={"signal_date": str})
    swing_h2 = swing_rule[swing_rule["signal_date"].between(args.start.replace("-", ""), args.end.replace("-", ""))]

    payload = {
        "window": [args.start, args.end],
        "sessions": len(target_dates),
        "signals": signals,
        "daily_status": daily_status,
        "swing_rule_h2_count": int(len(swing_h2)),
        "swing_rule_h2_dates": swing_h2["signal_date"].tolist(),
    }
    json_path = RESEARCH / "588000_combo_h2_signals_20261104.json"
    csv_path = RESEARCH / "588000_combo_h2_signals_20261104.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if signals:
        pd.DataFrame(signals).to_csv(csv_path, index=False)
    else:
        pd.DataFrame(columns=["day", "at", "leg", "direction", "spot"]).to_csv(csv_path, index=False)

    counts = pd.Series([item["leg"] for item in signals]).value_counts().to_dict()
    print(
        json.dumps(
            {
                "sessions": len(target_dates),
                "signals": len(signals),
                "by_leg": counts,
                "swing_rule_h2_count": int(len(swing_h2)),
                "output_json": str(json_path),
                "output_csv": str(csv_path),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
