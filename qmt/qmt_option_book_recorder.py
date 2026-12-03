# -*- coding: utf-8 -*-
"""Paste into a new QMT Python model and use Run on 588000.SH (1 minute).

Clock and output timestamps use Windows local time; use China Standard Time.
The QMT timer polls latest snapshots. See [OBR] logs for the session directory.
The default selection skips the front expiry and records the second and third
monthly expiries, with ATM +/- five strikes on each side.
"""

from __future__ import print_function

import csv
import datetime
import io
import math
import os
import time
import traceback
import uuid


BUILD_ID = "OPTION_BOOK_RECORDER_20261126_R3"
LOG_PREFIX = "[OBR]"
STATE = {}

# ---------------------------------------------------------------------------
# User configuration
# ---------------------------------------------------------------------------

UNDERLYING = "588000.SH"

# Absolute path first. If it cannot be created, the script falls back to
# C:\Users\<user>\qmt_book_probe. The resolved path is logged at init.
OUTPUT_DIR = "D:\\mt5\u7b56\u7565\\\u671f\u6743\u7b56\u7565\\\u671f\u6743\u7b56\u7565\\data\\book_probe"
FALLBACK_OUTPUT_DIR = os.path.join(os.path.expanduser("~"), "qmt_book_probe")

# Optional manual contract list. One code per line, for example 10011914.SHO.
# Used as a fallback when automatic discovery fails, and always merged in.
EXTRA_CODES = []

# Contract selection. The nearest expiry is skipped so the recorder keeps the
# second and third monthly expiries. MAX_DTE leaves a small calendar buffer so
# the third monthly expiry is not lost when it falls just beyond 90 days.
MIN_DTE = 30
MAX_DTE = 100
EXPIRY_SKIP = 1           # skip the nearest expiry
EXPIRY_COUNT = 2          # record the next N expiries
STRIKE_RANGE = 5          # ATM +/- N strikes, calls and puts
MAX_CODES = 80            # hard cap on sampled contracts

# Sampling cadence in seconds.
INTERVAL_NORMAL = 2.0
INTERVAL_ENTRY = 1.0
INTERVAL_TAIL = 1.0
ENTRY_WINDOW = ("09:30", "10:05")
TAIL_WINDOW = ("14:40", "15:00")

# Collection windows, inclusive. Lunch break is skipped.
COLLECT_WINDOWS = (("09:15", "11:30"), ("13:00", "15:00"))

REBALANCE_SECONDS = 300
RETRY_SECONDS = 15
HEARTBEAT_SECONDS = 60
FLUSH_EVERY_ROWS = 200
FLUSH_SECONDS = 5
MAX_ROWS_PER_DAY = 900000

BOOK_HEADER = [
    "sample_seq",
    "recv_time",
    "recv_ms",
    "quote_time",
    "quote_age_ms",
    "quote_changed",
    "quote_freeze_s",
    "phase",
    "kind",
    "code",
    "name",
    "last",
    "pre_close",
    "open",
    "high",
    "low",
    "volume",
    "amount",
    "stock_status",
    "open_interest",
    "tick_ok",
    "bid_levels_n",
    "ask_levels_n",
]
for _side in ("bid", "ask"):
    for _level in range(1, 6):
        BOOK_HEADER.append("%s%d_px" % (_side, _level))
        BOOK_HEADER.append("%s%d_vol" % (_side, _level))
BOOK_HEADER.extend(
    [
        "bid_total5",
        "ask_total5",
        "spread",
        "mid",
        "strike",
        "expiry",
        "option_type",
        "dte",
        "multiplier",
        "underlying_last",
        "selection_ref_price",
        "atm_strike",
        "strike_distance",
    ]
)

