"""Cross-day KCB option replay with a shared cash account.

Read-only research script. It never sends orders. The signal clocks, contract
selection and price-triggered exits are fixed in advance; this script only
applies account cash, quantity caps and the current-month Put comparison.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAILY = DATA / "etf_daily_588000_588080.csv"
OPTIONS = DATA / "科创板 1 分钟数据（全）" / "华夏上证科创板50ETF"
CONTRACTS = DATA / "合约信息" / "华夏上证科创板50ETF.csv"
LISTINGS = DATA / "raw_cache" / "risk_indicator_sse"
ETF_1M = Path(
    "D:/A股数据/基金_分钟数据/ETF_分钟数据/1分钟_按月归档"
)

SLIP = 0.0055
PRESSURE_SLIP = 0.0075
FEE = 2.0
MAX_QUANTITY = 40
MAX_PREMIUM = 50_000.0
MIN_CURRENT_DTE = 13


@dataclass(frozen=True)
class Contract:
    expiry: str
    strike: float
    direction: str
    multiplier: int


@dataclass
class Trade:
    side: str
    date: str
    code: str
    expiry: str
    entry: datetime
    entry_price: float
    bars: list[tuple[datetime, float, int]]
    intrinsic: float
    multiplier: int
    signal: str
    entry_volume: int
    valuation: str


def load_close() -> pd.Series:
    daily = pd.read_csv(DAILY)
    rows = daily[daily["underlying_code"].eq(588000)].sort_values("trade_date")
    return rows.set_index("trade_date")["etf_close"]


@lru_cache(None)
def etf_prices(date: str) -> dict[str, float]:
    path = ETF_1M / date[:7] / (date.replace("-", "") + "_1min.zip")
    with zipfile.ZipFile(path) as archive, archive.open("588000.SH.csv") as handle:
        return {
            row[0][11:16]: float(row[4])
            for row in csv.reader(
                io.TextIOWrapper(handle, encoding="utf-8-sig", errors="replace")
            )
            if row and row[0][:4].isdigit()
        }


@lru_cache(None)
def listing(date: str) -> dict[str, str]:
    path = LISTINGS / (date.replace("-", "") + ".csv")
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
        return {
            row["SECURITY_ID"]: row["CONTRACT_ID"]
            for row in csv.DictReader(handle)
            if row["CONTRACT_ID"].startswith("588000")
        }


@lru_cache(None)
def option_tape(code: str, month: str) -> dict[str, list[tuple[datetime, float, int]]]:
    archive_path = OPTIONS / f"{month}.zip"
    member = f"SSE.{code}.csv"
    if not archive_path.is_file():
        return {}
    with zipfile.ZipFile(archive_path) as archive:
        if member not in archive.NameToInfo:
            return {}
        with archive.open(member) as handle:
            bars = defaultdict(list)
            for row in csv.DictReader(io.TextIOWrapper(handle, encoding="utf-8-sig")):
                minute = row["datetime"][11:16]
                if not ("09:30" <= minute <= "11:29" or "13:00" <= minute <= "14:59"):
                    continue
                price, volume = float(row["close"]), int(float(row["volume"]))
                if price > 0 and volume > 0:
                    bars[row["datetime"][:10]].append(
                        (datetime.fromisoformat(row["datetime"]), price, volume)
                    )
            return dict(bars)


def load_contracts() -> dict[str, Contract]:
    with CONTRACTS.open(encoding="utf-8-sig", newline="") as handle:
        return {
            row[0].split(".")[1]: Contract(
                row[3], float(row[5]), row[6], int(float(row[10]))
            )
            for row in csv.reader(handle)
            if row[0].startswith("SSE.")
        }


def expiry_rank(contracts: dict[str, Contract], date: str, months: int, listed: str) -> str | None:
    expiries = sorted(
        {
            contract.expiry
            for code in listing(listed)
            if (contract := contracts.get(code)) and contract.expiry >= date
        }
    )
    return expiries[months - 1] if len(expiries) >= months else None


def choose(
    contracts: dict[str, Contract],
    listed: str,
    side: str,
    spot: float,
    expiry: str,
) -> str | None:
    direction = 1 if side == "Call" else -1
    candidates = []
    for code, identifier in listing(listed).items():
        contract = contracts.get(code)
        if contract is None or contract.expiry != expiry or contract.direction != (
            "看涨" if side == "Call" else "看跌"
        ):
            continue
        if not math.isclose(contract.strike, int(identifier[12:17]) / 1000):
            continue
        distance = round(direction * (spot - contract.strike), 8)
        if distance <= 0:
            continue
        candidates.append((distance, identifier[11] != "M", code))
    return min(candidates)[2] if candidates else None


def replay_trade(
    trade: Trade, quantity: int, slip: float, participation: float | None, used: Counter
) -> list[tuple[datetime, float, int, str]]:
    """Return modeled exit fills and any terminal valuation.

    A completed bar sets a pending exit; the next traded bar supplies the
    estimate. This is deliberately identical to the research replay.
    """
    paid = trade.entry_price * (1 + slip) * trade.multiplier + FEE
    hard, be, activate, gap = (
        (-0.35, 0.35, 0.80, 0.40)
        if trade.side == "Call"
        else (-0.25, 0.25, 0.50, 0.30)
    )
    peak = -math.inf
    remaining = quantity
    pending = None
    exits = []
    for stamp, price, volume in trade.bars:
        net = (price * (1 - slip) * trade.multiplier - FEE) / paid - 1
        if pending is not None:
            key = (trade.code, stamp)
            filled = min(remaining, max(0, int(volume * participation) - used[key])) if participation else remaining
            if filled:
                exits.append((stamp, price, filled, pending))
                remaining -= filled
                if participation:
                    used[key] += filled
            if remaining <= 0:
                break
            continue
        peak = max(peak, net)
        floor = max(
            hard,
            0.0 if peak >= be - 1e-12 else hard,
            peak - gap if peak >= activate - 1e-12 else hard,
        )
        if net <= floor + 1e-12:
            pending = "hard" if floor == hard else "BE" if floor == 0 else "trail"
        elif trade.side == "Put" and peak >= 0.50 - 1e-12:
            pending = "target"
    if remaining:
        expires = trade.valuation == trade.expiry
        price = trade.intrinsic if expires else (trade.bars[-1][1] if trade.bars else trade.entry_price)
        stamp = datetime.fromisoformat(trade.valuation + " 15:00")
        exits.append((stamp, price, remaining, "expiry" if expires else "end_mark"))
    return exits


def build_trades(
    sessions: list[str], close: pd.Series, until: str = "2026-06-30",
    *, paired: bool = False, switch: bool = False, signal_masks: dict[str, pd.Series] | None = None
) -> tuple[list[Trade], list[dict]]:
    contracts = load_contracts()
    if signal_masks is None:
        ma = pd.concat([close.rolling(n).mean() for n in (5, 10, 20)], axis=1)
        signal_masks = {
            "Call": close.pct_change().ge(0.03),
            "Put": ma.lt(close, axis=0).all(axis=1).shift(fill_value=False)
            & ma.gt(close, axis=0).all(axis=1),
        }
    out, skipped = [], []
    for side, mask in signal_masks.items():
        clock = "09:45" if side == "Call" else "09:31"
        first, last = ("09:46", "09:49") if side == "Call" else ("09:32", "09:35")
        for index, signal in enumerate(sessions[:-1]):
            date = sessions[index + 1]
            if date > until or not mask.loc[signal]:
                continue
            spot = etf_prices(date)[clock]
            if side == "Call" and spot < close.loc[signal] * 0.9975 - 1e-12:
                continue
            listed = date if paired else signal
            expiry = expiry_rank(contracts, date, 2, listed)
            if switch and side == "Put":
                front = expiry_rank(contracts, date, 1, listed)
                if front and sum(date < day < front for day in sessions) >= MIN_CURRENT_DTE:
                    expiry = front
            if expiry is None or (paired and expiry > until):
                skipped.append({"side": side, "date": date, "reason": "expiry censored"})
                continue
            code = choose(contracts, listed, side, spot, expiry)
            if code is None:
                skipped.append({"side": side, "date": date, "reason": "no contract"})
                continue
            contract = contracts[code]
            days = [day for day in sessions if date <= day <= min(expiry, until)]
            paths = [option_tape(code, day[:7]).get(day, []) for day in days]
            entry = next(
                (
                    bar
                    for bar in paths[0]
                    if first <= bar[0].strftime("%H:%M") <= last
                ),
                None,
            )
            if entry is None or (paired and not all(paths)):
                skipped.append({"side": side, "date": date, "reason": "missing minutes"})
                continue
            bars = [bar for path in paths for bar in path]
            intrinsic = max(
                0.0,
                (1 if side == "Call" else -1)
                * (close.loc[expiry] - contract.strike),
            ) if expiry <= until else 0.0
            out.append(
                Trade(
                    side=side,
                    date=date,
                    code=code,
                    expiry=expiry,
                    entry=entry[0],
                    entry_price=entry[1],
                    bars=[bar for bar in bars if bar[0] > entry[0]],
                    intrinsic=intrinsic,
                    multiplier=contract.multiplier,
                    signal=signal,
                    entry_volume=entry[2],
                    valuation=days[-1],
                )
            )
    return sorted(out, key=lambda trade: trade.entry), skipped


def cash_replay(
    trades, sessions, capital, slip, participation=None, legacy_cap=False, *,
    exit_model=replay_trade,
):
    cash = capital
    invested = peak_invested = 0.0
    pending = []
    ledger, rejected = [], []
    used = Counter()
    changes = defaultdict(float)
    for trade in trades:
        remaining_events = []
        for stamp, proceeds, basis in pending:
            if stamp < trade.entry:
                cash += proceeds
                invested -= basis
            else:
                remaining_events.append((stamp, proceeds, basis))
        pending = remaining_events
        premium = trade.entry_price * trade.multiplier
        paid = premium * (1 + slip) + FEE
        quantity = min(MAX_QUANTITY, int(MAX_PREMIUM / (premium if legacy_cap else paid)),
                       int(max(0, cash) / paid))
        if participation:
            key = (trade.code, trade.entry)
            quantity = min(quantity, max(0, int(participation * trade.entry_volume) - used[key]))
            used[key] += quantity
        if quantity == 0:
            rejected.append(trade.date)
            continue
        exits = exit_model(trade, quantity, slip, participation, used)
        cost = quantity * paid
        cash -= cost
        invested += cost
        peak_invested = max(peak_invested, invested)
        fills_by_day = defaultdict(list)
        proceeds_total = 0.0
        for stamp, price, size, reason in exits:
            unit = (price * trade.multiplier if reason == "expiry" else
                    max(0.0, price * trade.multiplier * (1 - slip) - FEE))
            proceeds = size * unit
            proceeds_total += proceeds
            pending.append((stamp, proceeds, size * paid))
            fills_by_day[stamp.date().isoformat()].append((size, proceeds))
        last_day = exits[-1][0].date().isoformat()
        marks = {trade.date: trade.entry_price}
        for stamp, price, _ in trade.bars:
            if stamp > exits[-1][0]:
                break
            marks[stamp.date().isoformat()] = price
        previous_value = realized_cash = 0.0
        remaining = quantity
        mark = trade.entry_price
        for day in sessions:
            if trade.date <= day <= last_day:
                mark = marks.get(day, mark)
                for size, proceeds in fills_by_day[day]:
                    remaining -= size
                    realized_cash += proceeds
                value = realized_cash + remaining * max(0, mark * trade.multiplier * (1-slip) - FEE) - cost
                changes[day] += value - previous_value
                previous_value = value
        assert remaining == 0 and cash >= -1e-6
        ledger.append(dict(side=trade.side, date=trade.date, signal=trade.signal, code=trade.code,
                           expiry=trade.expiry, entry=trade.entry, entry_price=trade.entry_price,
                           quantity=quantity, invested=cost, pnl=proceeds_total-cost,
                           exit=exits[-1][0], reason=exits[-1][3], fills=exits))
    equity = peak = capital
    drawdown = 0.0
    curve = {}
    for day in sessions:
        equity += changes[day]
        peak = max(peak, equity)
        drawdown = max(drawdown, 1-equity/peak)
        curve[day] = round(equity, 2)
    pnl = sum(row["pnl"] for row in ledger)
    assert abs(equity-capital-pnl) < 1e-5
    assert abs(cash+sum(event[1] for event in pending)-equity) < 1e-5
    closed = [row for row in ledger if row["reason"] != "end_mark"]
    summary = dict(trades=len(ledger), closed=len(closed), wins=sum(row["pnl"] > 0 for row in closed),
                   pnl=round(pnl, 2), return_pct=round(100*pnl/capital, 2), eod_drawdown_pct=round(100*drawdown, 2),
                   peak_invested=round(peak_invested, 2), skipped_capacity=len(rejected),
                   calls=round(sum(r["pnl"] for r in ledger if r["side"]=="Call"), 2),
                   puts=round(sum(r["pnl"] for r in ledger if r["side"]=="Put"), 2))
    return dict(summary=summary, ledger=ledger, equity=curve, rejected=rejected)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capital", type=float, default=200_000)
    parser.add_argument("--until", default="2026-06-30")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    close = load_close()
    sessions = close.index.tolist()
    dates = [day for day in sessions if day <= args.until]
    if not dates or args.until > "2026-06-30" or args.capital <= 0:
        parser.error("Select a supported date through 2026-06-30 and positive capital.")
    result = {}
    for label, paired, switch in (("legacy", True, False), ("next", False, False), ("switch", False, True)):
        trades, skipped = build_trades(sessions, close, args.until, paired=paired, switch=switch)
        cases = [("base", args.capital, SLIP, None), ("stress", args.capital, PRESSURE_SLIP, None)]
        if not paired:
            cases.extend([("volume10", args.capital, SLIP, 0.10),
                          ("volume10stress", args.capital, PRESSURE_SLIP, 0.10),
                          ("100k", 100000, SLIP, 0.10), ("150k", 150000, SLIP, 0.10)])
        for case, capital, slip, participation in cases:
            name = label+"_"+case
            replay = cash_replay(trades, dates, capital, slip, participation, legacy_cap=paired)
            replay.update(skipped=skipped, capital=capital, slip=slip, participation=participation)
            result[name] = replay
            print(name, replay["summary"])
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), "utf-8")


if __name__ == "__main__":
    main()
