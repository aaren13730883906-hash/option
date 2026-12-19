"""Point-in-time market inputs and contract selection for the KCB strategy replay."""

from __future__ import annotations

import math
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

import backtest_v02_recent_intraday as legacy
import backtest_v10_opening_range_b as opening
from analyze_kcb_option_flow_signals import INTRADAY_CACHE, OPTION_FULL_ROOT
from build_generated_cyb_option_daily import bs_delta, bs_price


MINUTE = pd.Timedelta(minutes=1)
PRICE_COLUMNS = ["open", "high", "low", "close"]
BAR_COLUMNS = PRICE_COLUMNS + ["volume"]
AGGREGATION = dict(zip(BAR_COLUMNS, ["first", "max", "min", "last", "sum"]))
CONTRACTS = legacy.DATA_DIR / "合约信息" / "华夏上证科创板50ETF.csv"


@dataclass(frozen=True)
class Contract:
    code: str
    expiry: pd.Timestamp
    strike: float
    direction: str
    multiplier: int
    name: str


def load_contracts() -> dict[str, Contract]:
    columns = ["合约代码", "到期日", "行权价", "期权类型", "合约乘数", "合约名称"]
    raw = pd.read_csv(CONTRACTS, usecols=columns)
    contracts = {}
    for code, expiry, strike, direction, multiplier, name in raw[columns].itertuples(index=False, name=None):
        code = code.rsplit(".", 1)[-1]
        contract = Contract(code, pd.Timestamp(expiry), float(strike),
                            {"看涨": "call", "看跌": "put"}[direction], int(multiplier), name)
        if code in contracts and contracts[code] != contract:
            raise ValueError(f"Conflicting contract terms for {code}")
        contracts[code] = contract
    return contracts


def in_session(start: pd.DatetimeIndex):
    minute_of_day = start.hour * 60 + start.minute
    return ((570 <= minute_of_day) & (minute_of_day < 690)) | (
        (780 <= minute_of_day) & (minute_of_day < 900))


def minute_rows(raw: pd.DataFrame, *, end_labelled: bool) -> pd.DataFrame:
    columns = {
        "时间": "datetime", "开盘价": "open", "最高价": "high", "最低价": "low",
        "收盘价": "close", "成交量": "volume",
    }
    bars = raw.rename(columns=columns)[["datetime", *BAR_COLUMNS]].copy()
    bars["datetime"] = pd.to_datetime(bars["datetime"])
    if end_labelled:
        bars["datetime"] -= MINUTE
    bars = bars.set_index("datetime").sort_index()
    if bars.index.has_duplicates:
        raise ValueError(f"Duplicate minute rows on {bars.index[0]}")
    if not (bars.index == bars.index.floor("min")).all():
        raise ValueError("The source contains non-minute timestamps")
    bars = bars.loc[in_session(bars.index)]
    valid = (bars[PRICE_COLUMNS].gt(0).all(axis=1) & bars["volume"].ge(0)
             & bars["high"].ge(bars[["open", "close", "low"]].max(axis=1))
             & bars["low"].le(bars[["open", "close"]].min(axis=1)))
    return bars.loc[valid]


def volume_shares(volume: pd.Series, amount: pd.Series, price: pd.Series) -> pd.Series:
    ratio = amount / (volume * price)
    shares = volume.where(ratio.between(0.5, 2.0), volume * 100)
    return shares.where(ratio.between(0.5, 2.0) | ratio.between(50, 200) | volume.eq(0))


def load_daily_inputs() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    history = opening.load_etf_daily_history(legacy.ETF_DAILY_CSV, "588000")
    volume = volume_shares(history["etf_volume"], history["etf_amount"], history["etf_close"])
    daily = legacy.load_daily_direction("588000").set_index("trade_date")
    prior_ratio = (volume / volume.rolling(20).mean()).shift(1)
    prior_ratio.index = history["trade_date"].dt.strftime("%Y-%m-%d")
    daily["daily_ref_volume_ratio20"] = prior_ratio
    iv = pd.read_csv(legacy.MARKET_IV_CSV, dtype={"underlying_code": str})
    return history, daily, iv[iv["underlying_code"].eq("588000")].set_index("trade_date")


def completed_bars(bars: pd.DataFrame, minutes: int) -> pd.DataFrame:
    grouped = bars.resample(f"{minutes}min", closed="left", label="right")
    result = grouped.agg(AGGREGATION)
    return result.loc[grouped.size().eq(minutes)]