CONTRACT_HEADER = [
    "event",
    "recv_time",
    "code",
    "name",
    "option_type",
    "strike",
    "expiry",
    "dte",
    "multiplier",
    "atm_strike",
    "strike_distance",
    "reason",
]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def safe_float(value, default=None):
    try:
        if value is None:
            return default
        text = str(value).strip()
        if text == "":
            return default
        number = float(text)
        return number if math.isfinite(number) else default
    except Exception:
        return default


def safe_int(value, default=0):
    number = safe_float(value, None)
    if number is None:
        return default
    try:
        return int(number)
    except Exception:
        return default


def safe_text(value, default=""):
    if value is None:
        return default
    try:
        return str(value).strip()
    except Exception:
        return default


def read_key(row, keys):
    if not isinstance(row, dict):
        return None
    for key in keys:
        value = row.get(key)
        if value is not None and value != "":
            return value
    lower = {}
    for key, value in row.items():
        lower[str(key).lower()] = value
    for key in keys:
        found = lower.get(str(key).lower())
        if found is not None:
            return found
    return None


def first_positive(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            number = safe_float(item)
            if number is not None and number > 0:
                return number
        return None
    number = safe_float(value)
    if number is not None and number > 0:
        return number
    return None


def level_values(row, keys):
    raw = read_key(row, keys)
    if isinstance(raw, (list, tuple)):
        values = [safe_float(value) for value in raw[:5]]
        return values + [None] * (5 - len(values))
    values = []
    for level in range(1, 6):
        numbered = read_key(row, ["%s%d" % (key, level) for key in keys])
        values.append(safe_float(raw if level == 1 and numbered is None else numbered))
    return values


def side_levels(row, side):
    if not row:
        return [(None, None)] * 5
    alias = "buy" if side == "bid" else "sell"
    prices = level_values(row, [side + "Price", side + "_price", side, alias + "Price"])
    volumes = level_values(row, [side + "Vol", side + "_vol", side + "Volume", alias + "Vol"])
    return list(zip(prices, volumes))


def valid_level(level):
    price, volume = level
    return price is not None and price > 0 and volume is not None and volume > 0


def unwrap_tick(raw, code):
    if not isinstance(raw, dict):
        return None
    symbol, _, market = code.partition(".")
    candidates = [code, symbol]
    if market == "SHO":
        candidates.append(symbol + ".SH")
    for candidate in candidates:
        value = raw.get(candidate)
        if isinstance(value, dict) and value:
            return value
    for key in ("tick", "data", "ticks"):
        nested = raw.get(key)
        if isinstance(nested, dict):
            for candidate in candidates:
                value = nested.get(candidate)
                if isinstance(value, dict) and value:
                    return value
    return None


def quote_timestamp(row):
    value = read_key(
        row,
        ["timetag", "time", "time_str", "datetime", "tradeTime", "ticktime"],
    )
    text = safe_text(value)
    if not text:
        return "", None
    if " " in text:
        pattern = "%Y-%m-%d %H:%M:%S" if "-" in text else "%Y%m%d %H:%M:%S"
        if "." in text:
            pattern += ".%f"
    elif len(text) == 14 and text.isdigit():
        pattern = "%Y%m%d%H%M%S"
    else:
        pattern = None
    if pattern:
        try:
            return text, datetime.datetime.strptime(text, pattern).timestamp()
        except (OSError, OverflowError, ValueError):
            return text, None
    number = safe_float(value, None)
    if number is not None and 1e12 <= number < 1e13:
        return text, number / 1000.0
    if number is not None and 1e9 <= number < 1e10:
        return text, number
    return text, None


def phase_of(time_text):
    if "09:15" <= time_text < "09:25":
        return "opening_auction"
    if "09:25" <= time_text < "09:30":
        return "pre_open"
    if "09:30" <= time_text < "11:30":
        return "continuous_am"
    if time_text == "11:30":
        return "morning_close"
    if "11:30" <= time_text < "13:00":
        return "lunch_break"
    if "13:00" <= time_text < "14:57":
        return "continuous_pm"
    if "14:57" <= time_text < "15:00":
        return "closing_auction"
    if time_text == "15:00":
        return "market_close"
    return "off_hours"


def in_collect_window(time_text):
    for start, end in COLLECT_WINDOWS:
        if start <= time_text <= end:
            return True
    return False


def sample_interval(time_text):
    if ENTRY_WINDOW[0] <= time_text <= ENTRY_WINDOW[1]:
        return INTERVAL_ENTRY
    if TAIL_WINDOW[0] <= time_text <= TAIL_WINDOW[1]:
        return INTERVAL_TAIL
    return INTERVAL_NORMAL


def normalize_type(value):
    text = safe_text(value).upper()
    if text in ("C", "CALL", "\u8ba4\u8d2d", "\u770b\u6da8"):
        return "CALL"
    if text in ("P", "PUT", "\u8ba4\u6cbd", "\u770b\u8dcc"):
        return "PUT"
    return text or "UNKNOWN"


def normalize_code(code):
    text = safe_text(code).upper().replace(" ", "")
    symbol, _, market = text.partition(".")
    if len(symbol) == 8 and symbol.isdigit() and market in ("", "SH", "SHO"):
        return symbol + ".SHO"
    return ""


def days_to_expiry(today, expiry):
    if not expiry or len(expiry) != 8 or not expiry.isdigit():
        return None
    try:
        expiry_date = datetime.date(
            int(str(expiry)[0:4]), int(str(expiry)[4:6]), int(str(expiry)[6:8])
        )
    except Exception:
        return None
    return (expiry_date - today).days


def resolve_output_dir():
    session_name = "run_%s_%s" % (
        datetime.datetime.now().strftime("%Y%m%d_%H%M%S"),
        uuid.uuid4().hex[:8],
    )
    for path in (OUTPUT_DIR, FALLBACK_OUTPUT_DIR):
        session_path = os.path.join(path, session_name)
        try:
            os.makedirs(session_path)
            return session_path
        except OSError as exc:
            print(LOG_PREFIX, "OUTPUT_DIR_ERROR", repr(exc))
            continue
    return None


# ---------------------------------------------------------------------------
# Logging and file handles
# ---------------------------------------------------------------------------


def log(*items):
    text = "%s %s" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        " ".join(safe_text(item) for item in items),
    )
    try:
        print(LOG_PREFIX, text)
    except Exception:
        pass
    handle = STATE.get("log_handle")
    if handle is not None:
        try:
            handle.write(text + "\n")
            handle.flush()
        except Exception:
            pass


