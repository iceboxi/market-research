"""Paper ledger run (#218, #255): the registered orders replayed on official bars and FinMind corporate actions.

Usage: python -m scripts.paper_ledger --out output

Writes output/paper.json (the LedgerReport, the run time and each symbol's sources) and
output/paper_receipt.json. A symbol whose bars or actions fail makes its orders not_evaluated; the
exit code is non-zero only when paper.json could not be written. Read-only: no repository, Issue or
Pages writes.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
from typing import Callable

import exchange_calendars as xcals
import pandas as pd
import yaml

from market_research.corporate_actions import DATASETS, load_actions
from market_research.market_calendar import expected_complete_session
from market_research.paper_ledger import EXPERIMENTAL_CAPITAL, build_ledgers
from market_research.paper_orders import (INDEX_SYMBOL, PAPER_ORDERS, TW_BENCHMARK, PaperBook, order_history,
                                          parse_book, start_session)
from market_research.paper_replay import BUY_FEE, DCA_CONTRIBUTION, ETF_SELL_TAX, SELL_FEE, STOCK_SELL_TAX, UNIT_CASH

ROOT = Path(__file__).resolve().parents[1]
PAPER_NAME, RECEIPT_NAME = "paper.json", "paper_receipt.json"
LOOKBACK_SESSIONS = 10  # #218: bars and actions from 10 sessions before each symbol's earliest start
ACTION_SOURCE = "FinMind " + "、".join(DATASETS)
ASSUMPTIONS = {"buy_fee": BUY_FEE, "sell_fee": SELL_FEE, "etf_sell_tax": ETF_SELL_TAX, "stock_sell_tax": STOCK_SELL_TAX,
               "unit_cash": UNIT_CASH, "experimental_capital": EXPERIMENTAL_CAPITAL, "dca_contribution": DCA_CONTRIBUTION}


def symbol_starts(history: dict, last: date, closed_sessions=()) -> dict[str, date]:
    """Each symbol's earliest start among the orders started by `last`; every order adds 0050.TW, its benchmark."""
    starts: dict[str, date] = {}
    for record in history.values():
        if record["section"] != "orders":
            continue
        start = start_session(record["first_seen"], closed_sessions)
        if start > last:
            continue
        entry = record["entry"]
        for symbol in {entry["signal_symbol"], entry["trade_symbol"], TW_BENCHMARK}:
            starts[symbol] = min(start, starts.get(symbol, start))
    return starts


def first_start(history: dict, last: date, closed_sessions=()) -> date:
    """The earliest order or resume start by `last`, or `last`: build_ledgers needs every such start in sessions."""
    starts = (start_session(record["first_seen"], closed_sessions) for record in history.values()
              if record["section"] in ("orders", "resumes"))
    return min((start for start in starts if start <= last), default=last)


def market_sessions(first: date, last: date, closed_sessions=()) -> list[date]:
    closed = {pd.Timestamp(day).date() for day in closed_sessions}
    sessions = xcals.get_calendar("XTAI").sessions_in_range(pd.Timestamp(first), pd.Timestamp(last))
    return [s.date() for s in sessions if s.date() not in closed]


def lookback(start: date) -> date:
    return xcals.get_calendar("XTAI").session_offset(pd.Timestamp(start), -LOOKBACK_SESSIONS).date()


def _error(error: Exception) -> str:
    return f"{type(error).__name__}：{error}"


def fetch(starts: dict[str, date], bars_fn: Callable, actions_fn: Callable):
    """(bars, actions, sources) for every symbol; a failure is recorded, and the replay makes it not_evaluated."""
    bars, actions, sources = {}, {}, {}
    for symbol, start in sorted(starts.items()):
        since = lookback(start)
        source: dict = {"since": since.isoformat()}
        try:
            frame = bars_fn(symbol, since)
            if frame.empty:
                raise ValueError(f"{symbol} 沒有 {since} 以後的日線")
            days = [pd.Timestamp(day).date() for day in frame.index]
            bars[symbol] = frame
            source["bars"] = {**getattr(bars_fn, "sources", {}).get(symbol, {}),
                              "first": min(days).isoformat(), "last": max(days).isoformat()}
        except Exception as error:  # this symbol only: its orders show 沒有日線 and the error is listed here
            source["bars"] = {"error": _error(error)}
        try:
            actions[symbol] = actions_fn(symbol, since)
            source["actions"] = {"count": len(actions[symbol])}
        except Exception as error:  # the replay reads an Exception as 公司行動查不到
            actions[symbol] = error
            source["actions"] = {"error": _error(error)}
        sources[symbol] = source
    return bars, actions, sources


