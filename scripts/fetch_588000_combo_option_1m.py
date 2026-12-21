#!/usr/bin/env python3
"""Fetch only the missing 588000 option 1-minute bars for combo signals."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

import fetch_588000_reverse_option_1m as ifind


ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "research" / "588000_combo_option_requirements_20261104.csv"
INTRADAY_CACHE = ROOT / "data" / "intraday_cache"
REPORT = ROOT / "research" / "588000_combo_option_1m_fetch_report.json"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sleep", type=float, default=0.12)
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    requirements = pd.read_csv(REQUIREMENTS, dtype={"option_code": str})
    requirements["option_code"] = requirements["option_code"].str.zfill(8)
    pairs = (
        requirements[["signal_date", "option_code"]]
        .drop_duplicates()
        .sort_values(["signal_date", "option_code"])
        .to_dict("records")
    )
    if args.limit:
        pairs = pairs[: args.limit]

    INTRADAY_CACHE.mkdir(parents=True, exist_ok=True)
    token = ifind.get_access_token()
    headers = {"Content-Type": "application/json", "access_token": token}

    cached = fetched = failed = 0
    failures = []
    for index, pair in enumerate(pairs, start=1):
        day = str(pair["signal_date"])
        code = str(pair["option_code"]).zfill(8)
        path = INTRADAY_CACHE / f"{day}_{code}_1m.csv"
        if path.is_file() and path.stat().st_size > 64 and not args.refresh:
            cached += 1
            print(f"[{index}/{len(pairs)}] {day} {code} cached", flush=True)
            continue
        try:
            frame = ifind.fetch_day(code, day, headers, args.sleep, args.retries)
        except Exception as exc:  # noqa: BLE001 - keep batch resumable.
            failed += 1
            failures.append({"date": day, "code": code, "error": str(exc)})
            print(f"[{index}/{len(pairs)}] FAIL {day} {code}: {exc}", flush=True)
            continue
        if frame.empty or not frame["close"].notna().any():
            failed += 1
            failures.append({"date": day, "code": code, "error": "empty or no valid prices"})
            print(f"[{index}/{len(pairs)}] EMPTY {day} {code}", flush=True)
            continue
        frame.to_csv(path, index=False)
        fetched += 1
        valid = frame[frame["close"].notna()]
        print(
            f"[{index}/{len(pairs)}] {day} {code} rows={len(frame)} "
            f"valid={len(valid)} first={valid['datetime'].iloc[0]} last={valid['datetime'].iloc[-1]}",
            flush=True,
        )

    missing = []
    for pair in pairs:
        day = str(pair["signal_date"])
        code = str(pair["option_code"]).zfill(8)
        path = INTRADAY_CACHE / f"{day}_{code}_1m.csv"
        if not path.is_file() or path.stat().st_size <= 64:
            missing.append({"date": day, "code": code})

    report = {
        "requested_unique_pairs": len(pairs),
        "cached": cached,
        "fetched": fetched,
        "failed": failed,
        "failures": failures,
        "missing_after": missing,
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if missing:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