def open_csv(path, header):
    is_new = not os.path.exists(path) or os.path.getsize(path) == 0
    handle = io.open(path, "a", encoding="utf-8", newline="")
    writer = csv.writer(handle)
    if is_new:
        handle.write(u"\ufeff")
        writer.writerow(header)
        handle.flush()
    return handle, writer


def close_handles():
    for key in ("book_handle", "contract_handle", "log_handle"):
        handle = STATE.pop(key, None)
        if handle is not None:
            try:
                handle.close()
            except OSError as exc:
                print(LOG_PREFIX, "CLOSE_ERROR", repr(exc))


def start_day(date_text):
    state = STATE
    close_handles()
    output_dir = state["output_dir"]

    book_path = os.path.join(output_dir, "book_%s.csv" % date_text)
    contract_path = os.path.join(output_dir, "contracts_%s.csv" % date_text)
    log_path = os.path.join(output_dir, "probe_%s.log" % date_text)

    state["log_handle"] = io.open(log_path, "a", encoding="utf-8")
    state["book_handle"], state["book_writer"] = open_csv(book_path, BOOK_HEADER)
    state["contract_handle"], state["contract_writer"] = open_csv(
        contract_path, CONTRACT_HEADER
    )

    state["date"] = date_text
    state["seq"] = 0
    state["rows"] = 0
    state["last_flush_rows"] = 0
    state["last_flush_ts"] = time.monotonic()
    state["selected"] = []
    state["meta"] = {}
    state["batches_since_heartbeat"] = 0
    state["option_ticks_since_heartbeat"] = 0
    state["missing_options_since_heartbeat"] = 0
    state["quote_state"] = {}
    state["quote_changes_since_heartbeat"] = 0
    state["frozen_since_heartbeat"] = 0
    state["max_freeze_since_heartbeat"] = 0.0
    state["max_freeze_code_since_heartbeat"] = ""
    state["max_freeze_day"] = 0.0
    state["max_freeze_code_day"] = ""
    state["last_sample_ts"] = float("-inf")
    state["next_selection_ts"] = float("-inf")
    state["last_heartbeat_ts"] = time.monotonic()
    state["last_batch_error_ts"] = float("-inf")
    state["selection_ref_price"] = None
    state["atm_by_expiry"] = {}
    log("DAY_START", date_text, "book=", book_path)


