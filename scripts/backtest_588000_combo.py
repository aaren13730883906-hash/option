"""Offline three-signal 588000 account, with independent main and add-on cash."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from math import ceil, isclose

import pandas as pd

import kcb_combo_inputs as source
import kcb_combo_intraday as execution
import replay_588000_drawdown as swing


OPEN, FAST = source.intraday.LEGS[:2]
SWING = "volume_swing"
LABEL = {OPEN: "早盘突破", FAST: "强15分钟", SWING: "量能波段"}
DEST = swing.DEST / "588000_three_signals"
CAPITAL = 75000


@dataclass(frozen=True)
class Case:
    name: str
    legs: tuple = (OPEN, FAST, SWING)
    extra: int = 0
    cap: int = 0
    omit: tuple = ()
    start: str = source.START
    allow_intraday_holiday: bool = False
    no_add: bool = False
    skip_swing: tuple = ()
    fast_add: float = 0


def clock(instant):
    return str(instant)[:16]


def make_fill(code, time, side, qty, price, volume, reason):
    qty, volume = int(qty), int(volume)
    assert qty > 0 and volume > 0 and side in ("buy", "sell")
    signed = 1 if side == "sell" else -1
    return dict(code=str(code), time=clock(time), side=side, qty=qty, price=round(float(price), 8),
                volume=volume, reason=reason, fee=qty * 2, parts=ceil(qty / 50), excess=qty > volume,
                change=round(qty * (signed * float(price) * 10000 - 2), 6))


def finish_trade(leg, fund, direction, expiry, strike, budget, fills, expected, parent="", gain=None):
    buy = fills[0]
    assert buy["side"] == "buy" and all(order["side"] == "sell" for order in fills[1:])
    assert sum(order["qty"] for order in fills[1:]) == buy["qty"]
    assert all(prev["time"] <= nxt["time"] for prev, nxt in zip(fills, fills[1:]))
    assert 0 < -buy["change"] <= budget + 1e-6
    pnl = round(sum(order["change"] for order in fills), 6)
    assert isclose(pnl, expected, abs_tol=.001), (pnl, expected)
    day = buy["time"][:10]
    return dict(day=day, leg=leg, fund=fund, direction=direction, code=buy["code"],
                entry=buy["time"], exit=fills[-1]["time"], expiry=str(expiry)[:10],
                dte=swing.days(day, str(expiry)[:10]), strike=float(strike), qty=buy["qty"],
                budget=budget, cost=-buy["change"], pnl=pnl, reason=fills[-1]["reason"],
                parent=parent, old_pct=gain, fills=fills)


def record_swing(position):
    code = position["code"]
    orders = [make_fill(code, position["day"] + " 14:56", "buy", position["qty"],
                        (position["paid"] - 2) / 10000, position["volume"], "entry")]
    for sale in position["fills"]:
        orders.append(make_fill(code, sale["time"], "sell", sale["qty"], (sale["unit"] + 2) / 10000,
                                sale["volume"], sale["reason"]))
    return finish_trade(SWING, position["fund"], "call", position["expiry"], position["strike"],
                        position["budget"], orders, position["pnl"], position.get("parent", ""),
                        position.get("old_pct"))


def day_trade(session, signal, contracts, budget, case):
    trade, fills, reason = execution.simulate(signal, session.tapes, contracts, session.day15, session.daily,
                                             session.etf_open, budget, extra_bps=case.extra, cap=case.cap)
    if trade is None:
        assert not fills
        return None, reason
    if trade["open_contracts"] or trade["net_pnl"] is None:
        raise RuntimeError(f"Unresolved {session.day} {trade['option_code']} {reason}")
    orders = [make_fill(trade["option_code"], **{key: row[key] for key in
                        ("time", "side", "qty", "price", "volume", "reason")}) for row in fills]
    result = finish_trade(signal.leg, "main", signal.direction, trade["expiry"], trade["strike"],
                          budget, orders, trade["net_pnl"])
    assert result["entry"] > clock(signal.at) and result["exit"][:10] == session.day
    return result, ""


def fast_parent(active, signal, case, policy, log):
    if case.no_add or not case.fast_add or signal.leg != FAST or signal.direction != "call":
        return None, "波段持仓"
    if len(active) != 1 or active[0]["fund"] != "main" or active[0]["added"]:
        return None, "本轮已加仓"
    parent = active[0]
    age = signal.at - pd.Timestamp(parent["mark_time"])
    if parent["pending"] or not pd.Timedelta(0) < age <= pd.Timedelta(minutes=5):
        return None, "退出中或旧价过早"
    gain = 100 * (swing.sell(parent["mark"], policy) / parent["paid"] - 1)
    log.update(old_pct=gain, mark_time=parent["mark_time"], parent=parent["day"])
    if gain < case.fast_add:
        return None, "浮盈不足"
    return parent, ""


def run(case, sessions, contracts):
    policy = swing.Policy(qualified=True, exit_lead=3, fixed_main=True, slip=55 + case.extra,
                          per_minute=case.cap)
    cash = {"main": 50000, "add": 25000}
    daily, minute = swing.Drawdown(CAPITAL), swing.Drawdown(CAPITAL)
    active, waves, trades, decisions, curve = [], [], [], [], []
    for session in sessions:
        day = session.day
        if day < case.start:
            continue
        event = swing.SIGNALS.get(day) if SWING in case.legs else None
        signals = {signal.at.strftime("%H:%M"): signal for signal in session.signals if signal.leg in case.legs}
        assert len(signals) == sum(signal.leg in case.legs for signal in session.signals)
        started = bool(active)
        timeline = defaultdict(list)
        for item in active:
            for stamp, quote in swing.tape(item["code"], day).items():
                timeline[stamp].append((item, quote))
        for instant in signals:
            timeline[int(instant.replace(":", ""))]
        if event:
            for stamp in range(1455, 1460):
                timeline[stamp]
        new_main, plan = False, None
        pending_add = None
        addon_fills, addon_marks = defaultdict(list), {}
        addon_qty, addon_mark = 0, 0
        if case.fast_add and active and signals:
            for minute_index in range(570, 900):
                if minute_index < 690 or minute_index >= 780:
                    timeline[minute_index // 60 * 100 + minute_index % 60]
        for stamp in sorted(timeline):
            now = swing.stamp(day, stamp)
            if pending_add:
                parent, trigger, record = pending_add
                assert clock(trigger.at + pd.Timedelta(minutes=1)) == now
                pending_add = None
                if not parent["left"] or parent["pending"]:
                    record["result"] = "成交前主仓退出中"
                else:
                    order, reason = day_trade(session, trigger, contracts, min(25000, cash["add"]), case)
                    record["result"] = reason or "成交"
                    if order:
                        assert order["entry"] == now and not parent["added"]
                        order.update(fund="add", parent=parent["day"], old_pct=record["old_pct"])
                        record.update(code=order["code"], entry=now)
                        trades.append(order)
                        parent["added"] = True
                        for fill in order["fills"]:
                            addon_fills[fill["time"]].append(fill)
                        tape = session.tapes[order["code"]].loc[now:order["exit"]]
                        addon_marks = {clock(bar.Index): bar.close for bar in tape.itertuples()}
            signal = signals.get(now[11:])
            if signal:
                log = dict(time=now, leg=signal.leg, direction=signal.direction,
                           blocking=[item["day"] for item in active])
                if day in case.omit:
                    reason = "剔除日期"
                elif session.holiday and not case.allow_intraday_holiday:
                    reason = "长假前"
                elif new_main:
                    reason = "当日已开主仓"
                elif active:
                    parent, reason = fast_parent(active, signal, case, policy, log)
                    if parent:
                        pending_add = (parent, signal, log)
                elif addon_marks:
                    reason = "当日已加仓"
                else:
                    budget = min(50000, cash["main"])
                    order, reason = day_trade(session, signal, contracts, budget, case)
                    if order:
                        new_main = True
                        trades.append(order)
                        mark_day_trade(order, session, cash, minute, case.extra)
                        log.update(code=order["code"], entry=order["entry"])
                log["result"] = reason or "成交"
                decisions.append(log)
            for fill in addon_fills.pop(now, []):
                addon_qty += fill["qty"] * (1 if fill["side"] == "buy" else -1)
                cash["add"] += fill["change"]
                assert addon_qty >= 0 and cash["add"] >= 0
            if now in addon_marks:
                addon_mark = max(1, swing.tick(addon_marks[now]) * (10000 - case.extra) // 10000 - 3) - 2
            for item, quote in timeline[stamp]:
                if item["left"]:
                    swing.process(item, policy, cash, day, stamp, *quote)
            active = [item for item in active if item["left"]]
            if event and stamp == 1455:
                plan, reason = swing.entry_plan(event, active, cash, policy, started)
                if new_main:
                    reason = "当日已开主仓"
                if addon_marks:
                    reason = "当日已加仓"
                if day in case.omit:
                    reason = "剔除日期"
                if day in case.skip_swing and not reason:
                    reason = "波段环境过滤"
                if case.no_add and plan["fund"] == "add":
                    reason = "禁加仓"
                record = dict(time=day + " 14:56", leg=SWING, direction="call", blocking=plan["blocking"])
                if reason:
                    decisions.append(dict(**record, result=reason))
                    plan = None
            if plan and stamp == 1456:
                order, reason = swing.enter(plan, cash, policy)
                if order:
                    if order["fund"] == "add":
                        assert len(active) == 1 and active[0]["day"] == order["parent"] and order["old_pct"] >= 20
                        active[0]["added"] = True
                    else:
                        assert not active and not new_main
                    waves.append(order)
                    active.append(order)
                    record.update(code=order["code"], entry=now)
                    for later, quote in swing.tape(order["code"], day).items():
                        if later > stamp:
                            timeline[later].append((order, quote))
                decisions.append(dict(**record, result=reason or "成交"))
            if not new_main:
                minute.update(now, liquidation(active, cash, policy) + addon_qty * addon_mark)
        assert not pending_add and not addon_qty and not addon_fills
        assert all(item["mark_time"][:10] == day and day < item["expiry"] for item in active)
        assert min(cash.values()) >= -.0001
        equity = liquidation(active, cash, policy)
        curve.append(dict(day=day, equity=equity, drawdown=daily.update(day, equity), main=cash["main"],
                          reserve=cash["add"], held=sum(item["left"] for item in active)))
    assert not active
    trades.extend(record_swing(item) for item in waves)
    trades.sort(key=lambda trade: trade["entry"])
    reconcile(trades, cash, case)
    assert sum(row["result"] == "成交" for row in decisions) == len(trades)
    end = sum(cash.values())
    stats = dict(name=case.name, end=end, pnl=end-CAPITAL, ret=(end-CAPITAL)/750, count=len(trades),
                 wins=sum(trade["pnl"] > 0 for trade in trades), daily=daily.worst, minute=minute.worst,
                 balances=cash, days=len(curve), main_count=sum(trade["fund"] == "main" for trade in trades))
    for side in ("buy", "sell"):
        orders = [order for trade in trades for order in trade["fills"] if order["side"] == side]
        stats[side] = dict(count=len(orders), excess=sum(order["excess"] for order in orders),
                           split=sum(order["parts"] > 1 for order in orders))
    return dict(summary=stats, trades=trades, decisions=decisions, curve=curve)


def liquidation(active, cash, policy):
    return sum(cash.values()) + sum(item["left"] * swing.sell(item["mark"], policy) for item in active)


def mark_day_trade(order, session, cash, risk, extra):
    held = 0
    tape = session.tapes[order["code"]]
    executions = defaultdict(list)
    for fill in order["fills"]:
        executions[fill["time"]].append(fill)
    for bar in tape.loc[order["entry"]:order["exit"]].itertuples():
        stamp = clock(bar.Index)
        for fill in executions[stamp]:
            held += fill["qty"] * (1 if fill["side"] == "buy" else -1)
            cash["main"] += fill["change"]
            assert held >= 0 and cash["main"] >= -.0001
        mark = max(1, (swing.tick(bar.close) * (10000 - extra)) // 10000 - 3) - 2
        risk.update(stamp, sum(cash.values()) + held * mark)
    assert held == 0


def reconcile(trades, cash, case):
    main_dates = set()
    parents = set()
    streams = []
    for trade in trades:
        assert trade["leg"] in case.legs and trade["leg"] in LABEL
        if trade["fund"] == "main":
            assert trade["day"] not in main_dates
            main_dates.add(trade["day"])
        else:
            assert trade["leg"] == SWING or (trade["leg"] == FAST and case.fast_add
                                             and trade["old_pct"] >= case.fast_add)
            assert trade["parent"] not in parents
            parents.add(trade["parent"])
        for fill in trade["fills"]:
            streams.append((fill["time"], fill["side"] == "buy", trade, fill))
    audit = {"main": 50000, "add": 25000}
    positions = {}
    usage = Counter()
    for stamp, buy, trade, fill in sorted(streams, key=lambda row: row[0]):
        fund = trade["fund"]
        if buy:
            assert fund not in positions
            assert not positions if fund == "main" else positions["main"][0] == trade["parent"]
            assert isclose(trade["budget"], min(audit[fund], 50000 if fund == "main" else 25000))
            positions[fund] = (trade["day"], fill["qty"])
        else:
            day, qty = positions[fund]
            assert day == trade["day"] and qty >= fill["qty"]
            if qty == fill["qty"]:
                del positions[fund]
            else:
                positions[fund] = (day, qty-fill["qty"])
        audit[fund] += fill["change"]
        assert audit[fund] >= -.0001
        usage[stamp, trade["code"], fill["side"]] += fill["qty"]
    assert not positions and all(isclose(audit[fund], cash[fund], abs_tol=.001) for fund in audit)
    assert not case.cap or max(usage.values(), default=0) <= case.cap


def cases(sessions):
    dates = [item.day for item in sessions]
    return [
        Case("三信号组合"), Case("量能波段单跑", (SWING,)), Case("日内两信号", (OPEN, FAST)),
        Case("早盘突破单跑", (OPEN,)), Case("强15分钟单跑", (FAST,)),
        Case("组合不加仓", no_add=True), Case("每边另加1%滑点", extra=100),
        Case("每边另加2.5%滑点", extra=250), Case("每分钟50张", cap=50),
        Case("每边另加1%且每分钟50张", extra=100, cap=50),
        Case("每边另加1%且每分钟25张", extra=100, cap=25),
        Case("波段单跑，每边另加1%滑点", (SWING,), extra=100),
        Case("波段单跑，每边另加2.5%滑点", (SWING,), extra=250),
        Case("波段单跑，每边另加1%且每分钟50张", (SWING,), extra=100, cap=50),
        Case("波段单跑，每边另加1%且每分钟25张", (SWING,), extra=100, cap=25),
        Case("剔除2024年9月下旬至10月8日", omit=tuple(day for day in dates if "2024-09-20" <= day <= "2024-10-08")),
        Case("剔除2025年8月", omit=tuple(day for day in dates if day.startswith("2025-08"))),
        Case("长假前两日禁开", omit=tuple(dates[index-1] for index, item in enumerate(sessions)
                                         if index > 0 and item.holiday)),
        Case("日内允许长假前交易", allow_intraday_holiday=True),
        Case("仅2024年7月起", start="2024-07-01"),
    ]


def main():
    sessions, contracts, coverage = source.inputs()
    results = []
    for case in cases(sessions):
        result = run(case, sessions, contracts)
        stats = result["summary"]
        print(case.name, stats["count"], stats["pnl"], round(stats["ret"], 2),
              round(stats["daily"]["pct"], 2), round(stats["minute"]["pct"], 2), flush=True)
        results.append(result)
    control = results[1]["summary"]
    assert control["end"] == 330188 and control["count"] == 13
    best = max(results[0]["trades"], key=lambda trade: trade["pnl"])
    results.append(run(Case("跳过最大盈利开仓日", omit=(best["day"],)), sessions, contracts))
    DEST.mkdir(exist_ok=True)
    output = dict(coverage=coverage, results=results)
    (DEST / "replay.json").write_text(json.dumps(output, ensure_ascii=False, allow_nan=False,
                                                 default=lambda value: value.item()), encoding="utf-8")
    return output


if __name__ == "__main__":
    main()
