"""Read-only audit of the 588000 event study and the later QMT quote sample."""

from collections import Counter
from datetime import date
from html import escape
import json
from statistics import median

import pandas as pd

import replay_588000_option_exits as replay


BOOKS = replay.market.DATA / "book_probe"
DEST = replay.review.DEST
NAME = "588000_execution_audit"


def sample():
    frames = []
    levels = [f"{side}{level}_{field}" for side in ("bid", "ask")
              for level in range(1, 6) for field in ("px", "vol")]
    columns = levels + ["quote_time", "recv_time", "phase", "strike", "underlying_last",
                        "option_type", "dte", "multiplier", "code", "volume", "tick_ok"]
    for file in sorted(BOOKS.glob("*/book_*.csv")):
        book = pd.read_csv(file, usecols=columns)
        if book.empty:
            continue
        distance = (book.underlying_last - book.strike).round(3)
        accepted = (book.option_type.eq("CALL") & book.dte.ge(2) & book.tick_ok.eq(1)
                    & book.phase.eq("continuous_pm") & book.quote_time.str.slice(9, 14).eq("14:56")
                    & distance.gt(0.075) & distance.le(0.125) & book.multiplier.eq(10000)
                    & book.bid1_px.gt(0) & book.ask1_px.gt(book.bid1_px))
        frames.append(book[accepted])
    quotes = pd.concat(frames).sort_values("recv_time").drop_duplicates(["code", "quote_time"])
    observations = []
    for row in quotes.itertuples(index=False):
        mid = (row.ask1_px + row.bid1_px) / 2
        result = dict(day=row.recv_time[:10], time=row.quote_time, code=row.code, dte=int(row.dte),
                      mid=mid, volume=int(row.volume))
        for side in ("ask", "bid"):
            ladder = [(getattr(row, f"{side}{level}_px"), getattr(row, f"{side}{level}_vol"))
                      for level in range(1, 6)]
            ladder = [(price, int(size)) for price, size in ladder if price > 0 and size > 0]
            assert ladder == sorted(ladder, reverse=side == "bid")
            result[side] = sum(size for price, size in ladder)
            if side == "ask":
                limit = mid * (1 + replay.market.SLIP)
                result["ask_limit"] = sum(size for price, size in ladder if price <= limit + 1e-10)
            for budget in (25000, 50000):
                target = int(budget / (mid * 10000 * (1 + replay.market.SLIP) + replay.market.FEE))
                result[f"target{budget}"] = target
                left, amount = target, 0
                for price, size in ladder:
                    executed = min(left, size)
                    left -= executed
                    amount += executed * price
                cost = (amount / target / mid - 1) * (1 if side == "ask" else -1)
                result[f"{side}{budget}"] = round(cost * 10000, 4) if not left else None
        observations.append(result)
    return observations


def book_summary(quotes, budget):
    ask = [item[f"ask{budget}"] for item in quotes if item[f"ask{budget}"] is not None]
    bid = [item[f"bid{budget}"] for item in quotes if item[f"bid{budget}"] is not None]
    targets = [item[f"target{budget}"] for item in quotes]
    return [len(quotes), f"{min(targets)}–{max(targets)}", f"{len(ask)/len(quotes):.1%}",
            f"{len(bid)/len(quotes):.1%}", f"{sum(value<=55 for value in ask)/len(quotes):.1%}",
            f"{sum(item['ask_limit'] >= item[f'target{budget}'] for item in quotes)/len(quotes):.1%}",
            f"{median(ask):.1f}" if ask else "—", f"{median(bid):.1f}" if bid else "—"]