# ---------------------------------------------------------------------------
# QMT data access
# ---------------------------------------------------------------------------


def option_detail(ContextInfo, code):
    try:
        detail = ContextInfo.get_option_detail_data(code)
    except Exception:
        return None
    if not detail or not isinstance(detail, dict):
        return None

    option_type = normalize_type(
        read_key(detail, ["optType", "OPTION_TYPE", "optionType", "type"])
    )
    strike = safe_float(
        read_key(detail, ["OptExercisePrice", "exercisePrice", "strikePrice", "strike"]),
        None,
    )
    expiry_text = safe_text(
        read_key(detail, ["ExpireDate", "expiryDate", "maturityDate", "endDate"])
    )
    expiry = expiry_text[:10].replace("-", "").replace("/", "")[:8]
    multiplier = safe_int(read_key(detail, ["OptUnit"]))
    if multiplier <= 0:
        multiplier = safe_int(read_key(detail, ["VolumeMultiple", "multiplier"]))
    name = safe_text(
        read_key(detail, ["InstrumentName", "instrumentName", "name"]),
        "",
    )
    return {
        "option_type": option_type,
        "strike": strike,
        "expiry": expiry,
        "multiplier": multiplier if multiplier > 1 else None,
        "name": name,
        "underlying": safe_text(
            read_key(detail, ["OptUndlCodeFull", "OptUndlCode"])
        ).upper(),
    }


def call_option_list(ContextInfo, method, args):
    try:
        value = getattr(ContextInfo, method)(*args)
    except Exception as exc:
        log("OPTION_LIST_ERROR", method, repr(exc))
        return []
    if isinstance(value, (list, tuple)):
        return [code for code in map(normalize_code, value) if code]
    return []


def manual_codes():
    paths = []
    try:
        paths.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "option_codes.txt"))
    except Exception:
        pass
    paths.append(os.path.join(os.getcwd(), "option_codes.txt"))
    paths.append(os.path.join(OUTPUT_DIR, "option_codes.txt"))
    for path in paths:
        if not os.path.exists(path):
            continue
        codes = []
        try:
            with io.open(path, "r", encoding="utf-8-sig") as handle:
                for line in handle:
                    code = normalize_code(line.partition("#")[0])
                    if code:
                        codes.append(code)
        except (OSError, UnicodeError) as exc:
            log("MANUAL_CODES_ERROR", path, repr(exc))
            continue
        if codes:
            return codes, path
    return [], ""


def discover_codes(ContextInfo, today_text):
    found = call_option_list(ContextInfo, "get_option_list", (UNDERLYING, today_text, "", True))
    if not found:
        found = call_option_list(ContextInfo, "get_option_undl_data", (UNDERLYING,))
    manual, path = manual_codes()
    if manual:
        log("MANUAL_CODES", path, "count=", len(manual))
    forced = [code for code in map(normalize_code, EXTRA_CODES) if code] + manual
    return list(dict.fromkeys(found + forced)), set(forced)


