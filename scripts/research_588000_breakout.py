"""Offline tests for the 588000 breakout baseline. No signal generation or orders in QMT."""

from dataclasses import asdict, dataclass, replace
import json

import pandas as pd

import backtest_588000_combo as combo
import research_588000_regime as regime


DEST = combo.DEST / "breakout"
BASE = regime.Filter("三信号突破版", wave="price")


@dataclass(frozen=True)
class Variant:
    name: str
    put: str = ""
    add: float = 0
    early: float = 0


def prepare(sessions, features):
    history, _, _ = combo.source.daily_inputs()
    close = history.set_index("trade_date").etf_close
    moves = close.pct_change(5)
    simple_rsi = 100 * close.diff().clip(lower=0).rolling(14).sum() / close.diff().abs().rolling(14).sum()
    tags = {}
    for key, event in features.items():
        ref = event["ref"]
        assert ref < event["day"] and event["previous"] == close.loc[ref]
        tags[key] = dict(**event, move5=float(moves.loc[ref]),
                         bias=event["previous"] / event["ma20"] - 1, rsi=float(simple_rsi.loc[ref]))
    context = []
    average = close.rolling(20).mean()
    for session in sessions:
        ref = session.daily.daily_ref_date
        if not average.diff(5).loc[ref] < 0:
            continue
        bar = session.day15.iloc[0]
        assert bar.name.strftime("%H:%M") == "09:45"
        if bar.close / close.loc[ref] - 1 > -.005:
            continue
        context.append(dict(day=session.day, previous5=moves.loc[ref], bias=close.loc[ref]/average.loc[ref]-1,
                            volume=bar.progress,
                            forward=close.loc[session.day] / bar.close - 1))
    return tags, context, close


def reject_put(mode, row):
    if row["direction"] != "put" or not mode:
        return False
    falling = row["move5"]
    thin = row["volume"] < 1
    return {
        "five": falling <= -.05,
        "six": falling <= -.06,
        "seven": falling <= -.07,
        "bias": row["bias"] <= -.05,
        "rsi": row["rsi"] < 30,
        "double": falling <= -.05 and row["bias"] <= -.05,
        "thin": thin,
        "weak": thin or (falling <= -.05 and row["bias"] <= -.05),
        "opening": row["leg"] == combo.OPEN,
        "mild": row["volume"] < 1.2 or (falling <= -.04 and row["bias"] <= -.04),
        "severe": row["volume"] < .8 or (falling <= -.06 and row["bias"] <= -.06),
        "low": row["breakout"] <= 0,
    }[mode]


def replay(config, sessions, contracts, tags, **options):
    dropped, skip_wave = [], []
    for key, row in tags.items():
        if regime.accept(BASE, row):
            if reject_put(config.put, row):
                dropped.append(key)
        elif row["leg"] == combo.SWING:
            if not config.early or row["volume"] < config.early:
                skip_wave.append(row["day"])
        else:
            dropped.append(key)
    allowed = [replace(session, signals=[signal for signal in session.signals
                        if (session.day, signal.leg, signal.at.strftime("%H:%M")) not in dropped])
               if session.signals else session for session in sessions]
    case = combo.Case(config.name, skip_swing=tuple(skip_wave), fast_add=config.add, **options)
    result = combo.run(case, allowed, contracts)
    result.update(metrics=regime.measures(result), dropped=dropped, skip_wave=skip_wave)
    return result


def variants():
    return [Variant("突破基线"), Variant("五日跌5%", "five"), Variant("五日跌6%", "six"),
            Variant("五日跌7%", "seven"), Variant("负乖离5%", "bias"), Variant("简单RSI低于30", "rsi"),
            Variant("双重超跌", "double"), Variant("量比不足1", "thin"), Variant("超跌或缩量", "weak"),
            Variant("停用早盘Put", "opening"), Variant("扩大过滤范围", "mild"), Variant("缩小过滤范围", "severe"),
            Variant("未破20日低点", "low"),
            *[Variant(f"加仓{pct}%", add=pct) for pct in (20, 30, 40, 50, 60)],
            *[Variant(f"提前{level:g}倍", early=level) for level in (1.75, 2, 2.25, 2.5)],
            Variant("加仓及提前", add=20, early=2), Variant("超跌或缩量及提前", "weak", early=2),
            Variant("三项叠加", "weak", 20, 2)]


def experiments(sessions, contracts, tags):
    dates = tuple(item.day for item in sessions if "2024-09-26" <= item.day <= "2024-10-08")
    scenarios = {"标准": {}, "每边多1%": dict(extra=100), "每边多2.5%": dict(extra=250),
                 "每边多1%且每分钟50张": dict(extra=100, cap=50),
                 "2025年起重置": dict(start="2025-01-01"), "去掉九月底行情": dict(omit=dates)}
    shortlist = ("突破基线", "加仓20%", "加仓30%", "加仓50%", "提前2倍", "超跌或缩量", "三项叠加", "超跌或缩量及提前")
    results = {}
    for label, settings in scenarios.items():
        group = {}
        for variant in variants():
            if label == "标准" or variant.name in shortlist:
                group[variant.name] = replay(variant, sessions, contracts, tags, **settings)
        results[label] = group
        print(label, [(name, result["metrics"]["ret"], result["metrics"]["dd"])
                     for name, result in group.items()], flush=True)
    return results