def run(repo: Path, now: datetime, bars_fn: Callable, actions_fn: Callable = load_actions, closed_sessions=()) -> dict:
    """paper.json for `repo`'s checked-out paper_orders.yaml and its first-parent history at HEAD."""
    book = parse_book(yaml.safe_load((repo / PAPER_ORDERS).read_text(encoding="utf-8")))
    history, warnings = order_history(repo, "HEAD")
    return {**payload(book, history, now, bars_fn, actions_fn, closed_sessions), "history_warnings": warnings}


def payload(book: PaperBook, history: dict, now: datetime, bars_fn: Callable, actions_fn: Callable,
            closed_sessions=()) -> dict:
    """paper.json for `history` (order_history's shape) through the last session complete at `now`."""
    last = expected_complete_session("tw", now, closed_sessions)
    starts = symbol_starts(history, last, closed_sessions)
    bars, actions, sources = fetch(starts, bars_fn, actions_fn)
    sessions = market_sessions(first_start(history, last, closed_sessions), last, closed_sessions)
    report = build_ledgers(book, history, sessions, bars, actions, closed_sessions)
    return {**report.to_json(), "generated_at": now.isoformat(timespec="seconds"), "action_source": ACTION_SOURCE,
            "assumptions": ASSUMPTIONS, "sources": sources}


def summary_lines(payload: dict) -> list[str]:
    lines = []
    for symbol, source in payload["sources"].items():
        bars, actions = source["bars"], source["actions"]
        bar_text = (f"失敗（{bars['error']}）" if "error" in bars
                    else f"{bars.get('source', '?')}{'（備援）' if bars.get('fallback_reason') else ''} "
                         f"{bars['first']}～{bars['last']}")
        action_text = f"失敗（{actions['error']}）" if "error" in actions else f"{actions['count']} 筆"
        lines.append(f"- {symbol}：行情 {bar_text}；公司行動 {action_text}")
    return lines + [f"- 略過讀不到 paper_orders.yaml 的 commit：{warning}" for warning in payload.get("history_warnings", [])]


def live_sources():
    """(now, closed sessions, bars_fn) over the official routed provider; TAIEX falls back to FinMind."""
    from market_research.provider import RoutedDailyProvider
    from market_research.tpex import FinMindTaiexDailyProvider
    from scripts.prediction_review import ReviewBars
    now = datetime.now(timezone.utc)
    provider = RoutedDailyProvider()
    closed = provider.unscheduled_closures("tw", now)
    return now, closed, ReviewBars(provider, now, closed, {INDEX_SYMBOL: FinMindTaiexDailyProvider()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / PAPER_NAME).unlink(missing_ok=True)  # a failed run must not leave an older paper.json for the site
    try:
        now, closed, bars_fn = live_sources()
        written = run(ROOT, now, bars_fn, load_actions, closed)
        (args.out / PAPER_NAME).write_text(json.dumps(written, ensure_ascii=False, indent=1, allow_nan=False) + "\n",
                                           encoding="utf-8")
        receipt = {"status": "written", "as_of": written["as_of"], "orders": len(written["orders"]),
                   "lines": summary_lines(written)}
    except Exception as error:  # reported in the receipt and the step summary; the site shows 資料未更新
        receipt = {"status": "failed", "error_type": type(error).__name__, "reason": str(error)}
    (args.out / RECEIPT_NAME).write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["status"] == "written" else 1


if __name__ == "__main__":
    raise SystemExit(main())
