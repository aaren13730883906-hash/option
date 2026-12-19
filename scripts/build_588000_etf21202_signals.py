#!/usr/bin/env python3
"""Enumerate all 588000 rule-trigger points under the archived 212.02% ETF baseline."""

from __future__ import annotations

import ast
import bisect
import csv
import json
import math
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "research"

ETF_REPO = Path(r"D:\mt5策略\ETF策略\.codex_worktrees\qmt-live-18941-repo")
EXP_ROOT = ETF_REPO / "backtests" / "experiments"
FROZEN_DIR = EXP_ROOT / "20261112_execution_gap_causal_v1"
BASELINE_DIR = (
    ETF_REPO
    / "backtests"
    / "baselines"
    / "etf_21202_shared_20200102_20261104"
)
HISTORICAL_COMMIT = "4df186e"
HISTORICAL_PATH = "strategies/qmt_etf_28840_1_5_13_cash_dividend.py"

SYMBOL = "588000.SH"
SYMBOL_NAME = "华夏上证科创板50ETF"
BENCHMARK = "000300.SH"
OPTION_LISTING_DATE = "20230605"
OUTPUT_START = "20230605"
OUTPUT_END = "20261104"

PARAMS = {
    "br": 0.01,
    "bvr": 1.5,
    "bmr": 1.5,
    "botr": 0.02,
    "botvr": 2.0,
    "cdr": 1.2,
    "sl": 0.05,
    "rv": 2.2,
    "cv": 1.5,
    "thr": 2.0,
    "gm": 1.5,
    "rp": 0.02,
    "rpk": 0.05,
    "rsm": 3.0,
    "mor": 0.02,
}
REASON_NAMES = {
    "a": "volume_breakout",
    "b": "bottom_volume_reversal",
    "c": "continuous_volume_rally",
}
R242_LOOKBACK = 45
R242_LIMIT = 0.10
R288_LOOKBACK = 40
R288_LIMIT = 0.40


def load_historical_source() -> tuple[str, str]:
    cmd = [
        "git.exe",
        "-c",
        f"safe.directory={ETF_REPO.as_posix()}",
        "-C",
        str(ETF_REPO),
        "show",
        f"{HISTORICAL_COMMIT}:{HISTORICAL_PATH}",
    ]
    raw = subprocess.check_output(cmd)
    try:
        source = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        source = raw.decode("gbk")
    return source, cmd[-1]


def load_rule_functions(source: str) -> dict:
    tree = ast.parse(source)
    wanted = {"_ratio", "_avg", "_float", "_sig", "_trend", "_bottom_signal"}
    nodes = []
    seen = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in wanted:
            continue
        if node.name in seen:
            continue
        names = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name)
        }
        if any(name.startswith("_diag") for name in names):
            continue
        nodes.append(node)
        seen.add(node.name)
    found = {node.name for node in nodes}
    missing = wanted - found
    if missing:
        raise RuntimeError(f"missing historical functions: {sorted(missing)}")
    namespace = {"g": SimpleNamespace(k=dict(PARAMS)), "math": math}
    module = ast.Module(body=nodes, type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), "<historical_etf21202_rules>", "exec"), namespace)
    return namespace


def regime_from_closes(closes: list[float], avg_func) -> str:
    if len(closes) < 80:
        return ""
    ma20 = avg_func(closes[-20:])
    ma60 = avg_func(closes[-60:])
    old60 = avg_func(closes[-80:-20])
    if closes[-1] > ma60 and ma20 > ma60 and ma60 > old60:
        return "bull"
    if closes[-1] < ma60 and ma20 < ma60:
        return "bear"
    return "choppy"


def readable_reason(raw_reason: str) -> str:
    return "+".join(REASON_NAMES.get(token, token) for token in raw_reason.split("+") if token)


def available_for_cache_row(row: dict, stamp: str) -> bool:
    value = str(row.get("available_at", "") or "")
    digits = "".join(ch for ch in value if ch.isdigit())
    return not digits or digits[:14] <= stamp


