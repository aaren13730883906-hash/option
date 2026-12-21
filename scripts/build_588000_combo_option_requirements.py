#!/usr/bin/env python3
"""Build the full option-contract requirement list for confirmed 2026H2 signals."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from audit_588000_reverse_option_requirements import fourth_wednesday


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RESEARCH = ROOT / "research"
SIGNALS_JSON = RESEARCH / "588000_combo_h2_signals_20261104.json"
RISK_DIR = DATA / "raw_cache" / "risk_indicator_sse"
INTRADAY_CACHE = DATA / "intraday_cache"
MONITOR_CACHE = ROOT / "monitor" / "ifind_cache"
OUT_JSON = RESEARCH / "588000_combo_option_requirements_20261104.json"
OUT_CSV = RESEARCH / "588000_combo_option_requirements_20261104.csv"
OUT_MD = RESEARCH / "588000_combo_option_requirements_20261104.md"


def parse_contract(row) -> dict | None:
    contract_id = str(row["CONTRACT_ID"])
    if not contract_id.startswith("588000") or contract_id[6] not in ("C", "P"):
        return None
    if contract_id[11] != "M":
        return None
    expiry_ym = contract_id[7:11]
    strike_raw = contract_id[12:]
    year, month = 2000 + int(expiry_ym[:2]), int(expiry_ym[2:])
    expiry = fourth_wednesday(year, month)
    return {
        "option_code": str(row["SECURITY_ID"]).zfill(8),
        "contract_id": contract_id,
        "contract_symbol": str(row["CONTRACT_SYMBOL"]),
        "option_type": "call" if contract_id[6] == "C" else "put",
        "expiry": expiry,
        "strike": int(strike_raw) / 1000.0,
        "multiplier": 10000,
    }


def cache_status(day: str, code: str) -> tuple[bool, str]:
    iso = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    intraday = INTRADAY_CACHE / f"{iso}_{code}_1m.csv"
    if intraday.is_file() and intraday.stat().st_size > 64:
        return True, str(intraday.relative_to(ROOT))
    monitor = MONITOR_CACHE / f"{day}_{code}_SH_1m_parsed.json"
    if monitor.is_file() and monitor.stat().st_size > 64:
        return True, str(monitor.relative_to(ROOT))
    return False, ""


def main() -> None:
    payload = json.loads(SIGNALS_JSON.read_text(encoding="utf-8"))
    signals = payload["signals"]
    rows = []
    unparsed = []
    for signal in signals:
        day = signal["day"]
        compact = day.replace("-", "")
        signal_date = pd.Timestamp(day)
        risk = pd.read_csv(RISK_DIR / f"{compact}.csv", dtype=str)
        kcb = risk[risk["CONTRACT_ID"].astype(str).str.startswith("588000")]
        seen = set()
        for _, item in kcb.iterrows():
            contract = parse_contract(item)
            if contract is None:
                unparsed.append({"day": day, "contract_id": item["CONTRACT_ID"]})
                continue
            code = contract["option_code"]
            if code in seen:
                continue
            seen.add(code)
            expiry = pd.Timestamp(contract["expiry"])
            dte = int((expiry - signal_date).days)
            month_offset = (expiry.year - signal_date.year) * 12 + expiry.month - signal_date.month
            if contract["option_type"] != signal["direction"]:
                continue
            if not (10 <= dte <= 35) or month_offset not in (0, 1):
                continue
            cached, source = cache_status(compact, code)
            rows.append(
                {
                    "signal_date": day,
                    "signal_time": signal["at"][11:16],
                    "leg": signal["leg"],
                    "direction": signal["direction"],
                    "spot": signal["spot"],
                    "etf_open": signal["etf_open"],
                    "option_code": code,
                    "contract_id": contract["contract_id"],
                    "contract_symbol": contract["contract_symbol"],
                    "option_type": contract["option_type"],
                    "expiry": contract["expiry"],
                    "strike": contract["strike"],
                    "dte": dte,
                    "month_offset": month_offset,
                    "multiplier": contract["multiplier"],
                    "cached": cached,
                    "cache_source": source,
                    "required_minutes": "09:30-15:00",
                }
            )

    frame = pd.DataFrame(rows)
    if not frame.empty:
        frame = frame.sort_values(
            ["signal_date", "signal_time", "strike", "contract_id"]
        ).reset_index(drop=True)
        frame.to_csv(OUT_CSV, index=False)

    missing = frame[~frame["cached"]] if not frame.empty else frame
    unique_missing = (
        missing[["signal_date", "option_code"]].drop_duplicates().sort_values(["signal_date", "option_code"]).to_dict("records")
        if not missing.empty
        else []
    )
    unique_pairs = (
        frame[["signal_date", "option_code"]].drop_duplicates().to_dict("records")
        if not frame.empty
        else []
    )
    summary = {
        "signal_count": len(signals),
        "candidate_contract_days": len(frame),
        "unique_contract_days": len(unique_pairs),
        "cached_contract_days": int(frame["cached"].sum()) if not frame.empty else 0,
        "missing_contract_days": len(unique_missing),
        "by_signal": (
            frame.groupby(["signal_date", "signal_time"])
            .agg(candidates=("option_code", "size"), cached=("cached", "sum"), strikes=("strike", "nunique"))
            .reset_index()
            .to_dict("records")
            if not frame.empty
            else []
        ),
        "missing_pairs": unique_missing,
        "unparsed_contract_ids": unparsed,
        "candidate_rows": frame.to_dict("records"),
    }
    OUT_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 588000 三信号 2026H2 期权数据需求",
        "",
        f"- 信号数：{len(signals)}",
        f"- 候选合约日：{len(frame)}（去重后 {len(unique_pairs)}）",
        f"- 本地已有：{int(frame['cached'].sum()) if not frame.empty else 0}",
        f"- 待抓取：{len(unique_missing)}",
        "",
        "| 日期 | 时间 | 合约数 | 已有 | 行权价数 |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for row in summary["by_signal"]:
        lines.append(
            f"| {row['signal_date']} | {row['signal_time']} | {row['candidates']} | {row['cached']} | {row['strikes']} |"
        )
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k not in ("candidate_rows", "missing_pairs")}, ensure_ascii=False, indent=2))
    print("missing_pairs", len(unique_missing), flush=True)


if __name__ == "__main__":
    main()