def audit(results):
    control = json.loads((regime.DEST / "replay.json").read_text(encoding="utf-8"))
    reference = control["results"]["全样本"]["波段突破"]
    for key in ("trades", "decisions", "curve"):
        assert results["标准"]["突破基线"][key] == reference[key]
    for group in results.values():
        for result in group.values():
            trades = result["trades"]
            assert sum(item["pnl"] for item in trades) + combo.CAPITAL == result["curve"][-1]["equity"]
            peak, worst = combo.CAPITAL, 0
            for point in result["curve"]:
                peak = max(peak, point["equity"])
                worst = max(worst, 100 * (1 - point["equity"]/peak))
            assert abs(worst - result["summary"]["daily"]["pct"]) < 1e-6
            parents = set()
            for trade in trades:
                assert trade["cost"] <= trade["budget"]
                assert sum(order["qty"] for order in trade["fills"][1:]) == trade["qty"]
                if trade["fund"] != "add":
                    continue
                assert trade["budget"] <= 25000 and trade["parent"] not in parents
                parents.add(trade["parent"])
                parent = next(item for item in trades if item["day"] == trade["parent"])
                assert parent["fund"] == "main" and parent["leg"] == combo.SWING
                assert parent["entry"] < trade["entry"] <= parent["exit"]
                if trade["leg"] == combo.FAST:
                    log = next(item for item in result["decisions"] if item.get("entry") == trade["entry"])
                    assert log["mark_time"] < log["time"] < trade["entry"]
                    assert trade["day"] == trade["exit"][:10] and trade["direction"] == "call"
                    assert trade["old_pct"] >= 20 and trade["old_pct"] == log["old_pct"]


def put_details(baseline, tags, close):
    details = []
    for trade in baseline["trades"]:
        if trade["direction"] != "put":
            continue
        log = next(item for item in baseline["decisions"] if item.get("entry") == trade["entry"])
        tag = tags[trade["day"], trade["leg"], log["time"][11:]]
        details.append(dict(day=trade["day"], time=log["time"][11:], leg=combo.LABEL[trade["leg"]],
                            move5=tag["move5"], bias=tag["bias"], ratio=tag["volume"],
                            spot=tag["spot"], forward=close.loc[trade["day"]]/tag["spot"]-1,
                            pnl=trade["pnl"], filtered=reject_put("weak", tag)))
    return details


