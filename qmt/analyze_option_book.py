# -*- coding: utf-8 -*-
"""Summarize a QMT option-book capture.

Usage:
    python qmt/analyze_option_book.py [SESSION_DIR] [--date YYYYMMDD]

The freeze calculation uses local receive time and quote_time changes, so it is
not affected by exchange/local clock skew in quote_age_ms.
"""

from __future__ import print_function

import argparse
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
PROBE_ROOT = ROOT / "data" / "book_probe"


def latest_session():
    sessions = sorted(
        (path for path in PROBE_ROOT.iterdir() if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not sessions:
        raise SystemExit("no book_probe session found")
    return sessions[0]


def load_book(session, date_text):
    path = session / ("book_%s.csv" % date_text)
    if not path.exists():
        raise SystemExit("missing %s" % path)
    frame = pd.read_csv(path, encoding="utf-8-sig", low_memory=False)
    frame["recv_dt"] = pd.to_datetime(frame["recv_time"])
    frame = frame.sort_values(["code", "recv_dt"]).reset_index(drop=True)
    return frame


def add_freeze(frame):
    frame["session_id"] = (
        frame["recv_dt"].dt.strftime("%Y%m%d")
        + "_"
        + (frame["recv_dt"].dt.hour >= 13).astype(int).astype(str)
    )
    shifted = frame.groupby(["code", "session_id"])["quote_time"].shift()
    changed = frame["quote_time"].ne(shifted)
    changed = changed | frame["quote_time"].isna()
    frame["quote_start"] = frame["recv_dt"].where(changed)
    frame["quote_start"] = frame.groupby(["code", "session_id"])["quote_start"].ffill()
    frame["freeze_s"] = (frame["recv_dt"] - frame["quote_start"]).dt.total_seconds()
    frame.loc[frame["phase"].isin(["morning_close", "market_close"]), "freeze_s"] = 0.0
    frame.loc[frame["quote_time"].isna(), "freeze_s"] = 0.0
    frame["quote_changed"] = changed.astype(int)
    return frame


def summarize(frame):
    print(
        "rows=%d samples=%d codes=%d underlying=%d options=%d"
        % (
            len(frame),
            frame["sample_seq"].nunique(),
            frame["code"].nunique(),
            int((frame["kind"] == "underlying").sum()),
            int((frame["kind"] == "option").sum()),
        )
    )
    print(
        "time=%s .. %s"
        % (frame["recv_dt"].min(), frame["recv_dt"].max())
    )
    print(
        "unique_quote_pairs=%d duplicate_pct=%.2f%%"
        % (
            len(frame.drop_duplicates(["code", "quote_time"])),
            100.0
            * (1.0 - len(frame.drop_duplicates(["code", "quote_time"])) / float(len(frame))),
        )
    )

    options = frame[frame["kind"] == "option"].copy()
    if options.empty:
        return
    options["spread_bp"] = options["spread"] / options["mid"] * 10000.0
    dedup = options.drop_duplicates(["code", "quote_time"], keep="first")

    print("\nBY EXPIRY")
    grouped = options.groupby(["expiry", "option_type"]).agg(
        rows=("code", "size"),
        unique_quotes=("quote_time", "nunique"),
        freeze_p50=("freeze_s", "median"),
        freeze_p95=("freeze_s", lambda series: series.quantile(0.95)),
        freeze_max=("freeze_s", "max"),
        stale_5s=("freeze_s", lambda series: (series > 5).mean() * 100.0),
        stale_30s=("freeze_s", lambda series: (series > 30).mean() * 100.0),
        spread_bp=("spread_bp", "median"),
        bid5=("bid_total5", "median"),
        ask5=("ask_total5", "median"),
    )
    print(grouped.round(2).to_string())

    print("\nBY CONTRACT (deduplicated quotes)")
    dedup_stats = dedup.groupby(["expiry", "option_type", "strike", "code"]).agg(
        quotes=("quote_time", "nunique"),
        spread_bp=("spread_bp", "median"),
        bid5=("bid_total5", "median"),
        ask5=("ask_total5", "median"),
        volume=("volume", "max"),
    )
    raw_stats = options.groupby(["expiry", "option_type", "strike", "code"]).agg(
        freeze_p95=("freeze_s", lambda series: series.quantile(0.95)),
        freeze_max=("freeze_s", "max"),
        stale_5s=("freeze_s", lambda series: (series > 5).mean() * 100.0),
        stale_30s=("freeze_s", lambda series: (series > 30).mean() * 100.0),
    )
    output = dedup_stats.join(raw_stats).reset_index()
    print(output.round(2).to_string(index=False))

    print("\nTOP FREEZES")
    top = options.sort_values("freeze_s", ascending=False).drop_duplicates("code").head(10)[
        ["code", "recv_time", "quote_time", "freeze_s", "phase"]
    ]
    print(top.to_string(index=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("session", nargs="?", help="session directory")
    parser.add_argument("--date", help="date suffix, for example 20261125")
    args = parser.parse_args()

    session = Path(args.session) if args.session else latest_session()
    if args.date:
        date_text = args.date
    else:
        books = sorted(session.glob("book_*.csv"))
        if not books:
            raise SystemExit("no book_*.csv in %s" % session)
        date_text = books[-1].stem.split("_", 1)[1]

    frame = add_freeze(load_book(session, date_text))
    print("SESSION %s" % session)
    summarize(frame)


if __name__ == "__main__":
    main()
