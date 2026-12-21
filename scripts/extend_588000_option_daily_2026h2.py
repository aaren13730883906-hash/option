#!/usr/bin/env python3
"""Fetch missing 588000 option daily quotes for 2026-07-01..2026-11-04."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pandas as pd
import requests

import backtest_v02_recent_intraday as bt
import build_kcb_option_daily as daily_builder
import fetch_588000_reverse_option_1m as ifind_auth


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RISK_DIR = DATA / "raw_cache" / "risk_indicator_sse"
QUOTE_CACHE = DATA / "raw_cache" / "option_daily_ifind"
ETF_DAILY = DATA / "etf_daily_588000_588080.csv"
OPTION_DAILY = DATA / "kcb_option_daily.csv"
OPTION_DAILY_WITH_ETF = DATA / "kcb_option_daily_with_etf.csv"
RISK_DAILY = DATA / "kcb_option_risk_indicators.csv"
REPORT = ROOT / "research" / "588000_combo_option_daily_fetch_report.json"
HISTORY_URL = "https://quantapi.51ifind.com/api/v1/cmd_history_quotation"

START = "2026-07-01"
END = "2026-11-04"
UNDERLYING = "588000"

DAILY_COLUMNS = [
    "trade_date",
    "underlying_code",
    "underlying_name",
    "option_code",
    "contract_id",
    "contract_symbol",
    "option_type",
    "expiry_ym",
    "strike",
    "option_open",
    "option_high",
    "option_low",
    "option_close",
    "option_return",
    "option_volume",
    "implied_volatility",
    "hv_20d",
    "hv_30d",
    "hv_60d",
    "hv_120d",
    "delta",
    "theta",
    "gamma",
    "vega",
    "rho",
    "etf_open",
    "etf_high",
    "etf_low",
    "etf_close",
    "etf_return",
    "etf_volume",
    "etf_amount",
    "etf_bar_count",
]


def normalize_quotes(raw: pd.DataFrame, trade_date: str) -> pd.DataFrame:
    if raw.empty:
        return pd.DataFrame()
    out = raw.copy()
    if "thscode" not in out.columns:
        return pd.DataFrame()
    out["option_code"] = out["thscode"].astype(str).str.split(".").str[0].str.zfill(8)
    rename = {
        "open": "option_open",
        "high": "option_high",
        "low": "option_low",
        "close": "option_close",
        "volume": "option_volume",
        "amount": "option_amount",
        "changeRatio": "option_return_pct",
    }
    out = out.rename(columns=rename)
    for column in ["option_open", "option_high", "option_low", "option_close", "option_volume", "option_amount"]:
        out[column] = pd.to_numeric(out.get(column), errors="coerce")
    out["option_return"] = pd.to_numeric(out.get("option_return_pct"), errors="coerce") / 100.0
    out["trade_date"] = trade_date
    out = out.drop_duplicates("option_code", keep="last")
    return out[
        [
            "trade_date",
            "option_code",
            "option_open",
            "option_high",
            "option_low",
            "option_close",
            "option_volume",
            "option_amount",
            "option_return",
        ]
    ].sort_values("option_code").reset_index(drop=True)


def fetch_quotes(
    trade_date: str,
    codes: list[str],
    headers: dict[str, str],
    sleep: float,
    retries: int,
    refresh: bool = False,
) -> tuple[pd.DataFrame, bool]:
    cache_path = QUOTE_CACHE / f"{trade_date.replace('-', '')}.csv"
    codes = sorted(set(str(code).zfill(8) for code in codes))
    existing = pd.DataFrame()
    if cache_path.is_file() and cache_path.stat().st_size > 64 and not refresh:
        existing = pd.read_csv(cache_path, dtype={"option_code": str})
        existing["option_code"] = existing["option_code"].astype(str).str.zfill(8)
        existing = existing.drop_duplicates("option_code", keep="last")
    have = set(existing["option_code"].astype(str)) if not existing.empty else set()
    missing = [code for code in codes if code not in have]
    if not missing:
        return existing, True

    body = {
        "codes": ",".join(bt.option_thscode(code) for code in missing),
        "indicators": bt.INDICATORS,
        "startdate": trade_date,
        "enddate": trade_date,
        "functionpara": {"Fill": "Blank"},
    }
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            response = requests.post(HISTORY_URL, json=body, headers=headers, timeout=90)
            response.raise_for_status()
            payload = response.json()
            if payload.get("errorcode") not in (0, None):
                raise RuntimeError(f"iFinD error {payload.get('errorcode')}: {payload.get('errmsg')}")
            quotes = normalize_quotes(bt.normalize_tables(payload), trade_date)
            if quotes.empty:
                raise RuntimeError("empty iFinD daily response")
            quotes = quotes[quotes["option_code"].isin(set(missing))].reset_index(drop=True)
            if existing.empty:
                combined = quotes
            else:
                combined = pd.concat([existing, quotes], ignore_index=True)
                combined = combined.drop_duplicates("option_code", keep="last")
            combined = combined.sort_values("option_code").reset_index(drop=True)
            combined.to_csv(cache_path, index=False)
            time.sleep(sleep)
            return combined[combined["option_code"].isin(set(codes))].reset_index(drop=True), False
        except Exception as exc:  # noqa: BLE001 - vendor boundary, keep batch resumable.
            last_error = exc
            if attempt < retries:
                time.sleep(sleep * attempt * 5)
    raise RuntimeError(f"{trade_date}: {last_error}")


def load_risk_for_date(trade_date: str) -> pd.DataFrame:
    path = RISK_DIR / f"{trade_date.replace('-', '')}.csv"
    if not path.is_file():
        raise FileNotFoundError(path)
    raw = pd.read_csv(path, dtype=str)
    normalized = daily_builder.normalize_risk(raw)
    normalized = normalized[normalized["underlying_code"].eq(UNDERLYING)].copy()
    return normalized.drop_duplicates("option_code", keep="last").reset_index(drop=True)


def build_daily_rows(
    trade_date: str,
    risk: pd.DataFrame,
    quotes: pd.DataFrame,
    etf: pd.Series,
) -> pd.DataFrame:
    merged = risk.merge(quotes, on=["trade_date", "option_code"], how="left")
    for column in [
        "underlying_name",
        "etf_open",
        "etf_high",
        "etf_low",
        "etf_close",
        "etf_return",
        "etf_volume",
        "etf_amount",
        "etf_bar_count",
        "hv_20d",
        "hv_30d",
        "hv_60d",
        "hv_120d",
    ]:
        merged[column] = etf[column]
    return merged[DAILY_COLUMNS].copy()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sleep", type=float, default=0.15)
    parser.add_argument("--retries", type=int, default=4)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--limit-dates", type=int, default=None)
    args = parser.parse_args()

    QUOTE_CACHE.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)

    etf_all = pd.read_csv(ETF_DAILY, dtype={"underlying_code": str})
    etf = etf_all[etf_all["underlying_code"].eq(UNDERLYING)].set_index("trade_date")
    target_dates = [
        day
        for day in sorted(etf.index.astype(str).unique())
        if START <= day <= END
    ]
    if len(target_dates) != 85:
        raise AssertionError(f"Expected 85 ETF sessions in H2 window, found {len(target_dates)}")

    risk_daily = pd.read_csv(RISK_DAILY, dtype={"underlying_code": str, "option_code": str})
    existing_risk_dates = set(risk_daily["trade_date"].astype(str).unique())
    risk_dates_to_add = [day for day in target_dates if day not in existing_risk_dates]
    if risk_dates_to_add:
        risk_frames = []
        for day in risk_dates_to_add:
            risk_frames.append(load_risk_for_date(day))
        risk_daily = pd.concat([risk_daily, *risk_frames], ignore_index=True)
        risk_daily = risk_daily.drop_duplicates(
            ["trade_date", "underlying_code", "option_code", "contract_id"], keep="last"
        )
        risk_daily = risk_daily.sort_values(["trade_date", "underlying_code", "contract_id"]).reset_index(drop=True)
        risk_daily.to_csv(RISK_DAILY, index=False)

    option_daily = pd.read_csv(
        OPTION_DAILY,
        dtype={"option_code": str, "underlying_code": str, "contract_id": str},
    )
    kcb_daily = option_daily[option_daily["underlying_code"].eq(UNDERLYING)].copy()
    existing_codes_by_day = {
        str(day): set(group["option_code"].astype(str))
        for day, group in kcb_daily.groupby("trade_date")
    }
    existing_partial_dates = sorted(
        day for day in target_dates if existing_codes_by_day.get(day)
    )
    if args.refresh:
        option_daily = option_daily[
            ~(option_daily["underlying_code"].eq(UNDERLYING) & option_daily["trade_date"].astype(str).isin(target_dates))
        ].copy()
        existing_codes_by_day = {}
    tasks = []
    for day in target_dates:
        risk = load_risk_for_date(day)
        if risk.empty:
            raise RuntimeError(f"{day}: no 588000 risk rows")
        risk_codes = set(risk["option_code"].astype(str))
        missing_codes = sorted(risk_codes - existing_codes_by_day.get(day, set()))
        if missing_codes:
            tasks.append((day, missing_codes))
    if args.limit_dates:
        tasks = tasks[: args.limit_dates]

    token = ifind_auth.get_access_token()
    headers = {"Content-Type": "application/json", "access_token": token}
    new_frames: list[pd.DataFrame] = []
    failures: list[dict[str, str]] = []
    fetched_tasks = 0
    cached_tasks = 0
    contract_rows_added = 0
    for index, (day, missing_codes) in enumerate(tasks, start=1):
        try:
            risk = load_risk_for_date(day)
            risk_missing = risk[risk["option_code"].astype(str).isin(set(missing_codes))].copy()
            quotes, cache_hit = fetch_quotes(
                day, missing_codes, headers, args.sleep, args.retries, refresh=args.refresh
            )
            frame = build_daily_rows(day, risk_missing, quotes, etf.loc[day])
            if frame["option_close"].notna().sum() == 0:
                raise RuntimeError("no option_close values")
            new_frames.append(frame)
            contract_rows_added += len(frame)
            if cache_hit:
                cached_tasks += 1
            else:
                fetched_tasks += 1
            print(
                f"[{index}/{len(tasks)}] {day} missing_codes={len(missing_codes)} "
                f"added={len(frame)} quoted={int(frame['option_close'].notna().sum())} "
                f"{'cached' if cache_hit else 'fetched'}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001 - keep batch resumable.
            failures.append({"date": day, "error": str(exc)})
            print(f"[{index}/{len(tasks)}] FAIL {day}: {exc}", flush=True)

    if new_frames:
        added = pd.concat(new_frames, ignore_index=True)
        option_daily = pd.concat([option_daily, added], ignore_index=True)
        option_daily = option_daily.drop_duplicates(
            ["trade_date", "underlying_code", "option_code", "contract_id"], keep="last"
        )
        option_daily = option_daily.sort_values(["trade_date", "underlying_code", "contract_id"]).reset_index(drop=True)
        option_daily[DAILY_COLUMNS].to_csv(OPTION_DAILY, index=False)
        option_daily[DAILY_COLUMNS].to_csv(OPTION_DAILY_WITH_ETF, index=False)

    h2 = option_daily[
        option_daily["underlying_code"].eq(UNDERLYING)
        & option_daily["trade_date"].astype(str).between(START, END)
    ]
    covered_dates = sorted(h2.loc[h2["option_close"].notna(), "trade_date"].astype(str).unique())
    missing_after = [day for day in target_dates if day not in covered_dates]
    daily_codes_by_day = {
        str(day): set(group["option_code"].astype(str))
        for day, group in h2.groupby("trade_date")
    }
    incomplete_dates = []
    for day in target_dates:
        risk_codes = set(load_risk_for_date(day)["option_code"].astype(str))
        missing_codes = sorted(risk_codes - daily_codes_by_day.get(day, set()))
        if missing_codes:
            incomplete_dates.append({"date": day, "missing_codes": len(missing_codes)})
    report = {
        "window": [START, END],
        "target_etf_sessions": len(target_dates),
        "existing_partial_dates_before": existing_partial_dates,
        "requested_tasks": len(tasks),
        "fetched_tasks": fetched_tasks,
        "cached_tasks": cached_tasks,
        "failed_dates": failures,
        "contract_rows_added": contract_rows_added,
        "covered_option_dates_after": len(covered_dates),
        "missing_dates_after": missing_after,
        "incomplete_dates_after": incomplete_dates,
        "h2_option_daily_rows": len(h2),
        "total_option_daily_rows": len(option_daily),
        "total_risk_daily_rows": len(risk_daily),
        "risk_dates_added": len(risk_dates_to_add),
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if missing_after or incomplete_dates:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