def build_day_record(
    view,
    rules: dict,
    day: str,
    regime: str,
    next_day: str,
    baseline_buys: set[str],
) -> dict:
    ratio = rules["_ratio"]
    avg_func = rules["_avg"]

    decision_stamp = day + "145600"
    prior_raw = view._history_raw(SYMBOL, day, 179, decision_stamp)
    prior_adjusted = view._adjust_rows(prior_raw, SYMBOL, decision_stamp)
    today_bar = view._today(SYMBOL, day, "14:55:00")
    bars = prior_adjusted + [today_bar]
    bars_31 = bars[-31:]

    details = {}
    signal = rules["_sig"](bars_31, regime, details)
    trend_ok = bool(rules["_trend"](bars_31)) if len(bars_31) >= 20 else False

    closes = [float(row["close"]) for row in bars_31]
    volumes = [float(row["volume"]) for row in bars_31]
    ret = ratio(closes[-1], closes[-2]) - 1.0
    vr = ratio(volumes[-1], volumes[-2])
    vm = ratio(volumes[-1], avg_func(volumes[-6:-1]))
    ma5 = avg_func(closes[-5:])
    ma10 = avg_func(closes[-10:])
    ma20 = avg_func(closes[-20:])

    raw_reason = details.get("raw_reason", "")
    official_reason = signal[1]
    branches = [token for token in raw_reason.split("+") if token]
    pure_a = branches == ["a"]
    pure_a_applied = bool(details.get("pure_a_applies", 0))
    pure_a_threshold = float(details.get("pure_a_threshold", 0.0))
    pure_a_cancelled = bool(pure_a and raw_reason and not signal[0])
    sig_pass = bool(signal[0])
    rule_signal = bool(sig_pass and trend_ok)

    return {
        "signal_date": day,
        "signal_time": "14:55",
        "next_trade_date": next_day,
        "etf_symbol": SYMBOL,
        "etf_name": SYMBOL_NAME,
        "regime": regime,
        "raw_reason": raw_reason,
        "reason": readable_reason(raw_reason),
        "official_reason": readable_reason(official_reason),
        "branch_a": int("a" in branches),
        "branch_b": int("b" in branches),
        "branch_c": int("c" in branches),
        "pure_a_applied": int(pure_a_applied),
        "pure_a_threshold": round(pure_a_threshold, 6),
        "pure_a_cancelled": int(pure_a_cancelled),
        "sig_pass": int(sig_pass),
        "trend_pass": int(trend_ok),
        "rule_signal": int(rule_signal),
        "ret_1455": round(ret, 8),
        "vr_prev": round(vr, 6),
        "vm_prev5": round(vm, 6),
        "close_1455": round(float(closes[-1]), 6),
        "volume_1455": round(float(volumes[-1]), 2),
        "ma5": round(ma5, 6),
        "ma10": round(ma10, 6),
        "ma20": round(ma20, 6),
        "score": round(float(signal[2]), 8) if signal[0] else 0.0,
        "baseline_bought_588000": int(day in baseline_buys),
    }


def build_bottom_record(view, rules: dict, cache: dict, day: str, regime: str) -> dict | None:
    decision_stamp = day + "145600"
    prior_raw = view._history_raw(SYMBOL, day, 90, decision_stamp)
    if len(prior_raw) < 90:
        return None
    prior_adjusted = view._adjust_rows(prior_raw, SYMBOL, decision_stamp)

    factor, volume_factor = view._factors(SYMBOL, day, decision_stamp)
    raw_rows = cache["by_date"].get(day, {}).get(SYMBOL, [])
    session_rows = []
    for raw in raw_rows:
        time_text = str(raw.get("time", ""))
        if time_text < "09:35:00" or time_text > "14:55:00":
            continue
        if not available_for_cache_row(raw, decision_stamp):
            continue
        row = dict(raw)
        for field in ("open", "high", "low", "close"):
            row[field] = float(row[field]) * factor
        row["volume"] = float(row["volume"]) * volume_factor
        row["amount"] = float(row.get("amount", 0.0))
        if row["volume"] > 0:
            session_rows.append(row)
    if not session_rows:
        return None

    today_bar = {
        "date": day,
        "open": session_rows[0]["open"],
        "close": session_rows[-1]["close"],
        "high": max(row["high"] for row in session_rows),
        "low": min(row["low"] for row in session_rows),
        "volume": sum(row["volume"] for row in session_rows),
        "amount": sum(row["amount"] for row in session_rows),
    }
    bars = prior_adjusted[-90:] + [today_bar]
    result = rules["_bottom_signal"](SYMBOL, bars)
    if not result:
        return None

    closes = [float(row["close"]) for row in bars]
    volumes = [float(row["volume"]) for row in bars]
    vma20 = rules["_avg"](volumes[-21:-1])
    ma20 = rules["_avg"](closes[-21:-1])
    return {
        "signal_date": day,
        "signal_time": "14:55",
        "etf_symbol": SYMBOL,
        "etf_name": SYMBOL_NAME,
        "regime": regime,
        "bottom_eligible_bear": int(regime == "bear"),
        "close_1455": round(float(today_bar["close"]), 6),
        "open_1455": round(float(today_bar["open"]), 6),
        "high_1455": round(float(today_bar["high"]), 6),
        "low_1455": round(float(today_bar["low"]), 6),
        "volume_1455": round(float(today_bar["volume"]), 2),
        "day_ret": round(float(result.get("day_ret", 0.0)), 8),
        "vol_ratio_ma20": round(float(result.get("vol_ratio", 0.0)), 6),
        "close_pos": round(float(result.get("close_pos", 0.5)), 6),
        "close_vs_ma20": round(float(today_bar["close"] / ma20 - 1.0), 8) if ma20 > 0 else 0.0,
        "vma20": round(float(vma20), 2),
        "score": round(float(result.get("sc", 0.0)), 8),
    }


