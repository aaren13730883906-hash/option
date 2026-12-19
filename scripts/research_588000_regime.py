"""Causal environment gates for the existing 588000 three-signal account."""

from dataclasses import dataclass, replace
from itertools import groupby
import json

import pandas as pd

import backtest_588000_combo as combo


DEST = combo.DEST / "regime"
SOURCE = combo.source
WAVE = combo.SWING


def daily_features(history):
    frame = history.set_index("trade_date").sort_index()
    close = frame.etf_close
    features = pd.DataFrame(dict(previous=close, high20=frame.etf_high.rolling(20).max(),
                                 low20=frame.etf_low.rolling(20).min()))
    for window in (10, 15, 25, 30):
        features[f"high{window}"] = frame.etf_high.rolling(window).max()
    for window in (5, 10, 20, 60):
        average = close.rolling(window).mean()
        features[f"ma{window}"] = average
        features[f"slope{window}"] = average.pct_change(5, fill_method=None)
    short = features[["ma5", "ma10", "ma20"]]
    features["width"] = (short.max(axis=1) - short.min(axis=1)) / close
    features["efficiency"] = close.diff(20).abs() / close.diff().abs().rolling(20).sum()
    return features


def features_for(sessions):
    history, _, _ = SOURCE.daily_inputs()
    daily = daily_features(history)
    needed = {}
    days = daily.index.strftime("%Y-%m-%d").tolist()
    for session in sessions:
        signals = [(signal.leg, signal.at.strftime("%H:%M"), signal.spot, signal.direction)
                   for signal in session.signals]
        if session.day in combo.swing.SIGNALS:
            event = combo.swing.SIGNALS[session.day]["signal"]
            signals.append((WAVE, "14:55", event["close_1455"], "call"))
        if signals:
            needed[session.day] = signals
    cache = {}
    rows = {}
    for day, signals in needed.items():
        index = days.index(day)
        reference = days[index - 1]
        assert index >= 20 and reference < day
        session = next(item for item in sessions if item.day == day)
        assert reference == session.daily.daily_ref_date
        values = daily.loc[reference].to_dict()
        assert abs(values["previous"] - session.daily.daily_ref_close) < 1e-9
        assert all(pd.notna(value) for value in values.values()), day
        sample = days[index-20:index+1]
        for date in sample:
            if date in cache:
                continue
            raw = SOURCE.intraday.opening.load_etf_1m(SOURCE.ROOT, date, "588000").set_index("time")
            assert raw.index.is_unique and raw.index.is_monotonic_increasing
            volume = SOURCE.market.volume_shares(raw.volume, raw.amount, raw.close)
            assert volume.notna().all(), date
            cache[date] = (raw.close, volume.cumsum())
        for leg, clock, spot, direction in signals:
            assert cache[day][0].at[clock] == spot
            volumes = [float(cache[date][1].at[clock]) for date in sample]
            ratio = volumes[-1] / (sum(volumes[:-1]) / 20)
            distance = (spot / values["high20"] - 1 if direction == "call"
                        else 1 - spot / values["low20"])
            key = (day, leg, clock)
            assert key not in rows
            rows[key] = dict(day=day, leg=leg, clock=clock, direction=direction, ref=reference,
                             spot=spot, volume=ratio, breakout=distance, **values)
    return rows


@dataclass(frozen=True)
class Filter:
    name: str
    intraday: str = "ma"
    wave: str = "all"
    ratio: float = 1.5
    distance: float = 0.0
    window: int = 20


def accept(rule, row):
    call = row["direction"] == "call"
    above = row["previous"] >= row["ma60"]
    aligned = (row["ma5"] > row["ma10"] > row["ma20"] > row["ma60"] if call else
               row["ma5"] < row["ma10"] < row["ma20"] < row["ma60"])
    rising = row["slope20"] > 0 if call else row["slope20"] < 0
    trend = (not call or above) and rising
    volume = row["volume"] >= rule.ratio
    price = row["breakout"] > rule.distance
    if row["leg"] != WAVE:
        return dict(all=True, ma=trend, ma_volume=trend and volume, ma60=not call or above, slope=rising,
                    aligned=aligned, wide=row["width"] >= .015, efficient=row["efficiency"] >= .20,
                    volume=volume, price=price)[rule.intraday]
    if rule.wave == "all":
        return True
    if rule.wave == "aligned":
        return aligned
    if above:
        return True
    price = row["spot"] > row[f"high{rule.window}"] * (1 + rule.distance)
    return dict(strict=False, volume=volume, price=price, either=volume or price,
                both=volume and price, efficient=row["efficiency"] >= .20,
                wide=row["width"] >= .015)[rule.wave]


def replay(rule, sessions, contracts, features, **settings):
    rejected = {key for key, row in features.items() if not accept(rule, row)}
    skipped = tuple(sorted(day for day, leg, _ in rejected if leg == WAVE))
    filtered = [replace(session, signals=[signal for signal in session.signals
                         if (session.day, signal.leg, signal.at.strftime("%H:%M")) not in rejected])
                if session.signals else session for session in sessions]
    result = combo.run(combo.Case(rule.name, skip_swing=skipped, **settings), filtered, contracts)
    result["rejected"] = sorted(rejected)
    return result


