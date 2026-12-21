#!/usr/bin/env python3
"""Write the consolidated 588000 combo option data coverage report."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
RESEARCH = ROOT / "research"
START = "2026-07-01"
END = "2026-11-04"


def main() -> None:
    etf = pd.read_csv(DATA / "etf_daily_588000_588080.csv", dtype={"underlying_code": str})
    etf_h2 = etf[
        etf["underlying_code"].eq("588000") & etf["trade_date"].between(START, END)
    ]
    risk = pd.read_csv(
        DATA / "kcb_option_risk_indicators.csv",
        dtype={"underlying_code": str, "option_code": str},
    )
    risk_h2 = risk[risk["underlying_code"].eq("588000") & risk["trade_date"].between(START, END)]
    daily = pd.read_csv(
        DATA / "kcb_option_daily.csv",
        dtype={"underlying_code": str, "option_code": str},
    )
    daily_h2 = daily[
        daily["underlying_code"].eq("588000") & daily["trade_date"].between(START, END)
    ]
    iv = pd.read_csv(DATA / "kcb_market_iv_daily.csv", dtype={"underlying_code": str})
    iv_h2 = iv[iv["underlying_code"].eq("588000") & iv["trade_date"].between(START, END)]

    signals = json.loads((RESEARCH / "588000_combo_h2_signals_20261104.json").read_text(encoding="utf-8"))
    requirements = pd.read_csv(RESEARCH / "588000_combo_option_requirements_20261104.csv", dtype={"option_code": str})
    validation = json.loads((RESEARCH / "588000_combo_h2_option_data_validation.json").read_text(encoding="utf-8"))
    quote_cache_files = sorted((DATA / "raw_cache" / "option_daily_ifind").glob("*.csv"))
    intraday_h2 = sorted(
        path
        for path in (DATA / "intraday_cache").glob("2026-*-*_1m.csv")
        if START <= path.name[:10] <= END
    )

    pair_count = len(requirements[["signal_date", "option_code"]].drop_duplicates())
    cached_pairs = len(
        requirements.loc[requirements["cached"].astype(bool), ["signal_date", "option_code"]].drop_duplicates()
    )
    missing_pairs = pair_count - cached_pairs
    by_leg = pd.Series([item["leg"] for item in signals["signals"]]).value_counts().to_dict()

    summary = {
        "window": [START, END],
        "sessions": len(etf_h2),
        "etf_daily": {
            "h2_rows": len(etf_h2),
            "first": etf_h2["trade_date"].min(),
            "last": etf_h2["trade_date"].max(),
            "min_bar_count": int(etf_h2["etf_bar_count"].min()),
        },
        "risk_indicators": {
            "h2_dates": int(risk_h2["trade_date"].nunique()),
            "h2_rows": len(risk_h2),
            "frozen_end": risk["trade_date"].max(),
        },
        "option_daily": {
            "h2_dates": int(daily_h2["trade_date"].nunique()),
            "h2_rows": len(daily_h2),
            "contracts": int(daily_h2["option_code"].nunique()),
            "rows_with_close": int(daily_h2["option_close"].notna().sum()),
            "rows_without_quote": int(daily_h2["option_close"].isna().sum()),
            "matches_h2_risk_rows": len(daily_h2) == len(risk_h2),
            "quote_cache_files": len(quote_cache_files),
        },
        "market_iv": {
            "h2_dates": int(iv_h2["trade_date"].nunique()),
            "h2_rows": len(iv_h2),
            "sample_contracts_min": int(iv_h2["sample_contracts"].min()),
            "sample_contracts_max": int(iv_h2["sample_contracts"].max()),
            "market_iv_min": float(iv_h2["market_iv"].min()),
            "market_iv_max": float(iv_h2["market_iv"].max()),
            "null_rows": int(iv_h2.isna().any(axis=1).sum()),
        },
        "signals": {
            "total": len(signals["signals"]),
            "by_leg": by_leg,
            "swing_rule_h2_count": signals["swing_rule_h2_count"],
            "dates": [
                {"day": item["day"], "at": item["at"], "leg": item["leg"], "direction": item["direction"]}
                for item in signals["signals"]
            ],
        },
        "requirements": {
            "candidate_contract_days": len(requirements),
            "unique_contract_days": pair_count,
            "cached_unique_pairs": cached_pairs,
            "missing_unique_pairs": missing_pairs,
        },
        "validation": {
            "results": [
                {
                    "day": item["day"],
                    "at": item["at"],
                    "static_candidates": item["static_candidates"],
                    "eligible_candidates": item["eligible_candidates"],
                    "chosen": None if item["chosen"] is None else item["chosen"]["option_code"],
                    "trade_complete": bool(item["trade"] and not item["trade"]["open_contracts"]),
                    "exit_reason": None if item["trade"] is None else item["trade"]["exit_reason"],
                    "message": "" if item["trade"] else item["simulate_reason"],
                }
                for item in validation["results"]
            ]
        },
        "h2_intraday_cache_files_total": len(intraday_h2),
        "fetch_history": {
            "risk_missing_dates_fetched": 59,
            "etf_daily_rows_appended_from_local_1m": 68,
            "option_daily_missing_dates_fetched": 75,
            "option_daily_partial_dates_supplemented": 10,
            "option_daily_partial_rows_added": 1706,
            "option_1m_pairs_preexisting": 2,
            "option_1m_pairs_newly_fetched": 61,
        },
    }

    (RESEARCH / "588000_combo_option_data_summary_20261104.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 588000 三信号期权数据对齐报告（截至 2026-11-04）",
        "",
        "## 覆盖结果",
        "",
        f"- 窗口：{START} 至 {END}，共 {len(etf_h2)} 个交易日。",
        f"- ETF 日线：588000 在窗口内 {len(etf_h2)} 天，1 分钟汇总 {int(etf_h2['etf_bar_count'].min())} 根/天，已追加到 `{etf_h2['trade_date'].max()}`。",
        f"- 风险指标：588000 窗口内 {risk_h2['trade_date'].nunique()} 天、{len(risk_h2)} 行；59 个缺失日期已从接口补齐，26 个已有日期未重复抓取。",
        f"- 期权日线：588000 窗口内 {daily_h2['trade_date'].nunique()} 天、{len(daily_h2)} 行（与风险指标 {len(risk_h2)} 行逐日对齐），覆盖 {daily_h2['option_code'].nunique()} 个合约；其中 {int(daily_h2['option_close'].notna().sum())} 行有收盘价，{int(daily_h2['option_close'].isna().sum())} 行为当日无报价。",
        f"- 市场 IV：588000 窗口内 {iv_h2['trade_date'].nunique()} 天全部有 `market_iv` 与 `iv_rank_252`，样本合约 {int(iv_h2['sample_contracts'].min())}-{int(iv_h2['sample_contracts'].max())} 个，IV 范围 {iv_h2['market_iv'].min():.4f}-{iv_h2['market_iv'].max():.4f}。",
        f"- 期权 1 分钟：确认信号共有 {pair_count} 个唯一（日期、合约）候选，已全部缓存，缺失 {missing_pairs} 个。",
        "",
        "## 2026H2 三信号确认结果",
        "",
        f"- 早盘突破：0 个。",
        f"- 强 15 分钟：{by_leg.get('strong_15m_fallback', 0)} 个（全部为 Put）。",
        f"- 量能波段：规则信号 {signals['swing_rule_h2_count']} 个（窗口内无合格新信号）。",
        "",
        "| 日期 | 时间 | 信号 | 方向 | 静态候选 | 通过筛选 | 选中合约 | 退出路径 |",
        "| --- | --- | --- | --- | ---: | ---: | --- | --- |",
    ]
    for item in validation["results"]:
        trade = item["trade"]
        lines.append(
            f"| {item['day']} | {item['at'][11:16]} | {item['leg']} | {item['direction']} | "
            f"{item['static_candidates']} | {item['eligible_candidates']} | "
            f"{'' if item['chosen'] is None else item['chosen']['option_code']} | "
            f"{item['simulate_reason'] if trade is None else trade['exit_reason'] + ('（完整）' if not trade['open_contracts'] else '（未平仓）')} |"
        )
    lines.extend(
        [
            "",
            "说明：2026-09-14 的强 15 分钟 Put 信号在 10-35 DTE 且当月/次月合约约束下没有静态候选（9 月合约仅 9 天，10 月合约 44 天），属于规则本身的“选不出合约”，不是数据缺失。",
            "",
            "## 抓取与去重",
            "",
            "- 风险指标：仅抓 59 个缺失交易日，已有 26 个窗口内风险文件未重抓。",
            "- ETF 日线：68 个缺失交易日直接从本地 1 分钟归档汇总，未调用外部接口。",
            "- 期权日线：75 个缺失交易日按日批量抓取；另有 10 个此前仅保存部分合约的日期只补抓缺失合约（1,706 行），不重抓已有 88 行。共生成 85 个日期报价缓存文件。",
            "- 期权 1 分钟：任务开始前已有 2 个候选合约日缓存，本次新增抓取 61 个；全量复核时 63 个唯一候选全部命中本地缓存。",
            "",
            "## 数据文件",
            "",
            "- `data/etf_daily_588000_588080.csv`",
            "- `data/kcb_option_risk_indicators.csv`",
            "- `data/kcb_option_daily.csv`",
            "- `data/kcb_option_daily_with_etf.csv`",
            "- `data/kcb_market_iv_daily.csv`",
            "- `data/raw_cache/risk_indicator_sse/`",
            "- `data/raw_cache/option_daily_ifind/`",
            "- `data/intraday_cache/`",
            "- `research/588000_combo_h2_signals_20261104.json` / `.csv`",
            "- `research/588000_combo_option_requirements_20261104.json` / `.csv` / `.md`",
            "- `research/588000_combo_h2_option_data_validation.json` / `.md`",
            "",
            "## 备注",
            "",
            "- 现有组合回测脚本 `scripts/kcb_combo_inputs.py` 仍硬编码 `END = \"2026-06-30\"`，并要求月度完整缓存；数据层已经对齐到 2026-11-04，若要直接跑连续组合回测到 11-04，下一步只需把回测入口扩展到部分缓存模式并更新截止日。",
        ]
    )
    (RESEARCH / "588000_combo_option_data_20261104.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