def selection_price(row, today):
    if row is None:
        return None
    _, stamp = quote_timestamp(row)
    if stamp is None:
        return None
    age_days = (today - datetime.datetime.fromtimestamp(stamp).date()).days
    if not 0 <= age_days <= 7:
        return None
    last = first_positive(read_key(row, ["lastPrice", "last_price", "last", "price", "close"]))
    if last is None and age_days == 0:
        return first_positive(read_key(row, ["lastClose", "preClose", "pre_close", "preclose"]))
    return last


# ---------------------------------------------------------------------------
# Contract selection
# ---------------------------------------------------------------------------


def refresh_selection(ContextInfo, state, today, now_ts, reference_row):
    state["next_selection_ts"] = now_ts + RETRY_SECONDS
    codes, forced = discover_codes(ContextInfo, today.strftime("%Y%m%d"))
    meta = {}
    valid = []
    forced_valid = []
    for code in codes:
        detail = option_detail(ContextInfo, code) or state["meta"].get(code, {})
        if detail.get("underlying") not in (None, "", UNDERLYING, UNDERLYING.split(".")[0]):
            continue
        dte = days_to_expiry(today, detail.get("expiry"))
        if dte is not None and dte < 0:
            continue
        is_valid = dte is not None and detail.get("strike", 0) and detail["strike"] > 0
        is_valid = is_valid and detail.get("option_type") in ("CALL", "PUT")
        if code in forced:
            forced_valid.append(code)
        elif not is_valid:
            continue
        if is_valid:
            valid.append(code)
        meta[code] = dict(detail, dte=dte)

    reference = selection_price(reference_row, today)
    reference = reference if reference is not None else state["selection_ref_price"]
    if (not valid or reference is None) and not forced_valid:
        log("SELECT_WAIT", "discovered=", len(codes), "valid=", len(valid),
            "reference=", reference, "retained=", len(state["selected"]))
        return

    expiry_groups = {}
    for code in valid:
        expiry_groups.setdefault(meta[code]["expiry"], []).append(code)
    ordered = sorted(
        expiry_groups,
        key=lambda value: (days_to_expiry(today, value), value),
    )
    after_skip = ordered[EXPIRY_SKIP:]
    chosen = [
        expiry for expiry in after_skip
        if MIN_DTE <= days_to_expiry(today, expiry) <= MAX_DTE
    ][:EXPIRY_COUNT]
    if not chosen:
        log("SELECT_NO_TENOR", "ordered=", repr(ordered), "dte=",
            [days_to_expiry(today, expiry) for expiry in ordered],
            "range=", (MIN_DTE, MAX_DTE), "skip=", EXPIRY_SKIP)
        if not forced_valid:
            return

    selected = []
    atm_by_expiry = {}
    for expiry in chosen:
        if reference is None:
            break
        group = expiry_groups[expiry]
        strikes = sorted({meta[code]["strike"] for code in group})
        nearest = min(range(len(strikes)), key=lambda index: abs(strikes[index] - reference))
        keep = set(strikes[max(0, nearest - STRIKE_RANGE):nearest + STRIKE_RANGE + 1])
        atm_by_expiry[expiry] = strikes[nearest]
        selected.extend(sorted(
            (code for code in group if meta[code]["strike"] in keep),
            key=lambda code: (abs(meta[code]["strike"] - reference), code),
        ))

    previous = state["selected"]
    previous_meta = state["meta"]
    retained = [code for code in previous if meta.get(code, {}).get("expiry") in atm_by_expiry]
    capped = list(dict.fromkeys(forced_valid + selected + retained))[:MAX_CODES]
    if len(forced_valid) > MAX_CODES:
        log("MANUAL_LIMIT", len(forced_valid), "max=", MAX_CODES)

    added = [code for code in capped if code not in previous]
    removed = [code for code in previous if code not in capped]
    state["meta"] = {code: meta[code] for code in capped}
    state["selected"] = capped
    state["selection_ref_price"] = reference
    state["atm_by_expiry"] = atm_by_expiry
    if selected:
        state["next_selection_ts"] = now_ts + REBALANCE_SECONDS

    recv = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    writer = state["contract_writer"]
    for event, code_list, details in (("added", added, meta), ("removed", removed, previous_meta)):
        for code in code_list:
            detail = details[code]
            strike = detail.get("strike")
            expiry = detail.get("expiry")
            distance = None if reference is None or strike is None else round(strike - reference, 6)
            writer.writerow([
                event, recv, code, detail.get("name"), detail.get("option_type"), strike,
                expiry, detail.get("dte"), detail.get("multiplier"), atm_by_expiry.get(expiry),
                distance, "manual" if code in forced else "rebalance",
            ])

    log("SELECT", "reference=", reference, "expiries=", repr(chosen),
        "dte=", [days_to_expiry(today, expiry) for expiry in chosen],
        "options=", len(capped), "added=", len(added), "removed=", len(removed))


