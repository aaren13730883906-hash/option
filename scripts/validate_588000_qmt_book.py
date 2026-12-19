"""Compare archived QMT snapshots with orders from the fixed-ticket research replay."""

from dataclasses import replace
import json

import numpy as np
import pandas as pd

import replay_588000_drawdown as replay


NAME = "588000_fixed_ticket_qmt_validation"
CASE = "高位过滤＋提前3日＋定额不入金"
SIDES = ("ask", "bid")
LEVELS = {side: [f"{side}{level}" for level in range(1, 6)] for side in SIDES}
DEPTH = [f"{level}_{field}" for side in SIDES for level in LEVELS[side] for field in ("px", "vol")]
FIELDS = ["recv_time", "recv_ms", "quote_time", "phase", "option_type", "multiplier",
          "code", "strike", "underlying_last", "expiry", "dte", "tick_ok", *DEPTH]


def books():
    root = replay.market.DATA / "book_probe"
    selected = []
    raw_rows = 0
    for file in sorted(root.glob("*/book_*.csv")):
        frame = pd.read_csv(file, usecols=FIELDS, dtype={"quote_time": str, "code": str})
        raw_rows += len(frame)
        rows = frame.loc[frame.option_type.eq("CALL") & frame.multiplier.eq(10000)
                         & frame.phase.isin(["continuous_am", "continuous_pm"])].copy()
        if rows.empty:
            continue
        rows["run"] = file.parent.name
        selected.append(rows)
    calls = pd.concat(selected, ignore_index=True)
    calls["day"] = calls.recv_time.str[:10]
    calls["clock"] = calls.recv_time.str[11:16]
    calls["minute"] = calls.clock.str[:2].astype(int) * 60 + calls.clock.str[3:].astype(int)
    calls["received"] = pd.to_datetime(calls.recv_time) + pd.to_timedelta(calls.recv_ms, unit="ms")
    calls["moneyness"] = (calls.underlying_last - calls.strike) / calls.underlying_last
    calls["distance"] = (calls.underlying_last - calls.strike).round(3)
    calls["mid"] = (calls.ask1_px + calls.bid1_px) / 2
    groups = ["run", "day", "code", "phase"]
    initial = calls.groupby([*groups, "quote_time"], sort=False).received.transform("min")
    freeze = (calls.received - initial).dt.total_seconds()
    calls["good"] = (calls.tick_ok.eq(1) & calls.bid1_px.gt(0) & calls.bid1_vol.gt(0)
                     & calls.ask1_px.gt(calls.bid1_px) & calls.ask1_vol.gt(0) & calls.dte.ge(0)
                     & freeze.le(5)
                     & calls.quote_time.str[:8].eq(calls.day.str.replace("-", "", regex=False)))
    calls = calls.sort_values("received")
    next_columns = ["received", "good", "quote_time", *DEPTH]
    following = calls.groupby(groups, sort=False)[next_columns].shift(-1).add_prefix("next_")
    calls = calls.join(following)
    calls["delay"] = (calls.next_received - calls.received).dt.total_seconds()
    calls["has_next"] = calls.delay.between(0.7, 3.5) & calls.next_good.eq(True)
    good = calls[calls.good].drop_duplicates(["code", "quote_time"])
    return raw_rows, calls, good


def depth(rows, side, prefix=""):
    prices = rows[[f"{prefix}{level}_px" for level in LEVELS[side]]].to_numpy()
    sizes = rows[[f"{prefix}{level}_vol" for level in LEVELS[side]]].to_numpy()
    sizes = np.where((prices > 0) & (sizes > 0), sizes, 0)
    return np.where(sizes > 0, prices, 0), sizes