def annotate_entry_filters(
    records: list[dict],
    bench_dates: list[str],
    factor_between,
) -> None:
    rule_signal_dates = {
        row["signal_date"]: row for row in records if row["rule_signal"] and row["signal_date"]
    }
    date_to_close = {row["signal_date"]: float(row["close_1455"]) for row in records}

    def anchor_for(day: str, lookback: int, limit: float, regime_condition) -> tuple[str, float, float, str]:
        idx = bisect.bisect_left(bench_dates, day)
        prior_days = bench_dates[max(0, idx - lookback):idx]
        anchor_day = ""
        anchor_price = 0.0
        for candidate in prior_days:
            row = rule_signal_dates.get(candidate)
            if row is None or not regime_condition(row):
                continue
            anchor_day = candidate
            raw_close = date_to_close[candidate]
            price_factor = factor_between(SYMBOL, candidate, day + "145600")
            anchor_price = raw_close * price_factor
            break
        if not anchor_day or anchor_price <= 0:
            return "", 0.0, 0.0, "pass"
        return anchor_day, anchor_price, 0.0, "anchor_found"

    for row in records:
        if not row["rule_signal"]:
            row["r242_r288_status"] = "not_signal"
            row["anchor_date"] = ""
            row["anchor_price_adj"] = 0.0
            row["anchor_gain"] = 0.0
            row["entry_qualified"] = 0
            continue

        day = row["signal_date"]
        regime = row["regime"]
        current_price = float(row["close_1455"])
        if regime in ("bear", "choppy"):
            anchor_day, anchor_price, _, status = anchor_for(
                day, R242_LOOKBACK, R242_LIMIT, lambda item: True
            )
            gain = current_price / anchor_price - 1.0 if anchor_price > 0 else 0.0
            if anchor_price > 0 and gain > R242_LIMIT + 1e-12:
                status = "high_signal_skip"
            else:
                status = "pass"
        elif regime == "bull" and row["raw_reason"] == "a":
            anchor_day, anchor_price, _, status = anchor_for(
                day, R288_LOOKBACK, R288_LIMIT, lambda item: True
            )
            gain = current_price / anchor_price - 1.0 if anchor_price > 0 else 0.0
            if anchor_price > 0 and gain > R288_LIMIT + 1e-12:
                status = "bull_high_volume_skip"
            else:
                status = "pass"
        else:
            anchor_day, anchor_price, gain, status = "", 0.0, 0.0, "not_applicable"

        row["r242_r288_status"] = status
        row["anchor_date"] = anchor_day
        row["anchor_price_adj"] = round(anchor_price, 6)
        row["anchor_gain"] = round(gain, 8)
        row["entry_qualified"] = int(row["rule_signal"] and status in ("pass", "not_applicable"))


def write_csv(path: Path, rows: list[dict], fieldnames: list[str] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else []
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row.get(key, "") for key in fieldnames})