# ---------------------------------------------------------------------------
# Row building
# ---------------------------------------------------------------------------


def session_key(recv_epoch):
    moment = datetime.datetime.fromtimestamp(recv_epoch)
    return (moment.date(), 1 if moment.hour >= 13 else 0)


def quote_freeze(state, code, quote_time, recv_epoch, phase):
    if not quote_time:
        return 0, None
    current_session = session_key(recv_epoch)
    previous = state["quote_state"].get(code)
    if previous is None or previous[0] != quote_time or previous[2] != current_session:
        state["quote_state"][code] = (quote_time, recv_epoch, current_session)
        state["quote_changes_since_heartbeat"] += 1
        return 1, 0.0

    freeze_seconds = max(0.0, recv_epoch - previous[1])
    if phase in ("morning_close", "market_close"):
        freeze_seconds = 0.0
    state["frozen_since_heartbeat"] += 1
    if freeze_seconds > state["max_freeze_since_heartbeat"]:
        state["max_freeze_since_heartbeat"] = freeze_seconds
        state["max_freeze_code_since_heartbeat"] = code
    if freeze_seconds > state["max_freeze_day"]:
        state["max_freeze_day"] = freeze_seconds
        state["max_freeze_code_day"] = code
    return 0, round(freeze_seconds, 3)