def metrics(rows, side, target):
    result = dict(frames=len(rows), days=int(rows.day.nunique()))
    if rows.empty:
        return result
    mid = rows.mid.to_numpy()
    sizes_requested = np.broadcast_to(target, len(rows))
    assert np.all(sizes_requested > 0)
    prices, sizes = depth(rows, side)
    prior = sizes.cumsum(axis=1) - sizes
    trades = np.minimum(np.maximum(sizes_requested[:, None] - prior, 0), sizes)
    full = sizes.sum(axis=1) >= sizes_requested
    direction = 1 if side == "ask" else -1
    costs = direction * ((prices * trades).sum(axis=1) / sizes_requested / mid - 1) * 10000
    result.update(target=f"{sizes_requested.min()}–{sizes_requested.max()}", depth=float(full.mean()),
                  vwap55=float((full & (costs <= 55 + 1e-8)).mean()),
                  p50=float(np.median(costs[full])) if full.any() else None,
                  p90=float(np.quantile(costs[full], .9)) if full.any() else None)
    for cost in (55, 150, 300):
        limit = mid[:, None] * (1 + direction * cost / 10000)
        usable = (direction * (prices - limit) <= 1e-10)
        result[f"limit{cost}"] = float(((sizes * usable).sum(axis=1) >= sizes_requested).mean())
    next_rows = rows.has_next.to_numpy()
    result["next_frames"] = int(next_rows.sum())
    if next_rows.any():
        prices, sizes = depth(rows.loc[next_rows], side, "next_")
        original_limit = mid[next_rows, None] * (1 + direction * 150 / 10000)
        passes = (sizes * (direction * (prices - original_limit) <= 1e-10)).sum(axis=1)
        result["next150"] = float((passes >= sizes_requested[next_rows]).mean())
        result["next_changed"] = float(rows.loc[next_rows, "quote_time"].ne(rows.loc[next_rows, "next_quote_time"]).mean())
    return result


def historical_matches(account, good):
    matches = []
    for trade in account["trades"]:
        entry = dict(time=trade["day"] + " 14:56", qty=trade["qty"], volume=trade["volume"], reason="开仓")
        for order in [entry, *trade["fills"]]:
            instant = order["time"]
            dte = replay.days(instant[:10], trade["expiry"])
            spot = replay.underlying_close(instant)
            position = (spot - trade["strike"]) / spot
            hour, minute = map(int, instant[-5:].split(":"))
            minute_number = hour * 60 + minute
            buy = order["reason"] == "开仓"
            time_match = good.minute.eq(minute_number) if buy else good.minute.sub(minute_number).abs().le(3)
            found = good.loc[time_match & good.dte.sub(dte).abs().le(3)
                             & good.moneyness.sub(position).abs().le(.03)]
            result = metrics(found, "ask" if buy else "bid", order["qty"])
            matches.append(dict(time=instant, reason=order["reason"], entry=trade["day"], code=trade["code"],
                                qty=order["qty"], volume=order["volume"], dte=dte, position=position,
                                sample_days=sorted(found.day.unique()), **result))
    return matches