def main() -> None:
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(FROZEN_DIR))
    import warmup_inputs

    inventory = json.loads((FROZEN_DIR / "warmup_source_inventory.json").read_text(encoding="utf-8"))
    print("Loading archived frozen inputs...", flush=True)
    cache, bench, pool, meta, actions, info = warmup_inputs.load(inventory["source_path"])
    view = warmup_inputs.I.A.ASignalView(dict(cache, dates=info["history_dates"]), actions)

    source, _ = load_historical_source()
    rules = load_rule_functions(source)
    avg_func = rules["_avg"]

    bench_rows = sorted(bench, key=lambda item: item["date"])
    bench_dates = [row["date"] for row in bench_rows]
    bench_closes = [float(row["close"]) for row in bench_rows]
    bench_index = {day: idx for idx, day in enumerate(bench_dates)}

    baseline_trades_path = BASELINE_DIR / "trades.csv"
    with baseline_trades_path.open(encoding="utf-8-sig", newline="") as handle:
        baseline_rows = list(csv.DictReader(handle))
    baseline_buys = {
        row["date"]
        for row in baseline_rows
        if row["symbol"] == SYMBOL and row["side"] == "BUY"
    }

    trading_dates = [day for day in info["dates"] if OUTPUT_START <= day <= OUTPUT_END]
    next_day_map = {
        day: (trading_dates[idx + 1] if idx + 1 < len(trading_dates) else "")
        for idx, day in enumerate(trading_dates)
    }

    all_records: list[dict] = []
    bottom_records: list[dict] = []
    errors = []
    days_checked = 0

    print(f"Scanning {len(trading_dates)} trading days ({OUTPUT_START}..{OUTPUT_END})...", flush=True)
    for idx, day in enumerate(trading_dates, 1):
        try:
            b_idx = bench_index.get(day)
            if b_idx is None:
                raise ValueError(f"benchmark date missing: {day}")
            regime_closes = bench_closes[max(0, b_idx + 1 - 90):b_idx + 1]
            regime = regime_from_closes(regime_closes, avg_func)
            record = build_day_record(
                view, rules, day, regime, next_day_map[day], baseline_buys
            )
            if record["raw_reason"]:
                all_records.append(record)
            days_checked += 1
            try:
                bottom = build_bottom_record(view, rules, cache, day, regime)
                if bottom:
                    bottom_records.append(bottom)
            except Exception as exc:
                errors.append({"signal_date": day, "stage": "bottom", "error": repr(exc)})
        except Exception as exc:
            errors.append({"signal_date": day, "stage": "main", "error": repr(exc)})
        if idx % 200 == 0 or idx == len(trading_dates):
            print(f"  {idx}/{len(trading_dates)} through {day}", flush=True)

    annotate_entry_filters(all_records, bench_dates, view.factor_between)

    for row in all_records:
        if row["raw_reason"] and not row["rule_signal"]:
            row["r242_r288_status"] = (
                "pure_a_cancelled" if row["pure_a_cancelled"]
                else "trend_failed" if row["sig_pass"] and not row["trend_pass"]
                else "not_signal"
            )
            row["entry_qualified"] = 0

    all_records.sort(key=lambda item: item["signal_date"])
    bottom_records.sort(key=lambda item: item["signal_date"])

    rule_records = [row for row in all_records if row["rule_signal"]]
    qualified_records = [row for row in all_records if row["entry_qualified"]]

    write_csv(RESEARCH / "588000_etf21202_signals_all.csv", all_records)
    write_csv(RESEARCH / "588000_etf21202_signals_rule.csv", rule_records)
    write_csv(RESEARCH / "588000_etf21202_signals_qualified.csv", qualified_records)
    write_csv(RESEARCH / "588000_etf21202_bottom_signals.csv", bottom_records)

    baseline_buys_in_period = {
        day for day in baseline_buys if OUTPUT_START <= day <= OUTPUT_END
    }
    baseline_buys_outside_period = sorted(baseline_buys - baseline_buys_in_period)
    baseline_buy_signals = {
        row["signal_date"]: row for row in rule_records
    }
    missing_baseline = sorted(day for day in baseline_buys_in_period if day not in baseline_buy_signals)
    non_qualified_baseline = sorted(
        day for day in baseline_buys_in_period
        if day in baseline_buy_signals and not baseline_buy_signals[day]["entry_qualified"]
    )

    reason_counts = Counter(row["reason"] for row in all_records)
    rule_reason_counts = Counter(row["reason"] for row in rule_records)
    qualified_reason_counts = Counter(row["reason"] for row in qualified_records)
    regime_counts = Counter(row["regime"] for row in rule_records)
    qualified_regime_counts = Counter(row["regime"] for row in qualified_records)
    year_counts = Counter(row["signal_date"][:4] for row in rule_records)
    qualified_year_counts = Counter(row["signal_date"][:4] for row in qualified_records)
    filter_counts = Counter(row["r242_r288_status"] for row in rule_records)

    summary = {
        "baseline": str(BASELINE_DIR),
        "historical_source": f"{HISTORICAL_COMMIT}:{HISTORICAL_PATH}",
        "etf_symbol": SYMBOL,
        "option_listing_date": OPTION_LISTING_DATE,
        "output_start": OUTPUT_START,
        "output_end": OUTPUT_END,
        "params": PARAMS,
        "trading_days_checked": days_checked,
        "errors": errors,
        "counts": {
            "all_raw_trigger_days": len(all_records),
            "rule_signal_days": len(rule_records),
            "entry_qualified_days": len(qualified_records),
            "bottom_signal_days": len(bottom_records),
            "bottom_eligible_bear_days": sum(row["bottom_eligible_bear"] for row in bottom_records),
        },
        "all_reason_counts": dict(reason_counts),
        "rule_reason_counts": dict(rule_reason_counts),
        "qualified_reason_counts": dict(qualified_reason_counts),
        "rule_regime_counts": dict(regime_counts),
        "qualified_regime_counts": dict(qualified_regime_counts),
        "rule_year_counts": dict(sorted(year_counts.items())),
        "qualified_year_counts": dict(sorted(qualified_year_counts.items())),
        "entry_filter_counts": dict(filter_counts),
        "baseline_588000_buys": sorted(baseline_buys),
        "baseline_588000_buys_in_period": sorted(baseline_buys_in_period),
        "baseline_588000_buys_outside_period": baseline_buys_outside_period,
        "baseline_buys_in_period_missing_from_rule_signals": missing_baseline,
        "baseline_buys_in_period_not_entry_qualified": non_qualified_baseline,
        "outputs": {
            "all": str(RESEARCH / "588000_etf21202_signals_all.csv"),
            "rule": str(RESEARCH / "588000_etf21202_signals_rule.csv"),
            "qualified": str(RESEARCH / "588000_etf21202_signals_qualified.csv"),
            "bottom": str(RESEARCH / "588000_etf21202_bottom_signals.csv"),
        },
    }
    (RESEARCH / "588000_etf21202_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines = [
        "# 588000 在 ETF 212.02% 基线规则下的全部信号点",
        "",
        f"- 标的：{SYMBOL}（{SYMBOL_NAME}）",
        f"- 期权上市日：2023-06-05；输出区间：{OUTPUT_START} ~ {OUTPUT_END}",
        f"- 检查交易日：{days_checked}，数据异常：{len(errors)}",
        f"- 原始分支命中日：{len(all_records)}",
        f"- 通过纯a状态门槛+趋势过滤的规则信号日：{len(rule_records)}",
        f"- 再通过R242/R288入场过滤的合格信号日：{len(qualified_records)}",
        f"- 抄底仓独立信号日：{len(bottom_records)}，其中熊市可执行：{summary['counts']['bottom_eligible_bear_days']}",
        "",
        "## 规则信号按年份",
        "",
        "| 年份 | 规则信号 | 合格信号 |",
        "|---|---:|---:|",
    ]
    for year in sorted(set(year_counts) | set(qualified_year_counts)):
        lines.append(f"| {year} | {year_counts.get(year, 0)} | {qualified_year_counts.get(year, 0)} |")
    lines += [
        "",
        "## 规则信号按分支",
        "",
        "| 分支 | 规则信号 | 合格信号 |",
        "|---|---:|---:|",
    ]
    for reason, count in rule_reason_counts.most_common():
        lines.append(f"| {reason} | {count} | {qualified_reason_counts.get(reason, 0)} |")
    lines += [
        "",
        "## 规则信号按市场状态",
        "",
        "| 市场状态 | 规则信号 | 合格信号 |",
        "|---|---:|---:|",
    ]
    for regime in ("bull", "choppy", "bear"):
        lines.append(
            f"| {regime} | {regime_counts.get(regime, 0)} | {qualified_regime_counts.get(regime, 0)} |"
        )
    lines += [
        "",
        "## 校验",
        "",
        f"- 基线实际买入588000的日期数：{len(baseline_buys)}（其中区间内 {len(baseline_buys_in_period)}，区间外 {len(baseline_buys_outside_period)}）",
        f"- 区间内未出现在规则信号中的基线买入日：{missing_baseline}",
        f"- 区间内出现但未通过R242/R288的基线买入日：{non_qualified_baseline}",
        "",
        "说明：主策略信号以 `raw_reason` 任一分支命中为全量表；`rule_signal` 已包含纯a状态门槛与趋势过滤；`entry_qualified` 再排除R242/R288高位跳过。抄底仓单独输出。",
    ]
    (RESEARCH / "588000_etf21202_summary.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )

    print(json.dumps(summary["counts"], ensure_ascii=False), flush=True)
    print("baseline_buys_in_period", sorted(baseline_buys_in_period), flush=True)
    print("missing_baseline", missing_baseline, flush=True)
    print("not_entry_qualified", non_qualified_baseline, flush=True)
    if errors:
        print("errors", errors[:10], flush=True)


if __name__ == "__main__":
    main()