def build_row(state, code, row, recv_time, recv_ms, recv_epoch, phase, underlying_last):
    tick_ok = bool(row)
    row = row or {}
    detail = state.get("meta", {}).get(code, {})
    bids = side_levels(row, "bid")
    asks = side_levels(row, "ask")
    valid_bids = [level for level in bids if valid_level(level)]
    valid_asks = [level for level in asks if valid_level(level)]
    quote_time, quote_epoch = quote_timestamp(row)
    quote_changed, quote_freeze_s = quote_freeze(
        state, code, quote_time, recv_epoch, phase
    )

    values = {
        "sample_seq": state.get("seq", 0),
        "recv_time": recv_time,
        "recv_ms": recv_ms,
        "quote_time": quote_time,
        "quote_age_ms": round((recv_epoch - quote_epoch) * 1000) if quote_epoch is not None else None,
        "quote_changed": quote_changed,
        "quote_freeze_s": quote_freeze_s,
        "phase": phase,
        "kind": "underlying" if code == UNDERLYING else "option",
        "code": code,
        "name": detail.get("name", ""),
        "last": first_positive(
            read_key(row, ["lastPrice", "last_price", "last", "price", "close"])
        ),
        "pre_close": first_positive(
            read_key(row, ["lastClose", "preClose", "pre_close", "preclose"])
        ),
        "open": first_positive(read_key(row, ["open", "openPrice", "open_price"])),
        "high": first_positive(read_key(row, ["high", "highPrice", "high_price"])),
        "low": first_positive(read_key(row, ["low", "lowPrice", "low_price"])),
        "volume": safe_int(read_key(row, ["volume", "vol", "pvolume"]), None),
        "amount": safe_float(read_key(row, ["amount", "turnover"])),
        "stock_status": safe_text(
            read_key(row, ["stockStatus", "stock_status", "status"]), ""
        ),
        "open_interest": safe_int(
            read_key(row, ["openInt", "open_interest", "openInterest"]), None
        ),
        "tick_ok": int(tick_ok),
        "bid_levels_n": len(valid_bids),
        "ask_levels_n": len(valid_asks),
    }

    for index, (bid, ask) in enumerate(zip(bids, asks), 1):
        values["bid%d_px" % index] = bid[0]
        values["bid%d_vol" % index] = bid[1]
        values["ask%d_px" % index] = ask[0]
        values["ask%d_vol" % index] = ask[1]

    values["bid_total5"] = sum(item[1] for item in valid_bids) if tick_ok else None
    values["ask_total5"] = sum(item[1] for item in valid_asks) if tick_ok else None

    bid1 = bids[0][0] if valid_level(bids[0]) else None
    ask1 = asks[0][0] if valid_level(asks[0]) else None
    values["spread"] = round(ask1 - bid1, 6) if bid1 and ask1 else None
    values["mid"] = round((ask1 + bid1) / 2.0, 6) if bid1 and ask1 else None

    values["strike"] = detail.get("strike")
    values["expiry"] = detail.get("expiry")
    values["option_type"] = detail.get("option_type", "")
    values["dte"] = detail.get("dte")
    values["multiplier"] = detail.get("multiplier")

    values["underlying_last"] = underlying_last
    values["selection_ref_price"] = state.get("selection_ref_price")
    values["atm_strike"] = state["atm_by_expiry"].get(values["expiry"])
    if underlying_last is not None and values["strike"] is not None:
        values["strike_distance"] = round(values["strike"] - underlying_last, 6)
    else:
        values["strike_distance"] = None

    return [values.get(column) for column in BOOK_HEADER]


def heartbeat(state, now_ts):
    elapsed = now_ts - state["last_heartbeat_ts"]
    if elapsed < HEARTBEAT_SECONDS:
        return
    state["last_heartbeat_ts"] = now_ts
    log("HEARTBEAT", "rows=", state["rows"], "options=", len(state["selected"]),
        "samples_per_sec=", round(state["batches_since_heartbeat"] / elapsed, 2),
        "option_ticks=", state["option_ticks_since_heartbeat"],
        "missing_option_ticks=", state["missing_options_since_heartbeat"],
        "quote_changes=", state["quote_changes_since_heartbeat"],
        "frozen_rows=", state["frozen_since_heartbeat"],
        "max_freeze_s=", round(state["max_freeze_since_heartbeat"], 2),
        "max_freeze_code=", state["max_freeze_code_since_heartbeat"])
    state["batches_since_heartbeat"] = 0
    state["option_ticks_since_heartbeat"] = 0
    state["missing_options_since_heartbeat"] = 0
    state["quote_changes_since_heartbeat"] = 0
    state["frozen_since_heartbeat"] = 0
    state["max_freeze_since_heartbeat"] = 0.0
    state["max_freeze_code_since_heartbeat"] = ""


def flush_if_needed(state, now_ts):
    if state["rows"] - state["last_flush_rows"] >= FLUSH_EVERY_ROWS or (
        state["rows"] != state["last_flush_rows"]
        and now_ts - state["last_flush_ts"] >= FLUSH_SECONDS
    ):
        state["book_handle"].flush()
        state["contract_handle"].flush()
        state["last_flush_rows"] = state["rows"]
        state["last_flush_ts"] = now_ts


def read_batch(ContextInfo, codes, now_ts):
    try:
        return ContextInfo.get_full_tick(codes)
    except Exception as exc:
        if now_ts - STATE["last_batch_error_ts"] >= 30:
            STATE["last_batch_error_ts"] = now_ts
            log("BATCH_TICK_ERROR", repr(exc))
        return {}