def assess():
    raw, calls, good = books()
    assert not good.empty
    account = json.loads((replay.DEST / f"{replay.NAME}.json").read_text(encoding="utf-8"))[CASE]["added"]
    assert account["summary"]["end"] == 330188
    similar = good[good.distance.gt(.075) & good.distance.le(.125)]
    cohorts = []
    for clock, start, end in (("开盘 15 分钟", "09:30", "09:44"), ("尾盘退出", "14:50", "14:56"),
                              ("开仓分钟", "14:56", "14:56")):
        for name, lower, upper in (("0–1", 0, 1), ("2–24", 2, 24), ("25–35", 25, 35), ("36+", 36, 1000)):
            group = similar.loc[similar.clock.between(start, end) & similar.dte.between(lower, upper)]
            if group.empty:
                cohorts.append(dict(clock=clock, term=name, side="—", order="—", frames=0, days=0))
                continue
            for side, amounts in (("ask", (25000, 50000)), ("bid", (25, 40, 50, 53))):
                for amount in amounts:
                    group_valid = group
                    target = amount
                    if side == "ask":
                        unit_budget = np.floor(group.mid.to_numpy() * 10500 + 1e-8) + replay.market.FEE
                        affordable = (amount / unit_budget).astype(int)
                        group_valid = group.loc[affordable > 0]
                        target = affordable[affordable > 0]
                    cohorts.append(dict(clock=clock, term=name, side=side, order=amount,
                                        **metrics(group_valid, side, target)))
    inventory = []
    for day, group in calls.groupby("day"):
        quality = good[good.day.eq(day)]
        inventory.append(dict(day=day, rows=len(group), first=group.clock.min(), last=group.clock.max(),
                              terms=sorted(map(int, group.dte.dropna().unique())),
                              good=len(quality), contracts=int(quality.code.nunique())))
    matches = historical_matches(account, good)
    history = {row["time"][:10] for row in matches}
    assert history.isdisjoint(calls.day.unique())
    stress = []
    base = replay.Policy(qualified=True, exit_lead=3, fixed_main=True)
    for title, policy in [("原定额", base), ("买55 / 卖150 bp", replace(base, exit_slip=150)),
                          ("买150 / 卖300 bp", replace(base, slip=150, exit_slip=300)),
                          ("买150 / 卖300 bp，50张/分钟", replace(base, slip=150, exit_slip=300, per_minute=50)),
                          ("买150 / 卖300 bp，25张/分钟", replace(base, slip=150, exit_slip=300, per_minute=25))]:
        run = replay.run(policy, True)
        detail = run["summary"]
        stress.append(dict(case=title, pnl=detail["pnl"], ret=detail["ret"], drawdown=detail["daily"]["pct"],
                           minute=detail["minute"]["pct"], count=detail["count"],
                           excess_buys=detail["buy_over"], excess_sells=detail["sell_over"]))
    return dict(raw=raw, inventory=inventory, cohorts=cohorts, matches=matches, stress=stress,
                recording=dict(expiry_skip=0, min_dte=0, expiry_count=2))


def rate(value):
    return "—" if value is None else f"{value:.1%}"


