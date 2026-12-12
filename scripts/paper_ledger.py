"""Paper ledger run (#218, #255, #252): the registered orders replayed on their market's bars and actions.

TW: official daily bars and FinMind corporate actions. US: Yahoo raw bars and actions, NYSE sessions,
and TWD=X for the NT$ ledgers.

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
from market_research.paper_orders import (CALENDARS, INDEX_SYMBOL, PAPER_ORDERS, TW_BENCHMARK, US_BENCHMARK, PaperBook,
                                          market_of, order_history, parse_book, start_session)
from market_research.paper_replay import (BUY_FEE, DCA_CONTRIBUTION, ETF_SELL_TAX, MARKETS, SELL_FEE, STOCK_SELL_TAX,
                                          UNIT_CASH)
from market_research.paper_us import BARS_SOURCE, FX_SOURCE, FX_SYMBOL, load_fx, load_us_bars

ROOT = Path(__file__).resolve().parents[1]
PAPER_NAME, RECEIPT_NAME = "paper.json", "paper_receipt.json"
LOOKBACK_SESSIONS = 10  # #218: bars and actions from 10 sessions before each symbol's earliest start
ACTION_SOURCE = "FinMind " + "、".join(DATASETS)
ASSUMPTIONS = {"buy_fee": BUY_FEE, "sell_fee": SELL_FEE, "etf_sell_tax": ETF_SELL_TAX, "stock_sell_tax": STOCK_SELL_TAX,
               "unit_cash": UNIT_CASH, "experimental_capital": EXPERIMENTAL_CAPITAL, "dca_contribution": DCA_CONTRIBUTION,
               "us_fee": MARKETS["us"].buy_fee}


def _start(record: dict, closed_sessions) -> tuple[str, date]:
    """(market, start) of an order or a resume; a resume acts on the ledgers, which run on TW sessions."""
    market = market_of(record["entry"]["trade_symbol"]) if record["section"] == "orders" else "tw"
    return market, start_session(record["first_seen"], closed_sessions if market == "tw" else (), market)


def tw_session_from(day: date) -> date:
    return xcals.get_calendar("XTAI").date_to_session(pd.Timestamp(day), direction="next").date()


def symbol_starts(history: dict, lasts: dict[str, date], closed_sessions=()) -> dict[str, date]:
    """Each symbol's earliest start (in its market) among the orders started by `lasts[market]`.

    Every order adds 0050.TW, the experimental ledger's benchmark, from its TW start or the TW session
    after its US start; a US order adds SPY and its own benchmark.
    """
    starts: dict[str, date] = {}

    def add(symbol, start):
        starts[symbol] = min(start, starts.get(symbol, start))

    for record in history.values():
        if record["section"] != "orders":
            continue
        market, start = _start(record, closed_sessions)
        if start > lasts[market]:
            continue
        entry = record["entry"]
        symbols = {entry["signal_symbol"], entry["trade_symbol"]}
        if market == "us":
            symbols |= {US_BENCHMARK, entry["benchmark"]}
        for symbol in symbols:
            add(symbol, start)
        add(TW_BENCHMARK, start if market == "tw" else tw_session_from(start))
    return starts


def first_start(history: dict, lasts: dict[str, date], closed_sessions=()) -> date:
    """The earliest TW day an order or resume can act on by `lasts`, or the last TW session.

    build_ledgers needs every TW start in sessions; a US order's first TW close is after its start.
    """
    days = []
    for record in history.values():
        if record["section"] not in ("orders", "resumes"):
            continue
        market, start = _start(record, closed_sessions)
        if start <= lasts[market]:
            days.append(start if market == "tw" else tw_session_from(start))
    return min((day for day in days if day <= lasts["tw"]), default=lasts["tw"])


def market_sessions(first: date, last: date, closed_sessions=(), market: str = "tw") -> list[date]:
    closed = {pd.Timestamp(day).date() for day in closed_sessions}
    sessions = xcals.get_calendar(CALENDARS[market]).sessions_in_range(pd.Timestamp(first), pd.Timestamp(last))
    return [s.date() for s in sessions if s.date() not in closed]


def nyse_close_before(day: date) -> date:
    """The last NYSE session dated before `day`: it closed before `day`'s TW close (05:00 Taipei at the latest)."""
    calendar = xcals.get_calendar(CALENDARS["us"])
    session = calendar.date_to_session(pd.Timestamp(day), direction="previous")
    return (calendar.previous_session(session) if session.date() >= day else session).date()


def lookback(start: date, market: str = "tw") -> date:
    return xcals.get_calendar(CALENDARS[market]).session_offset(pd.Timestamp(start), -LOOKBACK_SESSIONS).date()


def _error(error: Exception) -> str:
    return f"{type(error).__name__}：{error}"


