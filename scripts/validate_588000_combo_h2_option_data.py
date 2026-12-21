#!/usr/bin/env python3
"""Validate that H2 combo signals select contracts and exit cleanly."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pandas as pd

import backtest_kcb_1759_asof as intraday
import kcb_asof_market as market
import kcb_combo_inputs as combo
import kcb_combo_intraday as execution
from audit_588000_reverse_option_requirements import fourth_wednesday


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RESEARCH = ROOT / "research"
SIGNALS_JSON = RESEARCH / "588000_combo_h2_signals_20261104.json"
REQUIREMENTS = RESEARCH / "588000_combo_option_requirements_20261104.csv"
RISK_DIR = DATA / "raw_cache" / "risk_indicator_sse"
INTRADAY_CACHE = DATA / "intraday_cache"
OUT_JSON = RESEARCH / "588000_combo_h2_option_data_validation.json"
OUT_MD = RESEARCH / "588000_combo_h2_option_data_validation.md"


def parse_contracts(day: str) -> dict[str, market.Contract]:
    compact = day.replace("-", "")
    risk = pd.read_csv(RISK_DIR / f"{compact}.csv", dtype=str)
    contracts = {}
    for row in risk.itertuples(index=False):
        contract_id = str(row.CONTRACT_ID)
        if not contract_id.startswith("588000") or contract_id[6] not in ("C", "P") or contract_id[11] != "M":
            continue
        expiry_ym, strike_raw = contract_id[7:11], contract_id[12:]
        expiry = pd.Timestamp(
            fourth_wednesday(2000 + int(expiry_ym[:2]), int(expiry_ym[2:]))
        )
        code = str(row.SECURITY_ID).zfill(8)
        contracts[code] = market.Contract(
            code=code,
            expiry=expiry,
            strike=int(strike_raw) / 1000.0,
            direction="call" if contract_id[6] == "C" else "put",
            multiplier=10000,
            name=str(row.CONTRACT_SYMBOL),
        )
    return contracts


def load_tape(day: str, code: str) -> pd.DataFrame:
    path = INTRADAY_CACHE / f"{day}_{code}_1m.csv"
    if not path.is_file() or path.stat().st_size <= 64:
        raise FileNotFoundError(path)
    return market.minute_rows(pd.read_csv(path), end_labelled=True)


def make_signal(row: dict) -> intraday.Signal:
    detail = dict(row["detail"])
    detail["window_end"] = pd.Timestamp(row["at"])
    return intraday.Signal(
        at=pd.Timestamp(row["at"]),
        leg=row["leg"],
        direction=row["direction"],
        spot=float(row["spot"]),
        detail=detail,
    )


def main() -> None:
    payload = json.loads(SIGNALS_JSON.read_text(encoding="utf-8"))
    requirements = pd.read_csv(REQUIREMENTS, dtype={"option_code": str})
    requirements["option_code"] = requirements["option_code"].str.zfill(8)

    history, daily, iv = combo.daily_inputs()
    sessions = daily.index.tolist()
    print(f"loading ETF bars for {len(sessions)} sessions", flush=True)
    etfs, opens, bars15 = market.load_etf(combo.ROOT, sessions)

    results = []
    for row in payload["signals"]:
        day = row["day"]
        signal = make_signal(row)
        codes = sorted(
            requirements.loc[requirements["signal_date"].eq(day), "option_code"].astype(str).unique().tolist()
        )
        contracts = parse_contracts(day)
        tapes = {}
        cache_issues = []
        for code in codes:
            try:
                tape = load_tape(day, code)
                if tape.empty:
                    cache_issues.append({"code": code, "issue": "empty_tape"})
                else:
                    tapes[code] = tape
            except Exception as exc:  # noqa: BLE001 - report every cache issue.
                cache_issues.append({"code": code, "issue": str(exc)})

        counts = Counter()
        selected = market.select_candidates(
            tapes,
            contracts,
            signal.at,
            signal.direction,
            signal.leg,
            signal.spot,
            opens[day],
            counts,
        )
        result = {
            "day": day,
            "at": row["at"],
            "leg": row["leg"],
            "direction": row["direction"],
            "static_candidates": len(codes),
            "loaded_tapes": len(tapes),
            "cache_issues": cache_issues,
            "selection_counts": dict(counts),
            "eligible_candidates": len(selected),
            "chosen": None,
            "trade": None,
            "simulate_reason": "",
        }
        if selected:
            top = selected[0]
            result["chosen"] = {
                "option_code": top["option_code"],
                "contract_symbol": top["contract_symbol"],
                "strike": float(top["strike"]),
                "expiry": str(top["expiry"].date()),
                "dte": int(top["dte"]),
                "delta": float(top["delta"]),
                "implied_volatility": float(top["implied_volatility"]),
                "signal_option_price": float(top["signal_option_price"]),
                "volume15": float(top["volume15"]),
                "cum_volume": float(top["cum_volume"]),
                "option_trend_strength": float(top.get("option_trend_strength", 0.0)),
            }
        trade, fills, reason = execution.simulate(
            signal,
            tapes,
            contracts,
            bars15[day],
            daily.loc[day],
            opens[day],
            50000,
        )
        result["simulate_reason"] = reason
        if trade is not None:
            result["trade"] = {
                "option_code": trade["option_code"],
                "entry_time": str(trade["entry_time"]),
                "exit_time": str(trade["exit_time"]),
                "exit_reason": trade["exit_reason"],
                "contracts": int(trade["contracts"]),
                "net_pnl": None if trade["net_pnl"] is None else float(trade["net_pnl"]),
                "open_contracts": int(trade["open_contracts"]),
                "dte": int(trade["dte"]),
                "strike": float(trade["strike"]),
                "fills": [
                    {
                        "time": str(fill["time"]),
                        "side": fill["side"],
                        "qty": int(fill["qty"]),
                        "price": float(fill["price"]),
                        "reason": fill["reason"],
                    }
                    for fill in fills
                ],
            }
        results.append(result)
        print(
            f"{day} {row['at'][11:16]} static={len(codes)} loaded={len(tapes)} "
            f"eligible={len(selected)} "
            + (
                f"chosen={selected[0]['option_code']} trade={'ok' if trade and not trade['open_contracts'] else 'none'} "
                f"reason={trade['exit_reason'] if trade else reason}"
                if selected
                else f"reason={reason}"
            ),
            flush=True,
        )

    swing_rule = pd.read_csv(RESEARCH / "588000_etf21202_signals_rule.csv", dtype={"signal_date": str})
    swing_h2 = swing_rule[swing_rule["signal_date"].between("20260701", "20261104")]
    report = {
        "window": ["2026-07-01", "2026-11-04"],
        "signals": len(payload["signals"]),
        "swing_rule_h2_count": int(len(swing_h2)),
        "results": results,
    }
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = [
        "# 588000 三信号 2026H2 期权数据验证",
        "",
        "- 窗口：2026-07-01 至 2026-11-04",
        f"- 确认信号：{len(payload['signals'])} 个（全部为强15分钟 Put；早盘突破 0 个，量能波段规则信号 {len(swing_h2)} 个）",
        "",
        "| 日期 | 时间 | 静态候选 | 已载入 | 通过筛选 | 选中合约 | 入场 | 退出 | 退出原因 | 状态 |",
        "| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- | --- |",
    ]
    for item in results:
        chosen = item["chosen"]
        trade = item["trade"]
        lines.append(
            "| {day} | {time} | {static} | {loaded} | {eligible} | {code} | {entry} | {exit} | {reason} | {status} |".format(
                day=item["day"],
                time=item["at"][11:16],
                static=item["static_candidates"],
                loaded=item["loaded_tapes"],
                eligible=item["eligible_candidates"],
                code=chosen["option_code"] if chosen else "",
                entry=trade["entry_time"][11:16] if trade else "",
                exit=trade["exit_time"][11:16] if trade else "",
                reason=trade["exit_reason"] if trade else item["simulate_reason"],
                status="完整" if trade and not trade["open_contracts"] else "需检查",
            )
        )
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("wrote", OUT_JSON, OUT_MD, flush=True)


if __name__ == "__main__":
    main()