def report(data):
    inventory = [[row["day"], row["first"], row["last"], " / ".join(map(str, row["terms"])),
                  row["rows"], row["good"], row["contracts"]] for row in data["inventory"]]
    cohorts = [[row["clock"], row["term"], row["side"], row["order"], row["days"], row["frames"],
                row.get("target", "—"), rate(row.get("depth")), rate(row.get("vwap55")),
                rate(row.get("limit150")), rate(row.get("limit300")), row.get("next_frames", 0),
                rate(row.get("next150")), rate(row.get("next_changed")),
                f'{row["p90"]:.1f}' if row.get("p90") is not None else "—"] for row in data["cohorts"]]
    match_rows = [[row["time"], row["reason"], row["code"], row["dte"], f'{row["position"]:.1%}', row["qty"],
                   row["volume"], row["days"], row["frames"], rate(row.get("depth")), rate(row.get("vwap55")),
                   rate(row.get("limit150"))] for row in data["matches"]]
    stress = [[row["case"], row["count"], f'{row["pnl"]:,}', f'{row["ret"]:+.2f}%',
               f'{row["drawdown"]:.2f}%', f'{row["minute"]:.2f}%'] for row in data["stress"]]
    table = replay.table
    counts = [(label, [row for row in data["matches"] if (row["reason"] == "开仓") == buy])
              for label, buy in (("买入", True), ("卖出", False))]
    coverage = "，".join(f"{label} {sum(row['frames'] > 0 for row in rows)}/{len(rows)} 笔有相似快照"
                        f"（至少两天有样本 {sum(row['days'] >= 2 for row in rows)} 笔）" for label, rows in counts)
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>588000 定额回测与 QMT 盘口验证</title>
<style>body{{font:15px/1.7 'Segoe UI','Microsoft YaHei',sans-serif;background:#edf3f3;color:#183645;margin:0}}
main{{max-width:1360px;margin:auto;padding:3vw}}section{{background:white;padding:20px;margin:16px 0;border-radius:12px}}
h1,h2{{margin:0}}h2{{font-size:19px}}.scroll{{overflow:auto;max-height:63vh}}
table{{border-collapse:collapse;width:100%;white-space:nowrap;font-size:13px;font-variant-numeric:tabular-nums}}
td,th{{padding:8px;border-bottom:1px solid #dfe9e9;text-align:right}}th{{background:#e6efef;position:sticky;top:0}}
td:first-child,th:first-child{{text-align:left}}tr:hover{{background:#eff9f6}}a,strong{{color:#086856}}</style>
<main><h1>588000 定额回测与 QMT 盘口验证</h1>
<p>高位过滤＋到期前 3 个交易日退出 · 主仓最高 5 万元 · 加仓最高 2.5 万元 · 不追加本金</p>
<section><h2>逐笔匹配</h2><p><strong>{coverage}。历史成交日与 QMT 采集日没有重合。</strong></p>
<p>按真实订单张数，匹配剩余期限 ±3 个自然日、(ETF−行权价)/ETF ±3 个百分点。买入匹配同一钟点分钟 14:56，卖出匹配钟点 ±3 分钟。空白代表没有相似快照。五档足量为可见挂量测试，不代表当时的真实成交。快照数量不等于独立样本数量。</p>
{table(["时间","原因","历史合约","剩余天数","价内程度","张数","历史同分钟量","采样天数","快照","五档足量","均价≤55bp","限价≤150bp"], match_rows)}
</section><section><h2>认购五档压力测试</h2>
<p>使用 ETF 与行权价之差大于 0.075 元、不超过 0.125 元近似实值二档。买入张数按中间价上浮 5% 并按最小价位向下取整、每张 2 元反算。卖出使用指定张数。成本相对该时点中间价，统计不含手续费。限价覆盖仅纳入该价位之内的挂量。P90 成本只统计五档足量快照。</p>
<p>下一帧测试使用同一合约在 0.7–3.5 秒后的首次轮询，按原中间价固定 150bp 限价重新测量。只统计下一帧同样通过质量检查的配对。下一帧可能沿用同一条行情，表中列出报价时间变化占比。它衡量延迟下的账面深度，不模拟排队、撤单成交顺序或订单冲击。</p>
{table(["窗口","余天","侧","预算元/张数","日期数","快照","张数","五档足量","均价≤55bp","限价≤150bp","限价≤300bp","下一帧样本","下一帧150bp","下一帧更新","P90 bp"], cohorts)}
</section><section><h2>固定定额账户摩擦重放</h2>
<p>在原分钟数据上改变单边价格成本及可成交张数。25/50 张每分钟是用于敏感性分析的情景参数。成交代理超限会跳过，买量不足取消余单，卖量不足延后，后续信号和账户余额逐笔重算。</p>
{table(["场景","笔数","净利润","累计收益","最大日终回撤","最大分钟回撤"], stress)}
</section><section><h2>原始文件覆盖</h2>
<p>总读取 {data["raw"]:,} 行，包含 ETF、Call 和 Put。下表为连续竞价标准乘数 Call。报价同日、有效且买卖一档价量有效、卖价高于买价，报价冻结不超过 5 秒。主快照按代码与报价时间去重。</p>
{table(["日期","首个分钟","末个分钟","记录到的剩余天数","Call原始行","合格去重帧","合约数"], inventory)}
<p>下一轮可复用原 QMT 录制器，设置 EXPIRY_SKIP=0、MIN_DTE=0、EXPIRY_COUNT=2，保留近月与次月。重点补采剩 2–24 天的近月 Call，尤其是剩约 5 天的尾盘卖出盘口。保留实二开仓候选涨跌后落到更深实值的合约，覆盖 09:30 开盘及 14:50–14:56，盘中持续记录用于止盈止损检查。</p>
<p><a href="{NAME}.json">完整计算结果</a> · <a href="{replay.NAME}.html">定额回测报告</a></p></section></main></html>"""
    (replay.DEST / f"{NAME}.html").write_text(html, encoding="utf-8")
    (replay.DEST / f"{NAME}.json").write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    report(assess())