def load_etf(root: Path, sessions: list[str]) -> tuple[dict, dict, dict]:
    by_day, day_open, by_interval = {}, {}, []
    for date in sessions:
        raw = opening.load_etf_1m(root, date, "588000")
        if raw.empty:
            continue
        opening_print = raw.loc[raw["time"].eq("09:30"), "open"]
        first_minute = raw.loc[raw["time"].eq("09:31"), "open"]
        if not opening_print.empty or not first_minute.empty:
            day_open[date] = float((opening_print if not opening_print.empty else first_minute).iloc[0])
        raw["volume"] = volume_shares(raw["volume"], raw["amount"], raw["close"])
        bars = minute_rows(raw, end_labelled=True)
        bars = bars[bars.index.normalize() == pd.Timestamp(date)]
        by_day[date] = bars
        by_interval.append(completed_bars(bars, 15))
    if not by_interval or not any(len(frame) for frame in by_interval):
        raise RuntimeError(f"No complete 588000 15-minute bars under {root}")
    full = pd.concat(by_interval).sort_index()
    dates = full.index.strftime("%Y-%m-%d")
    times = full.index.strftime("%H:%M")
    expected = (full.index.hour * 60 + full.index.minute - 570
                - (full.index.hour >= 13) * 90) // 15
    day_cum = full.groupby(dates)["volume"].cumsum().where(
        full.groupby(dates).cumcount() + 1 == expected)
    prior_mean = day_cum.groupby(times).transform(lambda group: group.shift().rolling(20).mean())
    full["progress"] = day_cum / prior_mean
    full["ema5"] = full["close"].ewm(span=5, adjust=False).mean()
    full["ema20"] = full["close"].ewm(span=20, adjust=False).mean()
    full["ema20_slope"] = full["ema20"].diff()
    full["volume_ratio"] = full["volume"] / full["volume"].shift().rolling(5).mean()
    full["prev3_high"] = full["high"].shift().rolling(3).max()
    full["prev3_low"] = full["low"].shift().rolling(3).min()
    return by_day, day_open, dict(tuple(full.groupby(dates)))


class OptionArchive:
    def __init__(self, contracts: dict[str, Contract], *, allow_partial: bool = False):
        self.contracts = contracts
        self.allow_partial = allow_partial
        self.month = ""
        self.source = ""
        self.days = {}

    def load_month(self, month: str) -> None:
        self.month = month
        self.days = defaultdict(dict)
        archive = OPTION_FULL_ROOT / f"{month}.zip"
        folder = OPTION_FULL_ROOT / month
        if archive.is_file():
            self.source = "monthly_archive"
            with zipfile.ZipFile(archive) as bundle:
                for member in bundle.namelist():
                    code = Path(member).stem.removeprefix("SSE.")
                    if code in self.contracts:
                        with bundle.open(member) as handle:
                            self.add(code, pd.read_csv(handle), False)
        elif folder.is_dir():
            self.source = "monthly_archive"
            for path in folder.glob("SSE.*.csv"):
                code = path.stem.removeprefix("SSE.")
                if code in self.contracts:
                    self.add(code, pd.read_csv(path), False)
        elif self.allow_partial:
            self.source = "partial_cache"
            for path in sorted(INTRADAY_CACHE.glob(f"{month}-*_*_1m.csv")):
                code = path.name.split("_")[1]
                if code in self.contracts:
                    self.add(code, pd.read_csv(path), True)
        else:
            self.source = "missing_archive"

    def add(self, code: str, raw: pd.DataFrame, end_labelled: bool) -> None:
        bars = minute_rows(raw, end_labelled=end_labelled)
        for date, day in bars.groupby(bars.index.strftime("%Y-%m-%d")):
            self.days[date][code] = day


def intraday_greeks(price: float, spot: float, contract: Contract, signal: pd.Timestamp):
    expiry_close = contract.expiry + pd.Timedelta(hours=15)
    days = (expiry_close - signal) / pd.Timedelta(days=1)
    if not all(math.isfinite(value) and value > 0 for value in (price, spot, days, contract.strike)):
        return None
    rate = 0.02
    low, high = 0.01, 3.0
    args = (spot, contract.strike, rate)
    lower = bs_price(*args, low, days, contract.direction)
    upper = bs_price(*args, high, days, contract.direction)
    if not lower <= price <= upper:
        return None
    for _ in range(30):
        middle = (low + high) / 2
        if bs_price(*args, middle, days, contract.direction) < price:
            low = middle
        else:
            high = middle
    iv = (low + high) / 2
    return iv, bs_delta(*args, iv, days, contract.direction), float(days)