def scenarios():
    return [
        Filter("原组合", "all"), Filter("日内双均线"),
        Filter("日内仅MA60", "ma60"), Filter("日内仅MA20方向", "slope"),
        Filter("日内均线排列", "aligned"), Filter("日内均线间距", "wide"),
        Filter("日内趋势效率", "efficient"), Filter("日内放量", "volume"),
        Filter("日内突破", "price"), Filter("波段严格MA60", wave="strict"),
        Filter("波段均线排列", wave="aligned"), Filter("波段均线间距", wave="wide"),
        Filter("波段趋势效率", wave="efficient"), Filter("波段放量", wave="volume"),
        Filter("波段突破", wave="price"), Filter("波段放量或突破", wave="either"),
        Filter("波段放量且突破", wave="both"),
    ]


def measures(output):
    stats = output["summary"]
    trades = output["trades"]
    streaks = [list(group) for losing, group in groupby(trades, lambda trade: trade["pnl"] < 0) if losing]
    worst = max(streaks, key=len, default=[])
    annual = {str(year): sum(trade["pnl"] for trade in trades if trade["day"].startswith(str(year)))
              for year in range(2023, 2027)}
    suspect = [trade for trade in trades if any(fill["excess"] for fill in trade["fills"])]
    assert sum(annual.values()) == stats["pnl"]
    return dict(name=stats["name"], count=stats["count"], wins=stats["wins"],
                pnl=stats["pnl"], ret=round(stats["ret"], 2), dd=round(stats["daily"]["pct"], 2),
                minute=round(stats["minute"]["pct"], 2), streak=len(worst),
                losses=sum(row["pnl"] for row in worst), excess=len(suspect),
                exposed=sum(row["pnl"] for row in suspect), **annual)


def expanded():
    return scenarios() + [
        Filter("日内双均线叠加放量", "ma_volume"),
        Filter("日内和波段均需放量", "ma_volume", "volume"),
        Filter("单独波段放量", "all", "volume"),
        Filter("波段突破超1%", wave="price", distance=.01),
        Filter("波段突破超2%", wave="price", distance=.02),
        *[Filter(f"波段量比{ratio:.2f}", wave="volume", ratio=ratio)
          for ratio in (1.25, 1.40, 1.60, 1.75, 2., 2.25, 2.50)],
        *[Filter(f"波段突破{window}日", wave="price", window=window)
          for window in (10, 15, 25, 30)],
    ]


def experiments(sessions, contracts, features):
    rules = expanded()
    selection = [rule for rule in rules if rule.name in
                 ("原组合", "日内双均线", "波段放量", "波段突破", "波段量比2.00", "日内和波段均需放量")]
    skip = tuple(item.day for item in sessions if "2024-09-26" <= item.day <= "2024-10-08")
    settings = {"全样本": {}, "2025年起独立重置": dict(start="2025-01-01"),
                "每边多1%": dict(extra=100), "每边多2.5%": dict(extra=250),
                "每边多1%且每分钟50张": dict(extra=100, cap=50),
                "剔除2024年9月26日至10月8日开仓": dict(omit=skip)}
    results = {}
    for label, params in settings.items():
        outputs = {}
        for rule in rules if label == "全样本" else selection:
            result = replay(rule, sessions, contracts, features, **params)
            result["metrics"] = measures(result)
            outputs[rule.name] = result
        results[label] = outputs
        print(label, [(name, row["metrics"]["ret"], row["metrics"]["dd"], row["metrics"]["streak"])
                      for name, row in outputs.items()], flush=True)
    full = results["全样本"]
    assert full["原组合"]["metrics"]["pnl"] == 308783
    assert full["日内双均线"]["metrics"]["ret"] == 465.41
    return results