def report(results, puts, context):
    full = results["标准"]
    lines = ["# 三信号突破版 V1.0 的三项验证", "",
             "2023-06-05 至 2026-06-30。主仓上限 5 万元，加仓独立上限 2.5 万元，合计 7.5 万元。"
             "各自亏损后按余额缩仓，盈利留存。原始选约、止损、长假、到期前退出和高位过滤不变。", "",
             "## 结论", "",
             "保留原基线用于比较。仅把 Put 过滤和极端放量提前入场放入并行模拟。"
             "强 15 分钟加仓的实际样本集中在同一轮波段，暂时无法确认优势。", "",
             "## 基线全部 Put 交易", "",
             "前五日涨跌及 MA20 乖离均截至前一交易日。量比为信号时 ETF 累计成交量与过去 20 个交易日同期均量之比。"
             "后续涨跌指从信号到收盘的 ETF 变动，只用于诊断。期权可能提前退出。", "",
             "|日期|时间|信号|前五日涨跌|昨收对MA20|量比|后续涨跌|净损益（元）|候选过滤|",
             "|---|---|---|---:|---:|---:|---:|---:|---|"]
    for row in puts:
        flag = "跳过" if row["filtered"] else "保留"
        lines.append(f"|{row['day']}|{row['time']}|{row['leg']}|{row['move5']:.3%}|{row['bias']:.2%}|"
                     f"{row['ratio']:.2f}|{row['forward']:+.2%}|{row['pnl']:+,.0f}|{flag}|")
    frame = pd.DataFrame(context)
    lines.extend(["", "双重超跌指前五日跌幅至少 5% 且昨收低于 MA20 至少 5%。缩量指量比低于 1。"
                  "两者有一项成立就跳过 Put，Call 不受影响。扩大范围使用 4%、4%、1.2，缩小范围使用 6%、6%、0.8。"
                  "简单 RSI 使用过去 14 日上涨额合计除以涨跌额绝对值合计再乘 100。", "",
                  "### 更广泛的 ETF 背景检查", "",
                  "选取昨日日线 MA20 低于五个交易日前、09:45 较昨收跌至少 0.5% 的所有交易日。"
                  "统计从 09:45 到收盘的 588000 走势，不要求触发期权信号。该检查只描述现象，不代表期权胜率。", "",
                  "|条件|天数|收盘反弹天数|平均涨跌|中位数|", "|---|---:|---:|---:|---:|"])
    for name, condition in (("五日跌幅至少 5%", frame.previous5 <= -.05),
                            ("五日跌幅不足 5%", frame.previous5 > -.05),
                            ("双重超跌", (frame.previous5 <= -.05) & (frame.bias <= -.05))):
        sample = frame.loc[condition, "forward"]
        lines.append(f"|{name}|{len(sample)}|{(sample > 0).sum()}|{sample.mean():+.2%}|{sample.median():+.2%}|")
    lines.extend(["", "## 强 15 分钟浮盈加仓", "",
                  "只有仍持有波段主仓、尚未加仓、无待执行退出、主仓最近成交不超过 5 分钟时，"
                  "按信号前最后可见成交价扣除估算卖出成本，计算剩余合约相对含费买价的浮盈。"
                  "同向强 15 分钟信号满足门槛后，下一分钟尝试买入，沿用日内止盈止损，当天退出。"
                  "每轮与原波段加仓共用一次额度，先成交者占用。", "",
                  "|浮盈门槛|实际加仓|主仓浮盈|张数|含费买入（元）|净损益（元）|", "|---|---|---:|---:|---:|---:|"])
    for name, output in full.items():
        if not name.startswith("加仓") or not name.endswith("%"):
            continue
        for trade in output["trades"]:
            if trade["leg"] == combo.FAST and trade["fund"] == "add":
                lines.append(f"|{name}|{trade['entry']}|{trade['old_pct']:.2f}%|{trade['qty']}|"
                             f"{trade['cost']:,.0f}|{trade['pnl']:+,.0f}|")
    lines.extend(["", "## 极端放量提前入场", "",
                  "原波段信号出现、昨收低于 MA60、14:55 仍未突破前 20 日高点时，"
                  "允许量比达到门槛的信号按原规则交易。该定义只识别弱势下的量能异常，无法确认真正底部。", "",
                  "2 倍门槛下，2024-09-26 量比 2.36，先开主仓，次日转为加仓。"
                  "2025-06-25 量比 2.17，新增一笔波段。其他正常突破全部保留。", "",
                  "## 所有标准情景", "",
                  "三项叠加使用超跌或缩量过滤、20% 浮盈加仓、2 倍放量提前入场。"
                  "最大连亏按开仓顺序统计。成交存疑为至少一次买卖数量高于该分钟历史成交量的交易数。", "",
                  "|方案|盈利/总笔数|净利润（元）|累计收益|日终回撤|分钟回撤|最长连亏|成交存疑|",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"])
    for result in full.values():
        row = result["metrics"]
        lines.append(f"|{row['name']}|{row['wins']}/{row['count']}|{row['pnl']:,.0f}|{row['ret']:.2f}%|"
                     f"{row['dd']:.2f}%|{row['minute']:.2f}%|{row['streak']}|{row['excess']}|")
    lines.extend(["", "## 压力测试", "",
                  "每格为累计收益、最大日终回撤、最大分钟回撤。剔除行情只禁止 2024-09-26 至 10-08 开仓。"
                  "重置指从 2025 年开始重新投入 7.5 万元。每分钟 50 张只用于压力测试。", ""])
    names = ["突破基线", "提前2倍", "超跌或缩量及提前", "三项叠加"]
    lines.extend(["|条件|" + "|".join(names) + "|", "|---|" + "---:|"*len(names)])
    for label, group in results.items():
        cells = []
        for name in names:
            row = group[name]["metrics"]
            cells.append(f"{row['ret']:.2f}% / {row['dd']:.2f}% / {row['minute']:.2f}%")
        lines.append(f"|{label}|" + "|".join(cells) + "|")
    lines.extend(["", "## 可信度", "",
                  "过滤规则参考了已知亏损，只有两笔早盘 Put 和两次提前入场实际改变候选版的开仓日。"
                  "2025 年起重置后，Put 过滤没有新增贡献。2025 年 6 月 25 日那笔的卖出 49 张高于对应分钟成交量 12 张。"
                  "所有结果均为历史分钟模拟，无法验证排队、盘口冲击或分钟内极值。", ""])
    return "\n".join(lines)


def save(results, tags, context, close):
    audit(results)
    puts = put_details(results["标准"]["突破基线"], tags, close)
    payload = dict(results=results, puts=puts, context=context, features=list(tags.values()),
                   variants=[asdict(variant) for variant in variants()])
    DEST.mkdir(exist_ok=True, parents=True)
    (DEST / "replay.json").write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                                default=lambda value: value.item()), encoding="utf-8")
    (DEST / "review.md").write_text(report(results, puts, context), encoding="utf-8")


if __name__ == "__main__":
    sessions, contracts, _ = combo.source.inputs()
    tags, context, close = prepare(sessions, regime.features_for(sessions))
    save(experiments(sessions, contracts, tags), tags, context, close)