def select_candidates(tapes, contracts, signal, direction, leg, spot, etf_open, counts):
    put_reversal = leg == "put_reversal_0945"
    end = signal - MINUTE
    known = []
    for code, bars in tapes.items():
        contract = contracts[code]
        dte = (contract.expiry - signal.normalize()).days
        month_offset = (contract.expiry.year - signal.year) * 12 + contract.expiry.month - signal.month
        if (contract.direction != direction or dte < 0 or contract.multiplier != 10000
                or (not put_reversal and (not 10 <= dte <= 35 or month_offset not in (0, 1)))
                or bars.index[0] > end):
            continue
        known.append((code, dte, bars))
    if put_reversal:
        known.sort(key=lambda item: (abs(contracts[item[0]].strike - etf_open),
                                     contracts[item[0]].strike, item[0]))
        known = known[:3]

    candidates = []
    for code, dte, bars in known:
        if end not in bars.index:
            counts["missing_signal_option_minute"] += 1
            continue
        past = bars.loc[:end]
        last = past.iloc[-1]
        if last["volume"] <= 0:
            counts["no_option_trade_at_signal"] += 1
            continue
        price = float(last["close"])
        window = past.loc[signal - 15 * MINUTE:]
        volume15 = float(window["volume"].sum())
        if put_reversal and (price < 0.03 or volume15 < 1000 or len(window) != 15):
            continue
        contract = contracts[code]
        greek = intraday_greeks(price, spot, contract, signal)
        if greek is None:
            counts["iv_unavailable"] += 1
            continue
        iv, delta, remaining_days = greek
        lower, upper = (0.45, 0.60) if put_reversal else (0.35, 0.65)
        max_iv = 0.90 if leg == "strong_15m_fallback" and direction == "put" else 0.70
        if not lower <= abs(delta) <= upper or (not put_reversal and not 0.20 <= iv <= max_iv):
            continue
        candidates.append(dict(
            option_code=code, contract_id=f"588000_{code}", contract_symbol=contract.name,
            strike=contract.strike, expiry=contract.expiry, multiplier=contract.multiplier,
            dte=dte, remaining_days=remaining_days, delta=delta, implied_volatility=iv,
            signal_option_price=price, option_quote_available_at=signal, volume15=volume15,
            cum_volume=float(past["volume"].sum()), momentum15=price / float(window.iloc[0]["open"]) - 1,
        ))
    if put_reversal:
        return sorted(candidates, key=lambda row: (-row["momentum15"], row["option_code"]))

    candidates.sort(key=lambda row: (-row["cum_volume"], row["option_code"]))
    ranked = []
    for candidate in candidates[:3]:
        past = tapes[candidate["option_code"]].loc[:end]
        interval = 5 if leg == "opening_primary" else 15
        periods = completed_bars(past, interval)
        if periods.empty or (interval == 15 and periods.index[-1] != signal):
            continue
        if interval == 5:
            trend = periods["close"]
            fast = trend.ewm(span=5, adjust=False).mean()
            if len(fast) < 2 or not (trend.iloc[-1] > fast.iloc[-1] > fast.iloc[-2]):
                continue
            baseline = fast.iloc[-1]
        else:
            trend = pd.concat([pd.Series([past.iloc[0]["open"]]), periods["close"]], ignore_index=True)
            fast = trend.ewm(span=5, adjust=False).mean().iloc[-1]
            baseline = trend.ewm(span=20, adjust=False).mean().iloc[-1]
            if not trend.iloc[-1] > fast > baseline:
                continue
            if direction == "call":
                momentum_ok, _ = legacy.fallback_option_momentum_ok(
                    past.reset_index(), end, direction, 8, 3, 0.08, 0.70)
                if not momentum_ok:
                    continue
        candidate["option_trend_strength"] = max(float(trend.iloc[-1] / baseline - 1), 0.0)
        ranked.append(candidate)
    return legacy.score_option_candidates(ranked)
