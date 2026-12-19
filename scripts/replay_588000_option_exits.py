"""Minute replay of 588000 call exits from the ETF 212.02% signal study."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from statistics import mean, median

import backtest_kcb_option_swing_account as market
import build_588000_option_review as review


CAPITAL = 200_000
FULL_CAPITAL = 50_000
ADD_CAPITAL = 25_000
NAME = "588000_etf21202_exit_study"
SLOTS = [review.REFERENCE, "近月实一", "近月实二", "次月实一"]
STOPS = (20, 25, 30, 35)
LONG_BREAK = 4
ADD_THRESHOLDS = (0, 10, 20, 30, 50)


@dataclass(frozen=True)
class Rules:
    label: str
    horizon: int = 20
    split: bool = False
    stop: int | None = None
    protect: bool = False
    half: bool = False
    trail: bool = False
    average: int = 0


@dataclass(frozen=True)
class Account:
    percent: int = 5
    slip: float = market.SLIP
    volume: bool = True
    single: bool = False
    qualified: bool = False
    exclude: str = ""
    equal: bool = False
    holiday: bool = False
    full_cash: bool = False
    add_threshold: int | None = None


CONTROL = Rules("持有至 T+20")
SPLIT = Rules("仅 T+3 分流", split=True)
FULL = Rules("分流＋保本＋减半＋追踪", split=True, stop=30, protect=True, half=True, trail=True)
RULES = {
    "fixed3": Rules("固定 T+3", horizon=3),
    "hold": CONTROL,
    "split": SPLIT,
    "stop": Rules("仅硬止损", stop=30),
    "stop_split": Rules("止损＋分流", split=True, stop=30),
    "protect": replace(FULL, label="止损＋分流＋保本", half=False, trail=False),
    "half": replace(FULL, label="分流＋保本＋减半", trail=False),
    "full": FULL,
    "no_split": replace(FULL, label="保本＋减半＋追踪，关闭分流", split=False),
    "ma5": replace(FULL, label="分流＋保本＋减半＋MA5", trail=False, average=5),
    "ma10": replace(FULL, label="分流＋保本＋减半＋MA10", trail=False, average=10),
}
PROFILES = {
    "base": ("账户 · 5% 预算", Account()),
    "equal": ("等权事件 · 每次 2 张，无容量限制", Account(equal=True, volume=False)),
    "single": ("已有仓位时跳过新信号", Account(single=True)),
    "qualified": ("仅 16 个独立开仓合格日", Account(qualified=True)),
    "holiday": ("长假前禁开仓", Account(holiday=True)),
    "holiday_qualified": ("长假前禁开仓＋高位过滤", Account(holiday=True, qualified=True)),
    "stress75": ("单边滑点 0.75%", Account(slip=0.0075)),
    "stress100": ("单边滑点 1.00%", Account(slip=0.01)),
    "ex_sep": ("剔除 2024 年 9 月底一轮", Account(exclude="sep")),
    "ex_aug": ("剔除 2025 年 8 月一轮", Account(exclude="aug")),
    "ex_both": ("剔除两轮行情", Account(exclude="both")),
    **{f"size{percent}": (f"账户 · {percent}% 预算", Account(percent=percent))
       for percent in (2, 10, 15, 20)},
}


def episode(day):
    if "2024-09-26" <= day <= "2024-10-08":
        return "sep"
    if day.startswith("2025-08"):
        return "aug"
    return ""


def market_break(day, next_day):
    return (date.fromisoformat(next_day) - date.fromisoformat(day)).days - 1


def load_inputs(events, slot, sessions):
    entries, quotes, trend = {}, defaultdict(dict), {}
    for event in events:
        day = event["day"]
        selected = event["options"].get(event["chosen"].get(slot))
        start = sessions.index(day)
        next_day = sessions[start + 1]
        assert next_day.replace("-", "") == str(event["signal"]["next_trade_date"])
        record = dict(day=day, qualified=event["signal"]["entry_qualified"], code="", skip="无对应档位",
                      next_day=next_day, break_days=market_break(day, next_day))
        entries[day] = record
        if not selected:
            continue
        code = selected["code"]
        record.update(code=code, strike=selected["strike"], expiry=selected["expiry"], skip="14:56 无成交")
        entry = selected["entries"][0]
        if not entry:
            continue
        expiry = selected["expiry"]
        last = start + 20
        if sessions[last] >= expiry:
            last = sessions.index(expiry) - 1
        assert last > start
        end = min(last + 3, len(sessions) - 1)
        active = [stamp for stamp in sessions[start:end + 1] if stamp <= expiry]
        for offset, stamp in enumerate(active):
            if code not in quotes[stamp]:
                bars = market.option_tape(code, stamp[:7]).get(stamp, [])
                quotes[stamp][code] = [(time.hour * 100 + time.minute, price, volume)
                                       for time, price, volume in bars]
            if stamp not in trend:
                spot = market.etf_prices(stamp)["14:55"]
                history = [bar[4] for bar in event["chart"][:45 + offset]]
                if offset <= 20:
                    trend[stamp] = {length: spot < mean(history[-length + 1:] + [spot])
                                    for length in (5, 10)}
        assert (1456, entry[1], entry[2]) in quotes[day][code]
        record.update(skip="", price=entry[1], volume=entry[2], multiplier=selected["multiplier"],
                      third=sessions[start + 3], limit=sessions[last], shortened=last < start + 20)
    return entries, quotes, trend


def sale(price, multiplier, slip):
    return max(0, price * multiplier * (1 - slip) - market.FEE)


def trigger(position, rules, day, minute, net):
    position["peak"] = max(position["peak"], net)
    peak = position["peak"]
    if position["pending"] and position["pending"] != "减半":
        return
    if rules.stop and net <= -rules.stop + 1e-9:
        position["pending"] = "硬止损"
    elif rules.trail and peak >= 200 and net <= peak - 40:
        position["pending"] = "追踪止盈"
    elif rules.protect and peak >= 50 and net <= 0:
        position["pending"] = "保本"
    elif rules.half and not position["scaled"] and net >= 100 and position["qty"] >= 2:
        position["pending"] = "减半"
        position["part"] = position["qty"] // 2
        position["scaled"] = True
    if day == position["third"] and minute >= 1450 and position["check"] is None:
        position["check"] = round(net, 4)
        if rules.split and net < 0 and position["pending"] in ("", "减半"):
            position["pending"] = "T+3 亏损"


def order_size(record, holdings, cash, paid, used, account):
    if account.equal:
        return 2
    if account.full_cash:
        affordable = int(cash / paid)
        return min(affordable, max(0, record["volume"] // 10 - used)) if account.volume else affordable
    invested = sum(item["left"] * item["paid"] for item in holdings)
    same = sum(item["left"] for item in holdings if item["code"] == record["code"])
    budget = min(cash, CAPITAL * account.percent / 100, CAPITAL * 0.20 - invested)
    available = record["volume"] // 10 - used if account.volume else market.MAX_QUANTITY
    return max(0, min(int(budget / paid), market.MAX_QUANTITY - same, available))


def process_bar(position, rules, account, day, minute, price, volume, used, trend):
    position["mark"] = price
    position["mark_time"] = f"{day} {minute:04d}"
    pending = position["pending"]
    if (day > position["due"] or day == position["due"] and minute >= 1450) and pending in ("", "减半"):
        pending = position["pending"] = position["due_reason"]
        position["decision"] = "预定"
    if (rules.average and day > position["day"] and minute >= 1456 and pending in ("", "减半")
            and trend.get(day, {}).get(rules.average)):
        pending = position["pending"] = f"MA{rules.average}"
        position["decision"] = day + " 14:55 ETF"
    unit = sale(price, position["multiplier"], account.slip)
    net = 100 * (unit / position["paid"] - 1)
    proceeds = 0
    if pending:
        key = (position["code"], minute)
        capacity = volume // 10 - used[key] if account.volume else position["left"]
        quantity = min(capacity, position["part"] if pending == "减半" else position["left"])
        if quantity > 0:
            proceeds = quantity * unit
            used[key] += quantity
            position["left"] -= quantity
            position["proceeds"] += proceeds
            position["fills"].append(dict(day=day, minute=minute, reason=pending, qty=quantity,
                                          price=price, net=round(net, 4), volume=volume,
                                          decision=position["decision"]))
            if pending == "减半":
                position["part"] -= quantity
                if not position["part"]:
                    position["pending"] = ""
    if position["left"]:
        previous = position["pending"]
        trigger(position, rules, day, minute, net)
        if position["pending"] and previous != position["pending"]:
            position["decision"] = f"{day} {minute:04d}"
    return proceeds


def settle(holdings, rules, account, day, quotes, trend, used, start, end):
    cash = Counter()
    for position in holdings:
        for minute, price, volume in quotes[day][position["code"]]:
            if not position["left"] or minute >= end:
                break
            if minute < start or (position["day"] == day and minute <= 1456):
                continue
            cash[position["fund"]] += process_bar(position, rules, account, day, minute, price, volume, used, trend)
        if (end == 1500 and rules.average and day > position["day"] and position["left"]
                and position["pending"] in ("", "减半") and trend.get(day, {}).get(rules.average)):
            position["pending"] = f"MA{rules.average}"
            position["decision"] = day + " 14:55 ETF"
    holdings[:] = [item for item in holdings if item["left"]]
    return cash


def snapshot(position, slip):
    value = sale(position["mark"], position["multiplier"], slip)
    return dict(day=position["day"], code=position["code"], fund=position["fund"],
                qty=position["left"], original_qty=position["qty"], price=position["mark"],
                mark_time=position["mark_time"], pending=position["pending"],
                remaining_pct=100 * (value / position["paid"] - 1),
                total_pct=100 * ((position["proceeds"] + position["left"] * value) / position["cost"] - 1))


def simulate(inputs, sessions, rules, account):
    entries, quotes, trend = inputs
    reserve = ADD_CAPITAL if account.add_threshold is not None else 0
    primary = FULL_CAPITAL if account.full_cash else CAPITAL
    capital = high = primary + reserve
    cash = Counter(main=primary, add=reserve)
    holdings, trades, skips, curve = [], [], [], []
    overlaps = []
    max_drawdown = exposure = max_positions = 0
    for day in sessions:
        record = entries.get(day)
        if not record and not holdings:
            continue
        volume_used = Counter()
        cutoff = 1455 if account.full_cash else 1456
        cash.update(settle(holdings, rules, account, day, quotes, trend, volume_used, 930, cutoff if record else 1500))
        if record:
            skip = record["skip"]
            fund = "main"
            blocking = [item["day"] for item in holdings]
            overlap = None
            if account.full_cash and holdings:
                overlap = dict(day=day, old=[snapshot(item, account.slip) for item in holdings],
                               reserve=cash["add"], qualified=record["qualified"])
                overlaps.append(overlap)
            if account.holiday and record["break_days"] >= LONG_BREAK:
                skip = f"节前禁开仓，随后休市 {record['break_days']} 天"
            elif account.qualified and not record["qualified"]:
                skip = "高位过滤"
            elif account.exclude and episode(day) in (["sep", "aug"] if account.exclude == "both" else [account.exclude]):
                skip = "剔除行情"
            elif account.single and holdings:
                skip = "已有持仓"
                if account.add_threshold is not None and not record["skip"]:
                    old = overlap["old"][0]
                    if len(holdings) > 1 or old["fund"] != "main" or holdings[0]["added"]:
                        skip = "本轮已经加仓"
                    elif old["pending"] not in ("", "减半"):
                        skip = "旧仓正在退出"
                    elif old["mark_time"][:10] != day or old["mark_time"][-4:] < "1450":
                        skip = "旧仓临近信号时无成交价"
                    elif old["remaining_pct"] <= 0 or old["remaining_pct"] < account.add_threshold:
                        skip = "旧仓剩余合约未达加仓收益门槛"
                    else:
                        fund, skip = "add", ""
            if not skip:
                paid = record["price"] * record["multiplier"] * (1 + account.slip) + market.FEE
                budget = min(cash[fund], ADD_CAPITAL) if fund == "add" else cash[fund]
                quantity = order_size(record, holdings, budget, paid, volume_used[record["code"], 1456], account)
                if not quantity:
                    skip = "分钟容量不足" if account.volume and record["volume"] < 10 else "仓位或资金上限"
            if skip:
                skips.append(dict(day=day, code=record["code"], reason=skip, blocking=blocking))
            else:
                due = min(record["third"], record["limit"]) if rules.horizon == 3 else record["limit"]
                limit_reason = "到期前" if record["shortened"] else "T+20"
                reason = "固定 T+3" if rules.horizon == 3 and due == record["third"] else limit_reason
                position = dict(record, qty=quantity, paid=paid, left=quantity, cost=quantity * paid,
                                peak=-100, pending="", part=0, decision="", scaled=False, due=due,
                                due_reason=reason, mark=record["price"], mark_time=f"{day} 1456",
                                proceeds=0, fills=[], check=None, fund=fund, added=False,
                                parent=holdings[0]["day"] if fund == "add" else None)
                if fund == "add":
                    holdings[0]["added"] = True
                cash[fund] -= position["cost"]
                volume_used[record["code"], 1456] += quantity
                holdings.append(position)
                trades.append(position)
                exposure = max(exposure, sum(item["left"] * item["paid"] for item in holdings))
                max_positions = max(max_positions, len(holdings))
            if overlap:
                overlap["action"] = skip or "加仓"
            cash.update(settle(holdings, rules, account, day, quotes, trend, volume_used, cutoff, 1500))
        invested = sum(item["left"] * item["paid"] for item in holdings)
        equity = cash.total() + sum(item["left"] * sale(item["mark"], item["multiplier"], account.slip) for item in holdings)
        assert min(cash.values()) >= -1e-5 and (account.full_cash or account.equal or invested <= CAPITAL * .20 + 1e-5)
        assert all(day < item["expiry"] for item in holdings), (day, holdings)
        high = max(high, equity)
        drawdown = 100 * (1 - equity / high) if high else 0
        max_drawdown = max(max_drawdown, drawdown)
        max_positions = max(max_positions, len(holdings))
        exposure = max(exposure, invested)
        curve.append([day, round(equity, 2), round(drawdown, 4), round(invested, 2)])
    assert not holdings
    for item in trades:
        assert item["qty"] == sum(fill["qty"] for fill in item["fills"])
        item["pnl"] = item["proceeds"] - item["cost"]
        item["return_pct"] = 100 * item["pnl"] / item["cost"]
    assert abs(cash.total() - capital - sum(item["pnl"] for item in trades)) < 1e-5
    values = [item["return_pct"] for item in trades]
    summary = dict(count=len(values), wins=sum(value > 0 for value in values),
                   avg=round(mean(values), 3) if values else None,
                   median=round(median(values), 3) if values else None,
                   deep=sum(value <= -50 for value in values), doubles=sum(value >= 100 for value in values),
                   pnl=round(cash.total() - capital, 2), total=round(100 * (cash.total() / capital - 1), 4),
                   drawdown=round(max_drawdown, 4), peak_cost=round(exposure, 2), positions=max_positions,
                   reasons=dict(Counter(item["fills"][-1]["reason"] for item in trades)))
    if account.full_cash:
        summary.update(capital=capital, end=round(cash.total(), 2), main=round(cash["main"], 2),
                       add=round(cash["add"], 2), added=sum(item["fund"] == "add" for item in trades))
    return dict(summary=summary, trades=trades, skips=skips, curve=curve, overlaps=overlaps)


def main():
    source = review.DEST / f"{review.NAME}.json"
    events = json.loads(source.read_text(encoding="utf-8"))["events"]
    sessions = market.load_close().index.tolist()
    cases = {}
    all_inputs = {slot: load_inputs(events, slot, sessions) for slot in SLOTS}
    common = set.intersection(*[
        {day for day, record in entries.items() if not record["skip"] and record["volume"] >= 10}
        for entries, quotes, trend in all_inputs.values()
    ])
    for slot in SLOTS:
        inputs = all_inputs[slot]
        results = {}
        for profile, (_, account) in PROFILES.items():
            results[profile] = {}
            for name, rules in RULES.items():
                ledger_profile = profile in ("base", "equal", "holiday", "holiday_qualified")
                stops = STOPS if rules.stop and ledger_profile else [rules.stop]
                for stop in stops:
                    key = name + (str(stop) if stop else "")
                    result = simulate(inputs, sessions, replace(rules, stop=stop), account)
                    if not ledger_profile:
                        result = dict(summary=result["summary"])
                    results[profile][key] = result
        entries, quotes, trend = inputs
        common_inputs = ({day: entries[day] for day in common}, quotes, trend)
        results["common"] = {}
        for name, rules in RULES.items():
            key = name + (str(rules.stop) if rules.stop else "")
            replay = simulate(common_inputs, sessions, rules, Account())
            assert replay["summary"]["count"] == len(common)
            results["common"][key] = dict(summary=replay["summary"])
        cases[slot] = results
        print(slot, results["base"]["full30"]["summary"], flush=True)
    data = dict(cases=cases, capital=CAPITAL, slots=SLOTS, stops=STOPS,
                profiles={key: label for key, (label, account) in PROFILES.items()},
                rules={key: rule.label for key, rule in RULES.items()},
                variable=[key for key, rule in RULES.items() if rule.stop])
    data["profiles"]["common"] = "四档均有容量的共同日期"
    data["full_cash"] = {
        scope: {
            execution: {
                "single" if threshold is None else str(threshold): simulate(
                    all_inputs[SLOTS[2]], sessions, FULL, Account(
                        single=True, holiday=True, full_cash=True, volume=execution == "volume",
                        qualified=scope == "qualified", add_threshold=threshold,
                    )
                )
                for threshold in (None, *ADD_THRESHOLDS)
            }
            for execution in ("uncapped", "volume")
        }
        for scope in ("all", "qualified")
    }
    data["full_capital"] = FULL_CAPITAL
    data["add_capital"] = ADD_CAPITAL
    data["add_thresholds"] = ADD_THRESHOLDS
    data["common"] = sorted(common)
    data["holiday_days"] = [
        {field: record[field] for field in ("day", "next_day", "break_days")}
        for record in all_inputs[review.REFERENCE][0].values() if record["break_days"] >= LONG_BREAK
    ]
    data["long_break"] = LONG_BREAK
    content = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    (review.DEST / f"{NAME}.json").write_text(content, encoding="utf-8")
    render(content)


def render(content):
    template = Path(__file__).with_suffix(".html").read_text(encoding="utf-8")
    html = template.replace("__EXIT_DATA__", content.replace("</", "<\\/"))
    (review.DEST / f"{NAME}.html").write_text(html, encoding="utf-8")


if __name__ == "__main__":
    main()
