"""Export selected research results and verify the published archive without market data."""

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "docs" / "588000_20261219"
SOURCE = ROOT / "research"
SIGNALS = "588000_etf21202_signals_rule.csv"
SCENARIOS = "回测快照.json"
LABELS = {"volume_swing": "量能波段", "strong_15m_fallback": "强15分钟", "opening_primary": "早盘突破"}
VERSIONS = ("量能波段", "原组合", "V1.0", "V1.1")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def export():
    combo = SOURCE / "588000_three_signals"
    runs = read(combo / "replay.json")["results"]
    research = read(combo / "breakout" / "replay.json")
    scenarios = research["results"]
    main = scenarios["标准"]
    selected = [runs[1], runs[0], main["突破基线"], main["超跌或缩量及提前"]]
    archive = {name: {key: result[key] for key in ("summary", "trades", "decisions")}
               for name, result in zip(VERSIONS, selected)}
    archive["压力与对照"] = {label: {name: result["metrics"] for name, result in group.items()}
                            for label, group in scenarios.items()}
    archive["规则"] = research["variants"]
    regime = read(combo / "regime" / "replay.json")
    archive["环境过滤研究"] = {name: item["metrics"] for name, item in regime["results"]["全样本"].items()}
    assert regime["results"]["全样本"]["波段突破"]["trades"] == main["突破基线"]["trades"]
    archive["V1.1"]["跳过的日内信号"] = main["超跌或缩量及提前"]["dropped"]
    DEST.mkdir(parents=True, exist_ok=True)
    (DEST / SCENARIOS).write_text(json.dumps(archive, ensure_ascii=False, indent=2, allow_nan=False)
                                  + "\n", encoding="utf-8")
    (DEST / SIGNALS).write_text((SOURCE / SIGNALS).read_text(encoding="utf-8-sig"), encoding="utf-8-sig")
    with (DEST / "增强版逐笔交易.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["开仓", "平仓", "信号", "方向", "仓位", "合约", "到期日", "张数", "含费成本元",
                         "净损益元", "退出原因", "是否有买卖超过对应分钟成交量"])
        for trade in archive["V1.1"]["trades"]:
            writer.writerow([trade["entry"], trade["exit"], LABELS[trade["leg"]], trade["direction"],
                             "加仓" if trade["fund"] == "add" else "主仓", trade["code"], trade["expiry"],
                             trade["qty"], int(trade["cost"]), int(trade["pnl"]), trade["reason"],
                             "是" if any(fill["excess"] for fill in trade["fills"]) else "否"])


def verify():
    archive = read(DEST / SCENARIOS)
    with (DEST / SIGNALS).open(encoding="utf-8-sig") as handle:
        signals = list(csv.DictReader(handle))
    assert len({row["signal_date"] for row in signals}) == len(signals) == 19
    assert sum(int(row["entry_qualified"]) for row in signals) == 16
    assert sum(map(len, archive["压力与对照"].values())) == 65
    assert len(archive["环境过滤研究"]) == 33
    for version, expected in zip(VERSIONS, (255188, 308783, 352492, 405406)):
        trades = archive[version]["trades"]
        summary = archive[version]["summary"]
        days = {row["time"][:10].replace("-", "") for row in archive[version]["decisions"]
                if row["leg"] == "volume_swing"}
        assert days == {row["signal_date"] for row in signals}
        for trade in trades:
            fills = trade["fills"]
            assert fills[0]["qty"] == sum(row["qty"] for row in fills[1:]) == trade["qty"]
            assert trade["cost"] <= trade["budget"] <= (50000 if trade["fund"] == "main" else 25000)
            net = sum((round(row["price"] * 10000) * (1 if row["side"] == "sell" else -1) - 2)
                      * row["qty"] for row in fills)
            assert net == trade["pnl"]
        assert len(trades) == summary["count"]
        assert sum(item["pnl"] > 0 for item in trades) == summary["wins"]
        assert sum(item["pnl"] for item in trades) == summary["pnl"] == expected
        assert summary["end"] == 75000 + expected and abs(summary["ret"] - expected/750) < 1e-8
        print(version, len(trades), expected, f"{summary['ret']:.2f}%")
    with (DEST / "增强版逐笔交易.csv").open(encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 21 and sum(row["是否有买卖超过对应分钟成交量"] == "是" for row in rows) == 5
    annual, legs = Counter(), Counter()
    for row, trade in zip(rows, archive["V1.1"]["trades"]):
        assert row["开仓"] == trade["entry"] and int(row["净损益元"]) == trade["pnl"]
        annual[row["开仓"][:4]] += int(row["净损益元"])
        legs[row["信号"]] += int(row["净损益元"])
    assert annual == {"2024": 131142, "2025": 146944, "2026": 127320}
    assert legs == {"早盘突破": 37910, "强15分钟": 106717, "量能波段": 260779}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true", help="Rebuild from local replay files")
    if parser.parse_args().export:
        export()
    verify()