# ---------------------------------------------------------------------------
# QMT entry points
# ---------------------------------------------------------------------------


def init(ContextInfo):
    close_handles()
    STATE.clear()
    if getattr(ContextInfo, "do_back_test", False):
        log("BACKTEST_DISABLED")
        return
    log("INIT", "build=", BUILD_ID, "underlying=", UNDERLYING, "orders=none")
    output_dir = resolve_output_dir()
    if output_dir is None:
        log("INIT_ERROR", "no_writable_output_dir")
        return
    STATE["output_dir"] = output_dir
    try:
        start_day(datetime.date.today().strftime("%Y%m%d"))
        STATE["active"] = True
        result = ContextInfo.run_time("record_book_timer", "1nSecond", "2020-01-01 09:15:00")
        if result is False:
            raise RuntimeError("QMT rejected the recorder timer")
    except Exception:
        log("INIT_ERROR", traceback.format_exc())
        stop(ContextInfo)
        return
    log("TIMER_READY", output_dir)


def handlebar(ContextInfo):
    pass


def record_book_timer(ContextInfo):
    state = STATE
    if not state.get("active"):
        return

    now = datetime.datetime.now()
    time_text = now.strftime("%H:%M")
    now_ts = time.monotonic()

    try:
        if not state.get("timer_seen"):
            state["timer_seen"] = True
            log("TIMER_ACTIVE", "local_time=", now.strftime("%Y-%m-%d %H:%M:%S"))
        if now.weekday() >= 5 or not in_collect_window(time_text):
            flush_if_needed(state, now_ts)
            return
        date_text = now.strftime("%Y%m%d")
        if state["date"] != date_text:
            start_day(date_text)
        if now_ts - state["last_sample_ts"] < sample_interval(time_text) - 0.15:
            return
        state["last_sample_ts"] = now_ts

        if now_ts >= state["next_selection_ts"]:
            reference = read_batch(ContextInfo, [UNDERLYING], now_ts)
            refresh_selection(ContextInfo, state, now.date(), now_ts, unwrap_tick(reference, UNDERLYING))
        codes = [UNDERLYING] + state["selected"]
        if state["rows"] + len(codes) > MAX_ROWS_PER_DAY:
            log("ROW_LIMIT", MAX_ROWS_PER_DAY, "collection_stopped")
            stop(ContextInfo)
            return

        raw = read_batch(ContextInfo, codes, now_ts)
        received = datetime.datetime.now()
        recv_time = received.strftime("%Y-%m-%d %H:%M:%S")
        recv_ms = received.microsecond // 1000
        recv_epoch = received.timestamp()
        phase = phase_of(time_text)
        underlying_row = unwrap_tick(raw, UNDERLYING) or {}
        underlying_last = first_positive(
            read_key(underlying_row, ["lastPrice", "last_price", "last", "price", "close"])
        )
        state["seq"] += 1
        for code in codes:
            row = unwrap_tick(raw, code)
            state["book_writer"].writerow(
                build_row(state, code, row, recv_time, recv_ms, recv_epoch, phase, underlying_last)
            )
            state["rows"] += 1
            if code != UNDERLYING:
                key = "option_ticks_since_heartbeat" if row else "missing_options_since_heartbeat"
                state[key] += 1
        state["batches_since_heartbeat"] += 1
        flush_if_needed(state, now_ts)
        heartbeat(state, now_ts)
    except Exception:
        log("RECORDER_ERROR", traceback.format_exc())
        stop(ContextInfo)


def stop(ContextInfo):
    state = STATE
    state["active"] = False
    log("STOP", "rows=", state.get("rows", 0), "samples=", state.get("seq", 0),
        "max_freeze_day_s=", round(state.get("max_freeze_day", 0.0), 2),
        "max_freeze_day_code=", state.get("max_freeze_code_day", ""))
    close_handles()
