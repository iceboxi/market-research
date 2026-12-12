"""US daily bars and TWD=X for paper orders (#218, #252), from Yahoo Finance via yfinance.

Invariant: Yahoo reports Close and Dividends split-adjusted back from today. Every price and dividend
returned here is un-adjusted to what it was on its own day, so the replay prices a US order like a TW
one: raw bars, plus splits and dividends as actions. A failed or empty query raises.
"""
from __future__ import annotations

from datetime import date
import math
from typing import Callable

import pandas as pd

from market_research.corporate_actions import Action

FX_SYMBOL = "TWD=X"
BARS_SOURCE = "yahoo_finance_raw_split_unadjusted"
FX_SOURCE = "yahoo_finance_twd_x_close"
COLUMNS = ("Open", "High", "Low", "Close", "Dividends", "Stock Splits")


def _history(symbol: str, since: date, ticker_factory: Callable | None) -> pd.DataFrame:
    if ticker_factory is None:
        import yfinance as yf
        ticker_factory = yf.Ticker
    frame = ticker_factory(symbol).history(start=since.isoformat(), interval="1d", auto_adjust=False,
                                           actions=True, timeout=20)
    if frame is None or frame.empty:  # yfinance may hide the error and return an empty frame
        raise ValueError(f"{symbol}: Yahoo 沒有 {since} 以後的日線")
    return frame


def load_us_bars(symbol: str, since: date, ticker_factory: Callable | None = None) -> tuple[pd.DataFrame, list[Action]]:
    """Raw OHLC indexed by New York date, and the cash dividends and splits from `since`."""
    raw = _history(symbol, since, ticker_factory)
    missing = set(COLUMNS) - set(raw.columns)
    if missing:
        raise ValueError(f"{symbol}: Yahoo 日線缺少欄位 {sorted(missing)}")
    days = [pd.Timestamp(index).date() for index in raw.index]  # the exchange's own date
    splits = [(day, float(ratio)) for day, ratio in zip(days, raw["Stock Splits"]) if ratio]
    if any(not math.isfinite(ratio) or ratio <= 0 for _, ratio in splits):
        raise ValueError(f"{symbol}: Yahoo 分割比例無效：{splits}")

    def later_splits(day: date) -> float:
        return math.prod(ratio for split_day, ratio in splits if split_day > day)

    factors = [later_splits(day) for day in days]
    frame = pd.DataFrame({key: [float(price) * factor for price, factor in zip(raw[column], factors)]
                          for key, column in (("open", "Open"), ("high", "High"), ("low", "Low"), ("close", "Close"))},
                         index=pd.Index(days, name="date"))
    dividends = [(day, float(amount) * factor) for day, amount, factor in zip(days, raw["Dividends"], factors) if amount]
    if any(not math.isfinite(cash) or cash < 0 for _, cash in dividends):
        raise ValueError(f"{symbol}: Yahoo 股利無效：{dividends}")
    actions = [Action(day, "cash_dividend", cash=cash) for day, cash in dividends]
    actions += [Action(day, "split", share_factor=ratio) for day, ratio in splits]
    return frame, sorted(actions, key=lambda action: (action.date, action.kind))


def load_fx(since: date, ticker_factory: Callable | None = None) -> dict[date, float]:
    """TWD per USD: TWD=X's close by its (London) date, from `since`."""
    raw = _history(FX_SYMBOL, since, ticker_factory)
    rates = {pd.Timestamp(index).date(): float(close) for index, close in zip(raw.index, raw["Close"])}
    rates = {day: rate for day, rate in rates.items() if math.isfinite(rate) and rate > 0}
    if not rates:
        raise ValueError(f"{FX_SYMBOL}: Yahoo {since} 以後沒有有效匯率")
    return rates