def fetch(starts: dict[str, date], bars_fn: Callable, actions_fn: Callable, us_fn: Callable = load_us_bars,
          us_last: date | None = None):
    """(bars, actions, sources) for every symbol; a failure is recorded, and the replay makes it not_evaluated.

    A US source's dates stop at `us_last`, the last session the replay reads; Yahoo may add a later or intraday row.
    """
    bars, actions, sources = {}, {}, {}
    for symbol, start in sorted(starts.items()):
        market = market_of(symbol)
        since = lookback(start, market)
        source: dict = {"since": since.isoformat()}
        if market == "us":
            try:
                frame, actions[symbol] = us_fn(symbol, since)
                days = [day for day in (pd.Timestamp(index).date() for index in frame.index)
                        if us_last is None or day <= us_last]
                if not days:
                    raise ValueError(f"{symbol} 沒有 {since}～{us_last} 的日線")
                bars[symbol] = frame
                source["bars"] = {"source": BARS_SOURCE, "first": min(days).isoformat(), "last": max(days).isoformat()}
                source["actions"] = {"count": len(actions[symbol])}
            except Exception as error:  # one query gives both: the replay reads the Exception as 公司行動查不到
                actions[symbol] = error
                source["bars"] = source["actions"] = {"error": _error(error)}
            sources[symbol] = source
            continue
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


def fetch_fx(starts: dict[str, date], fx_fn: Callable, us_last: date | None = None
             ) -> tuple[dict | Exception | None, dict | None]:
    """(TWD=X by date or the query's Exception, its source) from the earliest US lookback; (None, None) without US."""
    us = [lookback(start, "us") for symbol, start in starts.items() if market_of(symbol) == "us"]
    if not us:
        return None, None
    since = min(us)
    try:
        rates = fx_fn(since)
        if not rates:
            raise ValueError(f"{FX_SYMBOL}: {since} 以後沒有匯率")
    except Exception as error:  # every US order's ledger days become not_evaluated
        return error, {"since": since.isoformat(), "error": _error(error)}
    shown = [day for day in rates if us_last is None or day <= us_last] or list(rates)
    return rates, {"since": since.isoformat(), "source": FX_SOURCE, "first": min(shown).isoformat(),
                   "last": max(shown).isoformat()}


def run(repo: Path, now: datetime, bars_fn: Callable, actions_fn: Callable = load_actions, closed_sessions=(),
        us_fn: Callable = load_us_bars, fx_fn: Callable = load_fx) -> dict:
    """paper.json for `repo`'s checked-out paper_orders.yaml and its first-parent history at HEAD."""
    book = parse_book(yaml.safe_load((repo / PAPER_ORDERS).read_text(encoding="utf-8")))
    history, warnings = order_history(repo, "HEAD")
    return {**payload(book, history, now, bars_fn, actions_fn, closed_sessions, us_fn, fx_fn),
            "history_warnings": warnings}


def payload(book: PaperBook, history: dict, now: datetime, bars_fn: Callable, actions_fn: Callable,
            closed_sessions=(), us_fn: Callable = load_us_bars, fx_fn: Callable = load_fx) -> dict:
    """paper.json for `history` (order_history's shape) through the last TW session complete at `now`.

    US orders run through the last NYSE session that closed before that TW close, so every order and the
    ledgers stand at one cutoff even when the run is on a weekend or a TW holiday.
    """
    tw_last = expected_complete_session("tw", now, closed_sessions)
    lasts = {"tw": tw_last, "us": min(expected_complete_session("us", now), nyse_close_before(tw_last))}
    starts = symbol_starts(history, lasts, closed_sessions)
    bars, actions, sources = fetch(starts, bars_fn, actions_fn, us_fn, lasts["us"])
    fx, fx_source = fetch_fx(starts, fx_fn, lasts["us"])
    sessions = market_sessions(first_start(history, lasts, closed_sessions), lasts["tw"], closed_sessions)
    us_starts = [start for symbol, start in starts.items() if market_of(symbol) == "us"]
    us_sessions = market_sessions(min(us_starts), lasts["us"], market="us") if us_starts else []
    report = build_ledgers(book, history, sessions, bars, actions, closed_sessions, us_sessions, fx)
    return {**report.to_json(), "generated_at": now.isoformat(timespec="seconds"), "action_source": ACTION_SOURCE,
            "assumptions": ASSUMPTIONS, "sources": sources, "fx": fx_source}


def summary_lines(payload: dict) -> list[str]:
    lines = []
    for symbol, source in payload["sources"].items():
        bars, actions = source["bars"], source["actions"]
        bar_text = (f"失敗（{bars['error']}）" if "error" in bars
                    else f"{bars.get('source', '?')}{'（備援）' if bars.get('fallback_reason') else ''} "
                         f"{bars['first']}～{bars['last']}")
        action_text = f"失敗（{actions['error']}）" if "error" in actions else f"{actions['count']} 筆"
        lines.append(f"- {symbol}：行情 {bar_text}；公司行動 {action_text}")
    fx = payload.get("fx")
    if fx:
        lines.append(f"- {FX_SYMBOL}：" + (f"失敗（{fx['error']}）" if "error" in fx
                                           else f"{fx['source']} {fx['first']}～{fx['last']}"))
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