def report(features, results):
    full = results["全样本"]
    lines = [
        "# 588000 三信号组合的市场环境过滤研究", "",
        "2023-06-05 至 2026-06-30，共 743 个交易日。以 75,000 元为分母。主仓最多 50,000 元，独立加仓最多 25,000 元。"
        "各自亏损后按可用余额缩仓，盈利留存，主仓不重复开，原波段浮盈达 20% 才可能加仓一次。"
        "沿用长假前禁开、高位过滤和到期前 3 个交易日退出。强 15 分钟仍只开主仓。", "",
        "## 两种候选方案", "",
        "两者都保留日内双均线条件。认购要求昨收不低于 MA60，且 MA20 高于五个交易日前。认沽只要求 MA20 下降。"
        "波段昨收不低于 MA60 时沿用原规则，低于时在 14:55 检查以下两种条件之一，两套方案独立回放。", "",
        "- 放量方案要求当日累计成交量达到前 20 个交易日同一时刻平均累计成交量的 1.5 倍。",
        "- 突破方案要求信号价严格超过此前 20 个交易日最高价，不含当日。", "",
        "2024 年 9 月 26 日放量而未突破。突破方案等到 27 日才开主仓，原来的加仓随之取消。"
        "两者都错过 2025 年 2 月 5 日波段，随后 2 月 21 日可开强 15 分钟主仓。"
        "下表的净利已按新持仓及现金路径逐笔重算。", "",
        "## 全样本比较", "",
        "日内单项测试只增加表列限制。以“波段”开头的测试均先加日内双均线。"
        "波段均线排列要求完整多头排列，其他波段条件仅用于昨收低于 MA60 时。单独波段放量保留原日内策略。"
        "日内和波段均需放量保留日内双均线，波段仍仅限制弱势日。", "",
        "均线排列使用 5、10、20、60 日简单均线，间距为 5、10、20 日均线极差除以昨收，要求至少 1.5%。"
        "趋势效率为 20 日净变动绝对值除以每日变动绝对值之和，要求至少 0.20。"
        "日内突破按方向突破前 20 日最高或最低价。均线和趋势效率均截至上一交易日。", "",
        "|方案|盈利笔数/总笔数|累计收益|日终回撤|分钟回撤|最长连亏|该段净损益（元）|2024|2025|2026上半年|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for result in full.values():
        row = result["metrics"]
        lines.append(f"|{row['name']}|{row['wins']}/{row['count']}|{row['ret']:.2f}%|{row['dd']:.2f}%|"
                     f"{row['minute']:.2f}%|{row['streak']}|{row['losses']:,.0f}|{row['2024']:,.0f}|"
                     f"{row['2025']:,.0f}|{row['2026']:,.0f}|")
    lines.extend(["", "年份按入场年归属净损益，单位为元，2023 年无成交。连亏按开仓顺序统计。", "",
                  "## 成交压力与时间区间", "",
                  "每格为累计收益 / 最大日终回撤。独立重置使用新的 7.5 万本金，保留指标预热。"
                  "剔除区间只禁止该区间新开仓。每分钟 50 张仅作压力测试。", ""])
    names = list(results["2025年起独立重置"])
    lines.extend(["|场景|" + "|".join(names) + "|", "|---|" + "---:|" * len(names)])
    for label, outputs in results.items():
        cells = [f"{outputs[name]['metrics']['ret']:.2f}% / {outputs[name]['metrics']['dd']:.2f}%" for name in names]
        lines.append(f"|{label}|" + "|".join(cells) + "|")
    lines.extend(["", "## 波段 19 个原始信号", "",
                  "成交列显示实际净损益。空白包括环境、持仓、高位、假期和到期等限制，原因见同目录 replay.json。", "",
                  "|日期|昨收|MA60|14:55价格|同期量比|前20日高|突破幅度|原组合|放量方案|突破方案|",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for row in features.values():
        if row["leg"] != WAVE:
            continue
        cells = []
        for name in ("原组合", "波段放量", "波段突破"):
            trade = next((item for item in full[name]["trades"] if item["day"] == row["day"]
                          and item["leg"] == WAVE), None)
            role = "加" if trade and trade["fund"] == "add" else "主"
            cells.append(f"{role} {trade['pnl']:+,.0f}" if trade else "—")
        lines.append(f"|{row['day']}|{row['previous']:.3f}|{row['ma60']:.4f}|{row['spot']:.3f}|"
                     f"{row['volume']:.3f}|{row['high20']:.3f}|{row['breakout']:+.2%}|" + "|".join(cells) + "|")
    lines.extend(["", "## 逐笔对照", "", "星号表示至少一笔买卖数量超过该分钟历史成交量，需另用盘口验证。", "",
                  "|日期|信号|方向|原组合净损益|日内双均线|波段放量|波段突破|", "|---|---|---|---:|---:|---:|---:|"])
    books = [{(trade["day"], trade["leg"], trade["direction"]): trade for trade in full[name]["trades"]}
             for name in ("原组合", "日内双均线", "波段放量", "波段突破")]
    for key in sorted(set().union(*books)):
        day, leg, direction = key
        cells = []
        for book in books:
            trade = book.get(key)
            suspect = trade and any(fill["excess"] for fill in trade["fills"])
            cells.append(f"{trade['pnl']:+,.0f}" + ("＊" if suspect else "") if trade else "—")
        lines.append(f"|{day}|{combo.LABEL[leg]}|{direction}|" + "|".join(cells) + "|")
    lines.extend(["", "## 如何解读", "",
                  "两种方案均降低了历史最大回撤，但在 2025 年起等本金重跑时收益均低于原组合。"
                  "样本、阈值和区间都经过观察，不属于盲测。分钟数据无法确定盘口深度、成交顺序和实际滑点。"
                  "回撤按日终或分钟收盘估算，不代表最大盘中损失。各版本只供模拟验证。", ""])
    return "\n".join(lines)


def save(features, results):
    assert len(features) == 62
    DEST.mkdir(parents=True, exist_ok=True)
    payload = dict(features=list(features.values()), rules=[vars(rule) for rule in expanded()], results=results)
    (DEST / "replay.json").write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False,
                                                default=lambda value: value.item()), encoding="utf-8")
    (DEST / "review.md").write_text(report(features, results), encoding="utf-8")


if __name__ == "__main__":
    sessions, contracts, _ = SOURCE.inputs()
    features = features_for(sessions)
    save(features, experiments(sessions, contracts, features))
