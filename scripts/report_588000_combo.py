"""Render the offline replay and an out-of-period QMT depth check."""

from html import escape
import json
from math import ceil

import numpy as np
import pandas as pd

from backtest_588000_combo import DEST, LABEL, CAPITAL
from backtest_kcb_option_swing_account import DATA


REASONS = dict(entry="开仓", tp1="第一档止盈", tp2="第二档止盈", eod_1455="尾盘退出",
               hard_stop="硬止损", trailing_stop="追踪止盈", soft_stop_next_open="软止损",
               opening_confirm_fail="09:45 确认失败", no_eligible_contract="没有合格合约",
               missing_entry_print="入场分钟无成交", fill_budget="成交预算不足", signal_budget="信号预算不足")


def table(headers, rows):
    def row(items, tag):
        cells = "".join(f"<{tag}>{escape(str(item))}</{tag}>" for item in items)
        return f"<tr>{cells}</tr>"
    return ('<div class="scroll"><table><thead>' + row(headers.split("|"), "th") + "</thead><tbody>"
            + "".join(row(items, "td") for items in rows) + "</tbody></table></div>")


def depth_check():
    path = DATA / "book_probe/run_20261217_105239_1826b02e/book_20261217.csv"
    if not path.is_file():
        return "<p>未找到 R4 文件，略过独立盘口检查。</p>"
    quotes = pd.read_csv(path)
    quotes = quotes.loc[quotes.recv_time.le("2026-12-17 13:11:30") & quotes.book_valid.eq(1)
                        & quotes.quote_date_ok.eq(1) & quotes.tick_ok.eq(1)
                        & quotes.quote_age_ms.between(0, 5000) & quotes.quote_freeze_s.le(5)
                        & quotes.phase.isin(["continuous_am", "continuous_pm"])]
    valid = quotes.loc[quotes.code.eq("588000.SH"), "sample_seq"]
    options = quotes.loc[quotes.sample_seq.isin(valid) & quotes.dte.eq(6) & quotes.multiplier.eq(10000)]
    options = options.drop_duplicates(["code", "quote_time"])
    rows = []
    for label, code, budget in [("实二认购", "10011515.SHO", 50000), ("实二认购", "10011515.SHO", 25000),
                                ("平值认购", "10011480.SHO", 50000), ("平值认沽", "10011489.SHO", 50000)]:
        sample = options[options.code.eq(code)]
        mid = sample.mid.to_numpy()
        wave = label == "实二认购"
        cost = np.floor(mid * 10500 + 1e-8) if wave else np.ceil((mid + .0003) * 10000 - 1e-8)
        target = (budget // (cost + 2)).astype(int)
        assert len(target) and min(target) > 0
        stats = []
        for side, sign in (("ask", 1), ("bid", -1)):
            prices = sample[[f"{side}{level}_px" for level in range(1, 6)]].to_numpy()
            sizes = sample[[f"{side}{level}_vol" for level in range(1, 6)]].to_numpy()
            sizes = np.where((prices > 0) & (sizes > 0), sizes, 0)
            quantity = np.minimum(np.maximum(target[:, None] - (sizes.cumsum(axis=1) - sizes), 0), sizes)
            full = sizes.sum(axis=1) >= target
            vwap = np.nansum(prices * quantity, axis=1) / target
            passes = full & (sign * (vwap - mid) <= (mid * .0055 if wave else .0003) + 1e-10)
            stats.extend([f"{full.mean():.1%}", f"{passes.mean():.1%}"])
        rows.append([label, code[:8], f"{budget:,}", len(sample), f"{target.min()}–{target.max()}", *stats])
    return table("近月|代码|预算|快照|张数|买足|买足且达标|卖足|卖足且达标", rows)


def chart(results):
    curves = [result["curve"] for result in results[:3]]
    dates = [row["day"] for row in curves[0]]
    scale = ceil(max(row["equity"] for curve in curves for row in curve) / 100000)
    def left(index):
        return 60 + 910 * index / (len(dates)-1)
    def top(value):
        return 270 - 235 * value / (scale * 100000)
    svg = ['<svg viewBox="0 0 1000 320" role="img" aria-label="三个账户的每日权益走势">']
    for step in range(scale+1):
        height = top(step * 100000)
        svg.append(f'<path d="M60 {height}H970" stroke="#d4e0e4"/><text x="4" y="{height+5}">{step*10}万</text>')
    for index in [0, *[idx for idx, date in enumerate(dates) if idx and date[:4] != dates[idx-1][:4]], len(dates)-1]:
        svg.append(f'<text x="{left(index)-31}" y="299">{dates[index][:7]}</text>')
    for index, color in [(2, "#8a94aa"), (1, "#be7221"), (0, "#006d67")]:
        points = " ".join(f"{left(idx):.1f},{top(row['equity']):.2f}" for idx, row in enumerate(curves[index]))
        svg.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.3" points="{points}"/>')
    return "".join(svg) + "</svg>"


def render(data):
    results, coverage = data["results"], data["coverage"]
    base, wave, intraday = results[:3]
    summary, trades = base["summary"], base["trades"]
    risk = summary["daily"]
    recovery = next((row["day"] for row in base["curve"] if row["day"] > risk["end"]
                     and row["equity"] >= risk["peak"]), "期末未恢复")
    comparisons, annual, legs, ledger, fills, skipped, blocked = [], [], [], [], [], [], []
    for result in results:
        stats = result["summary"]
        comparisons.append([stats["name"], stats["count"], stats["wins"], f'{stats["pnl"]:+,.0f}',
                            f'{stats["end"]:,.0f}', f'{stats["ret"]:+.2f}%', f'{stats["daily"]["pct"]:.2f}%',
                            f'{stats["minute"]["pct"]:.2f}%'])
    start = CAPITAL
    for year in sorted({row["day"][:4] for row in coverage}):
        curve = [row for row in base["curve"] if row["day"].startswith(year)]
        selected = [item for item in trades if item["day"].startswith(year)]
        end = curve[-1]["equity"]
        annual.append([year, len(curve), len(selected), sum(item["pnl"] > 0 for item in selected),
                       f"{end-start:+,.0f}", f"{end:,.0f}", f"{(end/start-1):+.2%}"])
        start = end
    for key, label in LABEL.items():
        selected = [item for item in trades if item["leg"] == key]
        legs.append([label, len(selected), sum(item["pnl"] > 0 for item in selected),
                     f'{sum(item["pnl"] for item in selected):+,.0f}',
                     sum(item["fills"][0]["excess"] for item in selected),
                     sum(order["excess"] for item in selected for order in item["fills"][1:])])
    for index, item in enumerate(trades, 1):
        orders = item["fills"]
        ledger.append([index, LABEL[item["leg"]], "主仓" if item["fund"] == "main" else "加仓",
                       item["entry"], item["code"], "购" if item["direction"] == "call" else "沽",
                       item["dte"], item["qty"], f'{item["budget"]:,.0f}', f'{item["cost"]:,.0f}',
                       item["exit"], REASONS.get(item["reason"], item["reason"]), f'{item["pnl"]:+,.0f}',
                       "需核验" if any(order["excess"] for order in orders) else ""])
        for order in orders:
            fills.append([index, item["code"], order["time"], "买" if order["side"] == "buy" else "卖",
                          REASONS.get(order["reason"], order["reason"]), f'{order["price"]:.4f}', order["qty"],
                          order["volume"], "超过" if order["excess"] else "", order["parts"], order["fee"],
                          f'{order["change"]:+,.0f}'])
    for record in base["decisions"]:
        reason = record["result"]
        if reason != "成交":
            skipped.append([record["time"], LABEL[record["leg"]], record["direction"].upper(),
                            REASONS.get(reason, reason), "、".join(record["blocking"])])
    entries = {item["entry"] for item in trades}
    for item in intraday["trades"]:
        if item["entry"] not in entries:
            holding = [other["day"] for other in trades if other["entry"] <= item["entry"] < other["exit"]]
            blocked.append([item["entry"], LABEL[item["leg"]], item["code"], "、".join(holding),
                            f'{item["pnl"]:+,.0f}'])
    suspect = [item for item in trades if any(order["excess"] for order in item["fills"])]
    first_iv = next(row["day"] for row in coverage if row["iv_ready"])
    worst = summary["minute"]
    extra = summary["pnl"] - wave["summary"]["pnl"]
    by_name = {item["summary"]["name"]: item["summary"] for item in results}
    stress = by_name["每边另加2.5%滑点"]
    stress_wave = by_name["波段单跑，每边另加2.5%滑点"]
    streak, longest = [], []
    for trade in sorted(trades, key=lambda item: item["exit"]):
        if trade["pnl"] < 0:
            streak.append(trade)
            if len(streak) > len(longest):
                longest = streak.copy()
        else:
            streak.clear()
    largest = sum(sorted((trade["pnl"] for trade in trades), reverse=True)[:5])
    document = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>588000 · 三信号组合复核</title>
<style>
body{{margin:0;background:#edf2f4;color:#162f40;font:15px/1.72 "Microsoft YaHei",sans-serif}}
main{{max-width:1240px;margin:auto;padding:3vw}}section,header{{background:white;margin:18px 0;padding:22px;border-radius:12px}}
header{{background:#113347;color:white}}h1,h2,p{{margin:6px 0 12px}}h2{{font-size:19px}}
.stats{{display:flex;gap:20px;flex-wrap:wrap;justify-content:space-between}}b{{color:#03665f}}header b{{font-size:25px;color:#97e7cf;display:block}}
.scroll{{overflow:auto;max-height:520px}}table{{width:100%;border-collapse:collapse;white-space:nowrap;font-variant-numeric:tabular-nums;font-size:13px}}
td,th{{padding:7px 10px;border-bottom:1px solid #dae6eb;text-align:right}}td:first-child,th:first-child{{text-align:left}}
th{{position:sticky;top:0;background:#e6f0f4}}tr:hover{{background:#edf9f6}}summary{{cursor:pointer;font-weight:600;padding:10px 0}}
svg{{width:100%;font:14px sans-serif;fill:#4b6271}}a{{color:#006d67}}.note{{padding:12px;background:#fff4df;border-left:4px solid #be7221}}
@media print{{.scroll{{overflow:visible;max-height:none}}td,th{{padding:2px;font-size:8px}}}}
</style><main><header>588000.SH　/　2023-06-05 至 2026-06-30　/　{len(coverage)} 个交易日
<h1>三信号共用账户 · 分钟回测</h1><div class="stats">
<div>累计收益<b>{summary["ret"]:+.2f}%</b></div><div>期末权益（元）<b>{summary["end"]:,.0f}</b></div>
<div>净利润（元）<b>{summary["pnl"]:+,.0f}</b></div><div>最大日终回撤<b>{risk["pct"]:.2f}%</b></div>
<div>盈利笔数 / 总笔数<b>{summary["wins"]} / {len(trades)}</b></div></div></header>
<section><h2>合并后的收益和风险</h2>
<p>相较同区间量能波段单跑，组合多赚 {extra:,.0f} 元，最大日终回撤增加 {risk["pct"]-wave["summary"]["daily"]["pct"]:.2f} 个百分点。
最大回撤从 {risk["start"]} 的 {risk["peak"]:,.0f} 元到 {risk["end"]} 的 {risk["trough"]:,.0f} 元，至 {recovery} 恢复。
分钟估值最大回撤 {worst["pct"]:.2f}%，区间为 {worst["start"]} 至 {worst["end"]}。</p>
<p class="note">最长连续亏损 {len(longest)} 笔，从 {longest[0]["day"]} 至 {longest[-1]["exit"][:10]} 共亏 {abs(sum(item["pnl"] for item in longest)):,.0f} 元。
盈利最大的五笔合计 {largest:,.0f} 元，约为组合净利润的 {largest/summary["pnl"]:.1%}。此前若只从 2024 年 7 月开始，日终回撤仅 {by_name["仅2024年7月起"]["daily"]["pct"]:.2f}%，会漏掉这段连续亏损中的大部分。</p>
<p><b>━ 三信号组合</b>　<span style="color:#be7221">━ 量能波段</span>　<span style="color:#707b96">━ 日内两信号</span>　每日权益，均以 75,000 元起算</p>
{chart(results)}
{table("信号|成交|盈利|组合净贡献（元）|买入超分钟量|卖出超分钟量",legs)}
<p>日内两条信号贡献包含认购和认沽。09:45 Put 反转全程停用。量能波段包含独立加仓。</p>
{table("年度|交易日|开仓|盈利|权益变动（元）|期末（元）|相对年初",annual)}
<p>首尾两年为实际覆盖区间。年度收益按年初账户权益计算，单笔开仓仍受固定预算约束。</p></section>
<section><h2>成交假设与收益可信度</h2>
<p>两种策略同时在原滑点之上每边再加 2.5% 时，组合收益为 {stress["ret"]:+.2f}%，波段单跑为 {stress_wave["ret"]:+.2f}%，组合相对收益已消失。该压力值用于检查敏感性，未以实盘成交校准。</p>
<p class="note">{len(suspect)} 笔交易的买入或卖出张数超过对应分钟成交量，合计贡献 {sum(item["pnl"] for item in suspect):+,.0f} 元。
历史分钟成交量不能还原当时可用挂单。这些交易需要验证，未将它们直接删掉。压力情景是不同执行假设的结果，不能当作收益区间或概率预测。</p>
{table("独立回放情景|开仓|盈利|净利润（元）|期末（元）|累计收益|日终回撤|分钟回撤",comparisons)}
<p>额外滑点在原成本上按买卖各自的价格叠加，买价向上、卖价向下取整至最小价位。限张压力测试在买入分钟只成交限额内的张数，余量取消，卖出余量顺延。限张同时改变资金利用率。日期剔除只禁止相关日期的新开仓和加仓，已有仓位照常退出。</p>
<h2>独立观察 · 2026-12-17 的 QMT 五档</h2>
<p>R4 采集从 10:52:39 至 13:11:30 截止，午休剔除。仅看 12 月 23 日到期的三个合约，ETF 和期权均需同日有效，延迟与冻结均不超过 5 秒，按合约及报价时间去重。
按中间价和开仓预算估算张数，买入扫卖盘、卖出扫买盘。达标要求五档全足且均价相对中间价的偏差不超过波段 0.55% 或日内 0.0003 元。</p>
{depth_check()}
<p>这一天只剩 6 个自然日到期，日内选约实际要求 10 至 35 天。该样本也没覆盖早盘和尾盘关键时点。这里只展示盘口容量的局限，未据此替换历史成交。</p></section>
<section><h2>共用资金挡住了哪些机会</h2><p>对照日内两条规则单跑能成交、合并后被占仓挡住的交易。盈亏沿用日内单跑的资金路径，不能直接加回组合。</p>
{table("日内买入时刻|信号|合约|占用资金的波段开仓日|单跑盈亏（元）",blocked)}</section>
<section><h2>组合逐笔明细</h2>{table("序号|信号|账户|买入分钟|合约|方向|到期天数|张数|预算|含费成本|最后卖出|退出|净盈亏|分钟量",ledger)}
<details><summary>全部买卖记录 · {len(fills)} 次</summary>{table("序号|合约|分钟|方向|原因|成交估价|张数|分钟成交量|超量|按50张拆单|手续费|现金变动",fills)}</details>
<details><summary>全部跳过记录 · {len(skipped)} 次</summary>{table("判断时刻|信号|方向|原因|已有波段开仓日",skipped)}</details></section>
<section><h2>复核口径</h2><p>主仓 50,000 元、波段加仓独立 25,000 元。只使用各自可用余额和上限的较小值，盈利留存，不补入本金。空仓才可开主仓，每天至多一笔，先到先得。波段原仓仍在、未等待退出且净浮盈至少 20%，遇到合格波段信号才可加一次。连续休市至少 4 天前的最后交易日不新开仓，允许跨节持仓。</p>
<p>日内两条路径直接按整张满预算开仓，信号价先估量，下一分钟开盘只能减量。早盘 09:45 确认失败退出，成功不再补仓。日内每边滑点 0.0003 元。同分钟触及止盈止损优先止损。波段沿用 ETF 212.02% 规则归档的 19 个触发点，含高位过滤、到期前 3 个交易日退出等原规则。14:56 按已知参考价上浮 5% 估算最大张数，以该分钟末价加 0.55% 模拟成交，超限取消，卖出扣 0.55%。所有合约每张每边手续费 2 元。默认不按分钟量比例截单。</p>
<p>上市前 ETF 分钟数据用于预热。强 15 分钟需要上一交易日的 IV 排名，首个可判断日为 {first_iv}，2026-06-16 和 06-17 也缺前日 IV，实际可判断 {sum(row["iv_ready"] for row in coverage)} 天。完整月份有行情不代表每张合约每分钟都有成交。权益用现金加剩余合约按最新分钟价格扣除卖出成本估算，分钟回撤不覆盖分钟内极值。</p>
<p>同一批历史数据参与过规则研究，未完成独立样本外验证。<a href="replay.json">读取全部情景的交易、决策、覆盖及每日权益</a></p>
</section></main></html>"""
    (DEST / "review.html").write_text(document, encoding="utf-8")


if __name__ == "__main__":
    render(json.loads((DEST / "replay.json").read_text(encoding="utf-8")))