def verify(account, limited):
    funds = {"main": 50000, "add": account["summary"]["capital"] - 50000}
    used = Counter()
    entries = []
    for trade in account["trades"]:
        fund = trade["fund"]
        available = funds[fund] if fund == "main" else min(funds[fund], 25000)
        per_contract = trade["price"] * 10000 * 1.0055 + 2
        target = int(available / per_contract)
        size = trade["qty"]
        assert size == (min(target, trade["volume"] // 10) if limited else target)
        assert abs(per_contract * size - trade["cost"]) < 1e-5
        used[trade["day"], trade["code"], 1456] += size
        funds[fund] -= per_contract * size
        assert funds[fund] >= -1e-6
        proceeds, sold = 0, 0
        for fill in trade["fills"]:
            tick = (fill["day"], trade["code"], fill["minute"])
            used[tick] += fill["qty"]
            assert not limited or used[tick] <= fill["volume"] // 10
            assert (fill["day"], fill["minute"]) > (trade["day"], 1456)
            if fill["decision"] != "预定":
                assert fill["decision"] < f"{fill['day']} {fill['minute']:04d}"
            proceeds += fill["qty"] * max(0, fill["price"] * 10000 * .9945 - 2)
            sold += fill["qty"]
        assert sold == size and abs(proceeds - trade["cost"] - trade["pnl"]) < 1e-5
        funds[fund] += proceeds
        entries.append(dict(day=trade["day"], code=trade["code"], fund=fund, budget=available,
                            target=target, size=size, volume=trade["volume"], cost=trade["cost"],
                            pnl=trade["pnl"], last=trade["fills"][-1]["day"],
                            expiry=trade["expiry"], exit_count=len(trade["fills"]),
                            oversized=sum(fill["qty"] > fill["volume"] for fill in trade["fills"])))
    assert abs(sum(funds.values()) - account["summary"]["end"]) < .0051
    return entries


def sensitivity():
    data = json.loads((DEST / f"{replay.review.NAME}.json").read_text(encoding="utf-8"))
    sessions = replay.market.load_close().index.tolist()
    entries, quotes, trend = replay.load_inputs(data["events"], replay.SLOTS[2], sessions)
    results = []
    for cap in (10, 25, 50, 100, None):
        def scaled(volume):
            return (volume * cap // 100) * 10 if cap else volume
        adjusted = {day: dict(record, volume=scaled(record.get("volume", 0))) for day, record in entries.items()}
        bars = {day: {code: [(minute, price, scaled(volume)) for minute, price, volume in tape]
                      for code, tape in group.items()} for day, group in quotes.items()}
        profiles = []
        for threshold in (None, 20):
            config = replay.Account(single=True, holiday=True, full_cash=True,
                                    volume=cap is not None, add_threshold=threshold)
            run = replay.simulate((adjusted, bars, trend), sessions, replay.FULL, config)
            profiles.append(run["summary"])
        results.append(dict(cap=cap, single=profiles[0], added=profiles[1]))
    return results


def table(headers, rows):
    def cells(values, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(str(value))}</{tag}>" for value in values) + "</tr>"
    return '<div><table>' + cells(headers, "th") + "".join(cells(row, "td") for row in rows) + "</table></div>"


def main():
    original = json.loads((DEST / f"{replay.NAME}.json").read_text(encoding="utf-8"))["full_cash"]
    for variants in original.values():
        for mode, tests in variants.items():
            for account in tests.values():
                verify(account, mode == "volume")
    limited = verify(original["all"]["volume"]["20"], True)
    unlimited = verify(original["all"]["uncapped"]["20"], False)
    quotes = sample()
    assert quotes and max(row["last"] for row in limited) < min(row["day"] for row in quotes)
    cases = sensitivity()
    for index, mode in ((0, "volume"), (-1, "uncapped")):
        for key, label in (("single", "single"), ("20", "added")):
            assert cases[index][label]["end"] == original["all"][mode][key]["summary"]["end"]
    rows = []
    for label, group in [("合计", quotes), ("剩余 2–30 天", [row for row in quotes if row["dte"] <= 30]),
                         ("剩余 31 天以上", [row for row in quotes if row["dte"] > 30])]:
        for budget in (25000, 50000):
            rows.append([label, budget, *book_summary(group, budget)])
    day_rows = []
    for day, code in sorted({(row["day"], row["code"]) for row in quotes}):
        group = sorted([row for row in quotes if row["day"] == day and row["code"] == code],
                       key=lambda row: row["time"])
        first, last = group[0], group[-1]
        assert all(right["volume"] >= left["volume"] for left, right in zip(group, group[1:]))
        day_rows.append([day, code, first["dte"], len(group), first["time"][15:] + "–" + last["time"][15:],
                         last["volume"] - first["volume"], first["target50000"], first["ask"],
                         first["ask_limit"], *book_summary(group, 50000)[2:6]])
    costs = [[f"{item['cap']}%" if item["cap"] else "不限量", *[
        value for scenario in ("single", "added") for value in (
            item[scenario]["count"], f"{item[scenario]['total']:+.2f}%", f"{item[scenario]['drawdown']:.2f}%"
        )], f"{item['added']['pnl']-item['single']['pnl']:,.2f}"] for item in cases]
    volume_rows = {row["day"]: row for row in limited}
    ledger = []
    for trade in unlimited:
        actual = volume_rows.get(trade["day"])
        remaining = (date.fromisoformat(trade["expiry"]) - date.fromisoformat(trade["day"])).days
        ledger.append([trade["day"], trade["code"], remaining, "主仓" if trade["fund"] == "main" else "加仓",
                       trade["volume"], actual["target"] if actual else "—", actual["size"] if actual else 0,
                       f"{actual['cost']/actual['budget']:.1%}" if actual else "跳过",
                       f"{actual['pnl']:+,.2f}" if actual else "—", actual["last"] if actual else "—",
                       trade["size"], f"{trade['oversized']}/{trade['exit_count']}"])
    main_rows = [row for row in limited if row["fund"] == "main"]
    near_count = sum((date.fromisoformat(row["expiry"]) - date.fromisoformat(row["day"])).days <
                     min(item["dte"] for item in quotes) for row in limited)
    text = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>588000 期权成交审计</title>
<style>body{{font:15px/1.7 'Segoe UI','Microsoft YaHei',sans-serif;background:#f2f5f6;color:#19364a;margin:0}}
main{{max-width:1280px;margin:auto;padding:3vw}}section{{background:white;padding:18px;margin:16px 0;border-radius:12px}}
h1,h2{{margin:0}}h2{{font-size:19px}}div{{overflow:auto}}table{{width:100%;border-collapse:collapse;white-space:nowrap;font-size:13px}}
td,th{{padding:9px;text-align:right;border-bottom:1px solid #e1e9ec}}th{{background:#eaf3f4}}td:first-child,th:first-child{{text-align:left}}
tr:hover{{background:#effaf7}}b,a{{color:#006a63}}</style><main><h1>588000 认购期权成交审计</h1>
<p>5 万元单仓与独立 2.5 万元加仓 · 近月实值二档 · 长假前禁开仓 · 全部主信号 · 旧仓剩余收益达到 20% 才加仓 · <a href="{replay.NAME}.html">原回测</a></p>
<section><h2>成交假设对收益的影响</h2><p>参与率同时约束开仓和退出。每档从头滚动资金。主仓收益按 5 万元、组合收益按 7.5 万元计算，最后一列已扣除额外本金。最大回撤使用日终权益。</p>
{table(['参与率','单仓笔数','单仓收益','单仓回撤','组合笔数','组合收益','组合回撤','加仓净增益（元）'], costs)}
<p>10% 情景中，{len(main_rows)} 次主仓有 {sum(row['size'] < row['target'] for row in main_rows)} 次未买足，资金使用率中位数 {median(row['cost']/row['budget'] for row in main_rows):.2%}。不限量情景有 {sum(row['size'] > row['volume'] for row in unlimited)}/{len(unlimited)} 笔入场和 {sum(row['oversized'] for row in unlimited)}/{sum(row['exit_count'] for row in unlimited)} 笔卖出超过当分钟历史成交量。两者均无法证明盘口可成交性。</p></section>
<section><h2>逐笔核对</h2><p>中间各列为 10% 情景，目标张数按该情景当时可用预算计算。最后两列为不限量情景，卖出超量列为超过当分钟量的卖出次数 / 全部卖出次数。两种账户的后续余额不同。</p>
{table(['开仓日','代码','剩余天数','资金','分钟量','目标','模拟张数','预算使用','净盈亏（元）','最后卖出','不限量张数','卖出超量'],ledger)}
<p>2024-09-27 加仓后仍有 11 张跨国庆。2024-10-08 新开的 6 张在次日 09:30 触发止损，09:31 模拟卖出，净亏 57.5%。2025-07-23 和 2026-01-28 两次在到期日才完成卖出。2025-08-12 主仓仅买 2 张，8 月 18 日加仓 29 张。节前禁开仓不保证空仓过节。</p>
<p>主仓用 5 万元起步，随后按主账户余额滚动。加仓独立核算，每次最多 2.5 万元。2025-02-21 未通过高位过滤，在全部信号口径中保留。三笔加仓中两笔盈利，另外一笔亏损，不能据此确定 20% 是最佳门槛。</p>
<p>2025-08-25 买入 53 张，次日一次模拟卖出 53 张。按<a href="https://www.sse.com.cn/lawandrules/sselawsrules2025/option/c/c_20250611_10781546.shtml">上交所限价申报单笔 50 张上限</a>，买卖都需要拆单，原回测仅汇总分钟成交，未逐单验证。</p></section>
<section><h2>另期实测 · 实值二档认购五档深度</h2><p>以下数据采于交易样本结束之后。只衡量当时五档快照覆盖，不作为历史信号日成交凭证。按中间价加 0.55% 和每张 2 元计算目标张数。逐档累计价量并计算加权成交价。55 bp 列要求买足且均价不高于中间价 1.0055 倍，成本中位数仅取该侧足量快照，不含费用。</p>
{table(['剩余期限','预算','快照数','目标张数','卖盘够买','买盘够卖','均价≤55 bp 买足','限价≤55 bp 买足','买入成本 bp','卖出成本 bp'],rows)}
<p>限价列只计入卖价不高于中间价 × 1.0055 的挂单。均价列允许部分成交超过该价位。纯深度列只比较张数，未限制成本。样本实际剩余期限为 28–29 天及 55–62 天。10% 情景中有 {near_count}/{len(limited)} 笔开仓时不足 28 天，不能直接套用这里的覆盖率。</p>
<p>本地 QMT 采样 14:56:00–14:56:59，按合约与报价时间去重。用标的与行权价之差大于 0.075 且不超过 0.125 元近似当时网格实值二档。剔除到期日及前一自然日、无效或倒挂的买卖一档。重复时间附近的快照相关，不能当作独立交易。</p>
<p>逐日对照以 5 万元为预算。区间成交量为同一合约在 14:56 首末有效快照之间的累计成交量差，只覆盖表内秒段。首帧的目标、卖五档总量、限价内数量均以张计，最后四列使用当日所有入选快照。</p>
{table(['日期','合约','剩余天数','快照数','秒段','区间成交量','首帧目标','卖五档','限价内','够买','够卖','均价达标','限价达标'],day_rows)}
<p>未模拟报价撤走、通道延迟、冲击与排队。卖盘和买盘分别检验，同一时点的买盘不能代表未来止损时的出场容量。</p></section>
<section><h2>审计范围</h2><p>核对 24 种组合的买入预算、卖出数量、费用、资金隔离与期末余额。价格触发退出须晚于信号分钟。历史回测按同一根 14:56 分钟线的收盘价和总成交量反推数量与成交，无法在分钟开始时预知。各档参与率均为敏感性分析，没有重建当日盘口。</p></section></main></html>"""
    (DEST / f"{NAME}.html").write_text(text, encoding="utf-8")
    (DEST / f"{NAME}.json").write_text(json.dumps(dict(quotes=quotes, cases=cases, limited=limited,
                                                       unlimited=unlimited), ensure_ascii=False), encoding="utf-8")
    print(rows, day_rows, costs, sep="\n")


if __name__ == "__main__":
    main()
