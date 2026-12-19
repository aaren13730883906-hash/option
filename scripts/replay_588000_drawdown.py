"""Causal minute proxies for the archived 588000 signal set. Offline research only."""

from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache
from html import escape
import json
from math import ceil
from statistics import median

import replay_588000_option_exits as original
from replay_588000_option_exits import market, review


NAME = "588000_drawdown_review"
DEST = review.DEST
SESSIONS = list(market.load_close().index)
EVENTS = json.loads((DEST / f"{review.NAME}.json").read_text(encoding="utf-8"))["events"]
INDEX = {day: index for index, day in enumerate(SESSIONS)}
SIGNALS = {event["day"]: event for event in EVENTS}


@dataclass(frozen=True)
class Policy:
    minimum: int = 0
    skip_short: bool = False
    qualified: bool = False
    exit_lead: int = 1
    slip: int = 55
    collar: int = 500
    per_minute: int = 0
    exclude: str = ""
    exit_slip: int = 0
    no_reentry: bool = False
    omit_day: str = ""
    fixed_main: bool = False
    top_up: bool = False


def days(start, end):
    return (date.fromisoformat(end) - date.fromisoformat(start)).days


def tick(price):
    return round(price * 10000)


def sell(price, policy):
    basis = policy.exit_slip or policy.slip
    return max(0, tick(price) * (10000 - basis) // 10000 - int(market.FEE))


def pieces(quantity):
    return [min(50, quantity - offset) for offset in range(0, quantity, 50)]


def stamp(day, minute):
    return f"{day} {minute // 100:02}:{minute % 100:02}"


@lru_cache(None)
def tape(code, day):
    rows = market.option_tape(code, day[:7]).get(day, [])
    values = {time.hour * 100 + time.minute: (price, volume) for time, price, volume in rows}
    assert len(values) == len(rows) and list(values) == sorted(values)
    return values


def entry_plan(event, active, cash, policy, started_with_position):
    day = event["day"]
    index = INDEX[day]
    signal = event["signal"]
    plan = dict(day=day, qualified=bool(signal["entry_qualified"]), fund="main",
                blocking=[item["day"] for item in active])
    if days(day, SESSIONS[index + 1]) - 1 >= original.LONG_BREAK:
        return plan, "长假前"
    if day == policy.omit_day:
        return plan, "移除单个信号"
    if policy.qualified and not plan["qualified"]:
        return plan, "高位过滤"
    if policy.no_reentry and started_with_position and not active:
        return plan, "当日刚清仓"
    if policy.exclude and original.episode(day) == policy.exclude:
        return plan, "剔除整轮"
    if active:
        old = active[0]
        if "add" not in cash or len(active) > 1 or old["fund"] != "main" or old["added"]:
            return plan, "有仓或已加过"
        if old["pending"] or old["mark_time"] < stamp(day, 1450):
            return plan, "退出中或旧价过早"
        plan["old_pct"] = 100 * (sell(old["mark"], policy) / old["paid"] - 1)
        if plan["old_pct"] < 20:
            return plan, "旧仓浮盈不足"
        plan.update(fund="add", parent=old["day"])
    slot = "近月实二"
    near = event["options"][event["chosen"][slot]]
    if near["dte"] < policy.minimum:
        if policy.skip_short:
            return plan, "短期限跳过"
        slot = "次月实二"
    contract = event["options"][event["chosen"][slot]]
    code, expiry = contract["code"], contract["expiry"]
    assert contract["multiplier"] == 10000 and contract["dte"] == days(day, expiry)
    plan.update(code=code, expiry=expiry, dte=contract["dte"], strike=contract["strike"],
                slot=slot, spot=signal["close_1455"], near_dte=near["dte"])
    if contract["dte"] < policy.minimum:
        return plan, "次月仍不足期限"
    available_days = sum(session <= expiry for session in SESSIONS[index + 1:index + 21 + policy.exit_lead])
    if available_days <= policy.exit_lead:
        return plan, "已到预定退出窗口"
    due_step = min(20, available_days - policy.exit_lead)
    due = SESSIONS[index + due_step]
    before = [minute for minute in tape(code, day) if 1450 <= minute <= 1455]
    if not before:
        return plan, "无决策参考价"
    reference = tape(code, day)[before[-1]][0]
    limit = tick(reference) * (10000 + policy.collar) // 10000
    fund = plan["fund"]
    ceiling = 50000 if fund == "main" else 25000
    balance = cash[fund]
    if fund == "add" or policy.fixed_main:
        budget = ceiling if policy.top_up else min(balance, ceiling)
    else:
        budget = balance
    target = int(budget // (limit + market.FEE))
    plan.update(reference=reference, ref_time=stamp(day, before[-1]), limit=limit, target=target,
                budget=budget, due=due, third=SESSIONS[index + 3], spot_ret=signal["ret_1455"],
                due_reason="到期前" if due_step < 20 else "T+20")
    return plan, "" if target else "资金不足"


def enter(plan, cash, policy):
    quote = tape(plan["code"], plan["day"]).get(1456)
    if not quote:
        return None, "14:56 无成交记录"
    price, volume = quote
    effective = ceil(tick(price) * (10000 + policy.slip) / 10000)
    if effective > plan["limit"]:
        return None, "成交代理价超限"
    quantity = min(plan["target"], policy.per_minute or plan["target"])
    paid = int(effective + market.FEE)
    cost = paid * quantity
    assert cost <= plan["budget"] and plan["ref_time"] < stamp(plan["day"], 1456)
    fund = plan["fund"]
    top_up = max(0, plan["budget"] - cash[fund])
    assert not top_up or policy.top_up
    cash[fund] += top_up - cost
    return dict(**plan, paid=paid, qty=quantity, left=quantity, price=price, volume=volume,
                cost=cost, top_up=top_up, mark=price, mark_time=stamp(plan["day"], 1456), orders=pieces(quantity),
                peak=-100, pending="", part=0, scaled=False, proceeds=0, fills=[], added=False,
                check=None, path={}, decision="", first_stop=None), ""


def process(position, policy, cash, day, minute, price, volume):
    now = stamp(day, minute)
    position.update(mark=price, mark_time=now)
    unit = sell(price, policy)
    net = 100 * (unit / position["paid"] - 1)
    continuous = minute < 1457
    scheduled = day > position["due"] or (day == position["due"] and minute >= 1450)
    if scheduled and position["pending"] in ("", "减半"):
        position.update(pending=position["due_reason"], decision="预定")
    pending = position["pending"]
    if pending and continuous:
        assert position["decision"] == "预定" or position["decision"] < now
        left = position["part"] if pending == "减半" else position["left"]
        size = min(left, policy.per_minute or left)
        proceeds = size * unit
        cash[position["fund"]] += proceeds
        position["left"] -= size
        position["proceeds"] += proceeds
        position["fills"].append(dict(time=now, qty=size, orders=pieces(size), price=price, volume=volume,
                                      unit=unit, reason=pending, decision=position["decision"]))
        if pending == "减半":
            position["part"] -= size
            if not position["part"]:
                position["pending"] = ""
    if position["left"]:
        previous = position["pending"]
        original.trigger(position, original.FULL, day, minute, net)
        if position["pending"] != previous:
            position["decision"] = now
            if position["pending"] == "硬止损":
                position["first_stop"] = [now, price, net]
    else:
        position.update(pnl=position["proceeds"] - position["cost"], exit_dte=days(day, position["expiry"]))
        position["ret"] = 100 * position["pnl"] / position["cost"]


class Drawdown:
    def __init__(self, capital):
        self.high = capital
        self.since = "期初"
        self.worst = dict(pct=0, peak=capital, trough=capital, start="期初", end="期初")

    def update(self, instant, value):
        if value > self.high:
            self.high, self.since = value, instant
        decline = 100 * (1 - value / self.high)
        if decline > self.worst["pct"]:
            self.worst = dict(pct=decline, peak=self.high, trough=value, start=self.since, end=instant)
        return decline


def attribute(worst, trades):
    result = {}
    for item in trades:
        def contribution(day):
            if day == "期初" or day < item["day"]:
                return 0
            return item["path"].get(day, item["pnl"])
        delta = contribution(worst["end"]) - contribution(worst["start"])
        if delta:
            result[item["day"]] = delta
    assert sum(result.values()) == worst["trough"] - worst["peak"]
    return result


def run(policy, add, idle=False):
    cash = {"main": 50000}
    if add:
        cash["add"] = 25000
    elif idle:
        cash["reserve"] = 25000
    capital = sum(cash.values())
    daily, minute_risk = Drawdown(capital), Drawdown(capital)
    trades, active, skips, curve = [], [], [], []
    deposited = 0
    for day in SESSIONS:
        event = SIGNALS.get(day)
        if not active and not event:
            continue
        started_with_position = bool(active)
        calendar = defaultdict(list)
        for item in active:
            for minute, quote in tape(item["code"], day).items():
                calendar[minute].append((item, quote))
        if event:
            for minute in range(1455, 1460):
                calendar[minute]
        plan = None
        for minute in sorted(calendar):
            for item, quote in calendar[minute]:
                if item["left"]:
                    process(item, policy, cash, day, minute, *quote)
            active = [item for item in active if item["left"]]
            if event and minute == 1455:
                plan, reason = entry_plan(event, active, cash, policy, started_with_position)
                if reason:
                    skips.append(dict(**plan, reason=reason))
                    plan = None
            if plan and minute == 1456:
                trade, reason = enter(plan, cash, policy)
                if reason:
                    skips.append(dict(**plan, reason=reason))
                else:
                    if trade["fund"] == "add":
                        assert len(active) == 1 and active[0]["day"] == trade["parent"]
                        active[0]["added"] = True
                    else:
                        assert not active
                    trades.append(trade)
                    active.append(trade)
                    deposited += trade["top_up"]
                    for later, quote in tape(trade["code"], day).items():
                        if later > 1456:
                            calendar[later].append((trade, quote))
            equity = sum(cash.values()) - deposited + sum(item["left"] * sell(item["mark"], policy) for item in active)
            minute_risk.update(stamp(day, minute), equity)
        assert all(day < item["expiry"] and item["mark_time"][:10] == day for item in active)
        for item in active:
            item["path"][day] = item["proceeds"] + item["left"] * sell(item["mark"], policy) - item["cost"]
        equity = sum(cash.values()) - deposited + sum(item["left"] * sell(item["mark"], policy) for item in active)
        curve.append([day, equity, daily.update(day, equity)])
        assert min(cash.values()) >= 0
    assert not active and len(trades) + len(skips) == len(SIGNALS)
    for item in trades:
        assert item["qty"] == sum(fill["qty"] for fill in item["fills"]) == sum(item["orders"])
        assert all(sum(fill["orders"]) == fill["qty"] and max(fill["orders"]) <= 50 for fill in item["fills"])
        assert item["pnl"] == sum(fill["unit"] * fill["qty"] for fill in item["fills"]) - item["cost"]
    for fund, amount in cash.items():
        assert amount == (50000 if fund == "main" else 25000) + sum(
            item["pnl"] + item["top_up"] for item in trades if item["fund"] == fund)
    end = sum(cash.values())
    pnl = end - capital - deposited
    summary = dict(capital=capital, balance=cash, end=end, ret=100 * ((end - deposited) / capital - 1),
                   count=len(trades), wins=sum(item["pnl"] > 0 for item in trades),
                   daily=daily.worst, minute=minute_risk.worst, attribution=attribute(daily.worst, trades),
                   use=median([item["cost"] / item["budget"] for item in trades if item["fund"] == "main"] or [0]),
                   buy_over=sum(item["qty"] > item["volume"] for item in trades),
                   sell_over=sum(fill["qty"] > fill["volume"] for item in trades for fill in item["fills"]))
    if policy.fixed_main:
        summary.update(deposited=deposited, pnl=pnl, ret_paid=100 * pnl / (capital + deposited))
    return dict(summary=summary, trades=trades, skips=skips, curve=curve)


def scenarios():
    base = Policy()
    policies = {"近月实二": base, "原高位过滤": Policy(qualified=True)}
    for minimum in (3, 7, 10, 14, 21):
        policies[f"不足{minimum}天换次月"] = Policy(minimum=minimum)
        policies[f"不足{minimum}天跳过"] = Policy(minimum=minimum, skip_short=True)
    for lead in (3, 5):
        policies[f"提前{lead}交易日退出"] = Policy(exit_lead=lead)
        policies[f"不足7天换月＋提前{lead}日退出"] = Policy(minimum=7, exit_lead=lead)
    policies["高位过滤＋不足7天换月"] = Policy(minimum=7, qualified=True)
    policies["高位过滤＋提前3日退出"] = Policy(qualified=True, exit_lead=3)
    policies["高位过滤＋提前5日退出"] = Policy(qualified=True, exit_lead=5)
    policies["当日清仓后不再开仓"] = Policy(no_reentry=True)
    for lead in (3, 5):
        combined = Policy(qualified=True, exit_lead=lead)
        for size in (50, 25):
            policies[f"高位过滤＋提前{lead}日＋每分钟{size}张"] = replace(combined, per_minute=size)
        policies[f"高位过滤＋提前{lead}日＋双边各150bp"] = replace(combined, slip=150)
    for cost in (100, 150, 200, 300):
        policies[f"双边各{cost}bp"] = replace(base, slip=cost)
    for cost in (150, 300):
        policies[f"卖出{cost}bp"] = replace(base, exit_slip=cost)
    for collar in (55, 100, 200, 300):
        policies[f"限价上浮{collar}bp"] = replace(base, collar=collar)
    for size in (50, 25):
        policies[f"每分钟最多{size}张"] = replace(base, per_minute=size)
    policies["剔除2024年9月底整轮"] = Policy(exclude="sep")
    policies["剔除2025年8月整轮"] = Policy(exclude="aug")
    for lead in (1, 3, 5):
        policies[f"剔除首笔＋高位过滤＋提前{lead}日"] = Policy(qualified=True, exit_lead=lead,
                                                     omit_day=EVENTS[0]["day"])
    policies["高位过滤＋提前3日＋定额补足"] = Policy(qualified=True, exit_lead=3, fixed_main=True, top_up=True)
    policies["高位过滤＋提前3日＋定额不入金"] = Policy(qualified=True, exit_lead=3, fixed_main=True)
    return policies


def underlying_close(bar_start):
    end = datetime.fromisoformat(bar_start) + timedelta(minutes=1)
    return market.etf_prices(end.date().isoformat())[end.strftime("%H:%M")]


def decompose(item):
    start = underlying_close(item["day"] + " 14:56")
    initial = max(0, start - item["strike"])
    intrinsic = residual = fees = 0
    for fill in item["fills"]:
        end = underlying_close(fill["time"])
        delta = round(10000 * (max(0, end - item["strike"]) - initial))
        change = tick(fill["price"]) - tick(item["price"])
        intrinsic += delta * fill["qty"]
        residual += (change - delta) * fill["qty"]
        fees += (fill["unit"] - item["paid"] - change) * fill["qty"]
    assert intrinsic + residual + fees == item["pnl"]
    return dict(spot_in=start, spot_out=end, move=100 * (end / start - 1), intrinsic=intrinsic,
                residual=residual, fees=fees, premium=round(item["price"] - initial, 5))


def calculate():
    assert len(SIGNALS) == len(EVENTS) == 19
    contracts = market.load_contracts()
    for event in EVENTS:
        day = event["day"]
        spot = event["signal"]["close_1455"]
        assert market.etf_prices(day)["14:55"] == spot
        selected = review.select(day, spot, contracts)
        for slot in ("近月实二", "次月实二"):
            assert selected[slot] == event["chosen"][slot]
    results = {}
    for label, policy in scenarios().items():
        results[label] = dict(policy=asdict(policy))
        for key in ("single", "added"):
            account = run(policy, key == "added")
            for item in account["trades"]:
                item["decomposition"] = decompose(item)
            results[label][key] = account
    control = run(Policy(), False, idle=True)
    assert control["summary"]["end"] == results["近月实二"]["single"]["summary"]["end"] + 25000
    results["近月实二"]["idle"] = control["summary"]
    return results


def table(headers, rows):
    def row_html(values, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(str(value))}</{tag}>" for value in values) + "</tr>"
    body = "".join(row_html(row, "td") for row in rows)
    return f'<div class="scroll"><table><thead>{row_html(headers, "th")}</thead><tbody>{body}</tbody></table></div>'


def money(amount):
    return f"{amount:,.0f}"


def summary_row(label, summary):
    daily = summary["daily"]
    rate = summary.get("ret_paid", summary["ret"])
    return [label, summary["count"], summary["wins"], money(summary["end"]), f'{rate:+.2f}%',
            f'{daily["pct"]:.2f}%', f'{summary["minute"]["pct"]:.2f}%', daily["start"], daily["end"]]


def ledger(account):
    rows, losses = [], []
    for item in account["trades"]:
        last = item["fills"][-1]
        rows.append([item["day"], "加仓" if item["fund"] == "add" else "主仓", item["code"],
                     item["expiry"], f'{item["dte"]} → {item["exit_dte"]}', item["qty"], item["volume"],
                     money(item["budget"]), money(item["cost"]), money(item["top_up"]),
                     f'{item["ret"]:+.2f}%', money(item["pnl"]),
                     last["time"], last["reason"]])
        if item["pnl"] < 0:
            parts = item["decomposition"]
            losses.append([item["day"], f'{parts["spot_in"]:.3f}', f'{parts["spot_out"]:.3f}',
                           f'{parts["move"]:+.2f}%', money(parts["intrinsic"]), money(parts["residual"]),
                           money(parts["fees"]), money(item["pnl"])])
    return (table(["开仓日", "账户", "合约", "到期日", "余天·入→出", "张数", "入场分钟量", "预算", "支出", "补入", "收益",
                   "盈亏", "末次卖出分钟", "原因"], rows),
            table(["开仓日", "ETF入", "ETF出", "ETF涨跌", "内在价值变动", "其他价格变动", "滑点及费用", "净盈亏"], losses))


def risk_detail(account):
    summary = account["summary"]
    daily, minute = summary["daily"], summary["minute"]
    attribution = "　".join(f"{day}　{money(change)} 元" for day, change in summary["attribution"].items())
    detail, losses = ledger(account)
    skips = "　".join(f'{skip["day"]} · {skip["reason"]}' for skip in account["skips"]) or "无"
    sales = sum(len(item["fills"]) for item in account["trades"])
    adjustment = "（扣除追加本金）" if summary.get("deposited") else ""
    return f"""<p>日终最大回撤{adjustment} <strong>{daily['pct']:.2f}%</strong>　{daily['start']} 的 {money(daily['peak'])} 元
    → {daily['end']} 的 {money(daily['trough'])} 元。区间净减少 {money(daily['peak']-daily['trough'])} 元。</p>
    <p>按开仓日拆分区间权益变化（含浮盈回吐）</p><p class="box">{attribution}</p>
    <p>分钟最大回撤 {minute['pct']:.2f}%　{minute['start']} → {minute['end']}。主仓资金使用率中位数 {summary['use']:.2%}。
    模拟张数大于同分钟市场成交量的买入 {summary['buy_over']}/{summary['count']}，卖出 {summary['sell_over']}/{sales}。</p>
    {detail}<p>跳过的信号　{skips}</p><h3>亏损拆分 · 元</h3>{losses}
    <p>用同一自然分钟的 ETF 收盘价估算认购内在价值 max(标的价 − 行权价, 0)。余项为期权价格减内在价值的变化，含隐含波动率、时间、报价误差等影响，不可单独归为时间损耗。多次退出的损益逐次按张数计算，ETF 出为末次卖出时的价格。</p>"""


def report(results):
    base = results["近月实二"]
    labels = {"single": "5 万单仓", "added": "5 万＋独立 2.5 万"}
    overview = [summary_row(labels["single"], base["single"]["summary"]),
                summary_row("5 万＋闲置 2.5 万", base["idle"]),
                summary_row(labels["added"], base["added"]["summary"])]
    fixed_rows = []
    for label, key in (("高位过滤＋提前3日退出", "滚动"),
                       ("高位过滤＋提前3日＋定额补足", "定额，余额不足则补入"),
                       ("高位过滤＋提前3日＋定额不入金", "定额上限，余额不足则缩仓")):
        for account, title in labels.items():
            summary = results[label][account]["summary"]
            deposited = summary.get("deposited", 0)
            pnl = summary["end"] - summary["capital"] - deposited
            rate = summary.get("ret_paid", summary["ret"])
            fixed_rows.append([key, title, summary["count"], money(summary["capital"]), money(deposited),
                               money(pnl), f"{rate:+.2f}%", money(summary["end"])])
    key_rows = []
    for day, comparison in (("2024-02-29", "高位过滤＋提前5日退出"), ("2024-10-08", "原高位过滤"),
                            ("2025-02-21", "不足7天换次月"), ("2025-08-25", "不足7天换次月")):
        trade = next(item for item in base["added"]["trades"] if item["day"] == day)
        other = next((item for item in results[comparison]["added"]["trades"] if item["day"] == day), None)
        other_return = f'{other["ret"]:+.2f}%' if other else "跳过"
        trigger = trade["first_stop"]
        key_rows.append([day, trade["dte"], f'{trigger[2]:+.2f}%' if trigger else "未触发",
                         f'{trade["ret"]:+.2f}%', money(trade["pnl"]), comparison, other_return])
    rows, options, panels = [], [], []
    for index, (label, case) in enumerate(results.items()):
        row = [label]
        for key in labels:
            summary = case[key]["summary"]
            rate = summary.get("ret_paid", summary["ret"])
            row.extend([summary["count"], f'{rate:+.2f}%', f'{summary["daily"]["pct"]:.2f}%',
                        f'{summary["minute"]["pct"]:.2f}%'])
        rows.append(row)
        options.append(f'<option value="{index}">{escape(label)}</option>')
        for key in labels:
            hidden = "" if index == 0 and key == "added" else " hidden"
            panels.append(f'<article id="case-{index}-{key}"{hidden}>{risk_detail(case[key])}</article>')
    text = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>588000 · 期权回撤复核</title>
<style>body{{background:#eef3f4;color:#173646;font:15px/1.7 'Segoe UI','Microsoft YaHei',sans-serif;margin:0}}
main{{max-width:1320px;margin:auto;padding:3vw}}section{{background:white;padding:20px;margin:18px 0;border-radius:12px}}
h1,h2,h3{{margin:0 0 10px}}h2{{font-size:19px}}h3{{font-size:16px}}p{{margin:10px 0}}
strong,a{{color:#066f65}}.box{{background:#edf6f4;padding:12px;border-left:4px solid #168172}}
.scroll{{overflow:auto;max-height:62vh}}table{{width:100%;border-collapse:collapse;white-space:nowrap;font-size:13px;font-variant-numeric:tabular-nums}}
td,th{{padding:8px;text-align:right;border-bottom:1px solid #e2ecec}}th{{background:#e3eef0;position:sticky;top:0}}
td:first-child,th:first-child{{text-align:left}}tr:hover{{background:#eefaf7}}select{{font:inherit;color:inherit;padding:7px;max-width:100%}}
@media print{{.scroll{{max-height:none;overflow:visible}}td,th{{padding:3px;font-size:9px}}}}</style>
<main><h1>588000 认购期权 · 最大回撤复核</h1>
<p>ETF 212.02% 规则信号　2023-06-05 至 2026-11-04　19 个信号　金额单位为元　<a href="{NAME}.json">完整流水</a></p>
<section><h2>近月实值二档 · 分钟成交估算</h2>
{table(['资金口径','交易','盈利','期末权益','累计收益','日终回撤','分钟回撤','日终峰值日','日终谷值日'],overview)}
<p>主仓按余额滚动。加仓资金独立，每轮最多一次，每次上限 25,000 元，原仓剩余合约净浮盈至少 20%。闲置资金对照用于分辨资金分母和加仓的影响。</p>
<p class="box">历史信号日缺少五档盘口。所有成交均为分钟级估算。没有把后期采集的买卖盘套到历史交易上。19 个信号包含重叠和同一轮行情，不宜按最高收益挑参数。</p></section>
<section><h2>高位过滤＋到期前 3 个交易日退出 · 定额与复利</h2>
{table(['资金规则','账户','成交笔数','起始本金','补入本金','交易净利润','净利润 / 累计入金','期末余额'],fixed_rows)}
<p>定额主仓每笔预算 50,000 元，独立加仓每笔预算 25,000 元，盈余留作现金，按限价预算整张下单。补足口径在可开仓时补齐预算；不入金口径以当时余额和定额两者中较小的数为预算。补入本金与交易利润分别核算。补足情景的回撤基于扣除补入本金的权益曲线，收益率按累计入金计算。</p></section>
<section><h2>四笔风险交易 · 组合账户</h2>
{table(['开仓日','剩余自然日','止损触发时净收益','平仓净收益','净盈亏','对照规则','对照收益'],key_rows)}
<p>2024-10-08 这笔开仓时已被原高位规则标记。次日上午第一根分钟线已经跌穿止损，下一根继续下跌。2025-08-25 早盘清仓后尾盘重新买入，距离到期只剩两天，改用次月仍亏损。</p>
<p>2024-02-29 这笔开仓时剩余 27 天，持有至仅余 2 天才止损。提前 5 个交易日退出能保住部分利润，却也减少其他盈利交易的收益。下表最后三行剔除此信号，在高位过滤一致的情况下复核期限敏感性。</p></section>
<section><h2>按情景查看逐笔交易与回撤归因</h2>
<select id="policy" aria-label="测试情景">{''.join(options)}</select>
<select id="fund" aria-label="账户"><option value="added">{labels['added']}</option><option value="single">{labels['single']}</option></select>
{''.join(panels)}</section>
<section><h2>全部情景 · 各自重算资金和持仓</h2>
{table(['规则','单仓笔数','单仓收益','日终回撤','分钟回撤','组合笔数','组合收益','日终回撤','分钟回撤'],rows)}
<p>未注明的规则沿用首行。换月或跳过按开仓时剩余自然日判断，提前退出按交易日计算。已进入预定退出窗口的合约不再开仓。成本、时间和仓位会改变后续信号能否执行。成交成本加大时收益可能因漏掉亏损交易而上升。</p>
<p>换次月时缺少 14:56 成交会跳过。不能据此断定当时无挂单，尤其不能将跳过大亏交易产生的改善归于期限。高位过滤直接使用原 R242/R288 标记。剔除整轮按原研究的 2024-09-26 至 10-08 或 2025 年 8 月信号日执行。</p></section>
<section><h2>撮合和估值口径</h2>
<p>保留原 ETF 14:55 信号。期权分钟按起始时刻标记，ETF 按结束时刻标记。14:56 决策，读取已完成的期权 14:55 分钟或最早回溯至 14:50 的最近成交。买入保护限价为参考价上浮 5% 后向下取整到最小价位，预先按该限价和手续费计算最大整数张数。5% 为预算保护假设，非固定成本。</p>
<p>以 14:56 分钟末价加 0.55% 并向上取整为买入代理价，无成交或超限跳过。卖出按下一有成交的连续竞价分钟末价扣 0.55% 向下取整。乘数 10,000，每张单边 2 元。拆为每笔最多 50 张，基准假设同分钟同价完成，未模拟队列、撤单、冲击。限张压力情景中买入余量取消，待卖部分顺延。收盘集合竞价只更新估值和待执行信号。</p>
<p>连续休市至少 4 个自然日前禁止开新仓和加仓，允许原仓过节。净亏 30% 触发硬止损，T+3 自 14:50 起首次亏损检查，峰值达 50% 后回落至保本退出，达 100% 减半，达 200% 后回落 40 个百分点退出。预定退出取 T+20 与到期前一交易日中较早者，自 14:50 起执行。</p>
<p>权益按现金加持仓最后成交价扣估算卖出成本计算。回撤为相对历史权益峰值的最大跌幅。分钟回撤仅覆盖有记录的分钟末价，不能代表分钟内最差报价。区间归因以峰谷两端的逐笔盈亏差额核算。无仓无信号日期权益不变，曲线省略。</p>
<p><a href="https://www.sse.com.cn/assortment/options/contract/c/c_20230602_5722081.shtml">合约条款</a> ·
<a href="https://www.sse.com.cn/lawandrules/sselawsrules2025/option/c/c_20250611_10781546.shtml">单笔申报上限</a> ·
<a href="{original.NAME}.html">原回测</a></p></section></main>
<script>const policy=document.querySelector('#policy'),fund=document.querySelector('#fund');
function render(){{for(const panel of document.querySelectorAll('article'))panel.hidden=panel.id!==`case-${{policy.value}}-${{fund.value}}`}}
policy.onchange=fund.onchange=render;render()</script></html>"""
    (DEST / f"{NAME}.html").write_text(text, encoding="utf-8")
    (DEST / f"{NAME}.json").write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    results = calculate()
    report(results)
    print(f"{len(results)} scenarios, {len(SIGNALS)} signals")
    for label, case in results.items():
        print(label, *[summary_row(key, case[key]["summary"]) for key in ("single", "added")])
    print(results["近月实二"]["idle"])
