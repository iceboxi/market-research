"""Replay of one paper order (#218, #254, #252): fills, holdings and benchmarks from raw daily bars and actions.

Invariant: what happens on session t uses only bars and actions dated on or before t, and every fill is
at an open after the close that decided it. A move the actions do not explain, missing actions or stale
bars end the replay at that session as not_evaluated instead of guessing a price. A US order runs on
NYSE sessions in US dollars: no costs, no price limits, and only splits move its level lines.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
from typing import Callable, Mapping, Sequence

import pandas as pd

from market_research.corporate_actions import Action
from market_research.exposure_backtest import fillable_bar, limit_pct
from market_research.paper_orders import STRESS_CLASSES, TW_BENCHMARK, TW_SYMBOL, US_BENCHMARK, market_of
from market_research.rule_backtest import BUY_FEE

UNIT_CASH = 100_000.0
DCA_CONTRIBUTION = 10_000.0
SELL_FEE = BUY_FEE
ETF_SELL_TAX, STOCK_SELL_TAX = 0.001, 0.003
GAP_TOLERANCE = 0.01  # a move this far past the price limit that the actions do not explain is not priced
HOLD_BENCHMARK_CLASSES = {"tw_stock", "tw_2x_etf", "us_stock"}
GATE_ACTIONS = {"enter", "defer", "reject"}


@dataclass(frozen=True)
class MarketRules:
    buy_fee: float
    sell_fee: float
    limits: bool  # TW price limits: a one-price lock defers the fill and an unexplained gap is not priced
    dividends_move_levels: bool  # #218: US level lines use prices without dividend adjustment


MARKETS = {"tw": MarketRules(BUY_FEE, SELL_FEE, limits=True, dividends_move_levels=True),
           "us": MarketRules(0.0, 0.0, limits=False, dividends_move_levels=False)}


def sell_tax(symbol: str, etf: bool) -> float:
    return 0.0 if market_of(symbol) == "us" else ETF_SELL_TAX if etf else STOCK_SELL_TAX


@dataclass(frozen=True)
class Gate:
    action: str  # enter | defer | reject
    reason: str = ""


def always_enter(order: dict, session: date) -> Gate:
    return Gate("enter")


@dataclass(frozen=True)
class Event:
    date: date
    kind: str  # contribution | trigger | buy | exit_signal | sell | cash_dividend | share_change | deferred | not_entered
    price: float | None = None
    shares: float | None = None
    cash: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class Position:
    date: date
    shares: float
    cash: float
    market_value: float
    suspended: bool = False


@dataclass(frozen=True)
class BenchmarkResult:
    name: str
    symbol: str
    invested: float = 0.0
    value: float | None = None
    ret: float | None = None
    not_evaluated: str = ""


@dataclass(frozen=True)
class OrderResult:
    id: str
    status: str  # waiting | holding | closed | not_entered | not_evaluated
    events: tuple[Event, ...]
    positions: tuple[Position, ...]
    invested: float
    value: float | None
    ret: float | None
    benchmarks: tuple[BenchmarkResult, ...] = ()
    not_evaluated: str = ""


# ---------------------------------------------------------------- one symbol's bars

def is_etf(symbol: str) -> bool:
    match = TW_SYMBOL.fullmatch(symbol)
    return bool(match) and match.group(1).startswith("00")


def is_leveraged(symbol: str) -> bool:
    return is_etf(symbol) and symbol.split(".")[0].endswith("L")


@dataclass(frozen=True)
class _Bar:
    open: float
    high: float
    low: float
    close: float
    actions: tuple[Action, ...]
    reference: float | None  # the previous close after this bar's actions; the price limits apply to it
    adjust: float  # raw price × adjust is on the basis of the close before the start session


class _Series:
    """One symbol's bars from `start` to the last session, checked; `problem` is the first session it fails."""

    def __init__(self, symbol: str, frame, actions, start: date, sessions: Sequence[date], leveraged: bool):
        self.symbol, self.leveraged, self.bars = symbol, leveraged, {}
        self.rules = MARKETS[market_of(symbol)]
        self.problem: tuple[date, str] | None = None
        if isinstance(actions, Exception):
            self.problem = (start, f"{symbol} 公司行動查不到：{actions}")
            return
        if frame is None or len(frame) == 0:
            self.problem = (start, f"{symbol} 沒有日線")
            return
        last_session = sessions[-1]
        rows = sorted((pd.Timestamp(index).date(), *(float(row[k]) for k in ("open", "high", "low", "close")))
                      for index, row in frame.iterrows())
        rows = [row for row in rows if row[0] <= last_session]
        before = [row for row in rows if row[0] < start]
        prev_day, prev_close = (before[-1][0], before[-1][4]) if before else (None, None)
        actions = sorted(actions, key=lambda a: (a.date, a.kind))  # cash before shares on one day
        adjust = 1.0
        for day, *prices in (row for row in rows if row[0] >= start):
            here = tuple(a for a in actions if a.date <= day and (a.date > prev_day if prev_day else a.date >= start))
            reference = self._reference(day, prices, here, prev_close)
            if self.problem:
                return
            if here:
                adjust *= (prev_close / reference if self.rules.dividends_move_levels
                           else math.prod(action.share_factor for action in here))
            self.bars[day] = _Bar(*prices, here, reference, adjust)
            prev_day, prev_close = day, prices[3]
        later = [s for s in sessions if prev_day is None or s > prev_day]
        if later:
            self.problem = (later[0], f"{symbol} 日線只到 {prev_day}，應該有 {last_session}" if prev_day
                            else f"{symbol} 沒有日線")

    def _reference(self, day, prices, here, prev_close) -> float | None:
        """The previous close after `here`; sets `problem` when the bar cannot be priced."""
        if not all(math.isfinite(x) and x > 0 for x in prices):
            self.problem = (day, f"{self.symbol} {day} 日線價格無效")
            return None
        if prev_close is None:
            if here:
                self.problem = (day, f"{self.symbol} {day} 有公司行動，但沒有前一日收盤可以調整")
            return None
        if not math.isfinite(prev_close) or prev_close <= 0:
            self.problem = (day, f"{self.symbol} {day} 前一日收盤無效")
            return None
        reference = prev_close
        for action in here:
            if not (math.isfinite(action.cash) and math.isfinite(action.share_factor) and action.share_factor > 0):
                self.problem = (day, f"{self.symbol} {day} 公司行動的數值無效：{action}")
                return None
            reference = (reference - action.cash) / action.share_factor
            if not math.isfinite(reference) or reference <= 0:
                self.problem = (day, f"{self.symbol} {day} 公司行動調整後的參考價 ≤ 0")
                return None
        if not self.rules.limits:
            return reference
        bound = limit_pct(day.isoformat(), self.leveraged) / 100 + GAP_TOLERANCE
        if max(abs(x / reference - 1) for x in prices) > bound:
            self.problem = (day, f"{self.symbol} {day} 價格相對參考價 {reference:.2f} 變動超過 {bound:.0%}"
                                 "（漲跌停加 1 個百分點），公司行動解釋不了")
        return reference

    def failed_by(self, day: date) -> str | None:
        return self.problem[1] if self.problem and self.problem[0] <= day else None

    def fillable(self, bar: _Bar, day: date, side: str) -> bool:
        if not self.rules.limits:
            return True
        reference = bar.reference if bar.reference is not None else math.nan
        return fillable_bar(bar.open, bar.high, bar.low, bar.close, reference, day.isoformat(), side, self.leveraged)


def _apply_actions(bar: _Bar, day: date, shares: float, events: list) -> tuple[float, float]:
    """Shares after the bar's actions and the cash they paid; actions apply before the open."""
    received = 0.0
    for action in bar.actions:
        if action.cash and shares:
            received += shares * action.cash
            events.append(Event(day, "cash_dividend", action.cash, shares, shares * action.cash))
        if action.share_factor != 1 and shares:
            events.append(Event(day, "share_change", None, shares * action.share_factor, None, action.kind))
            shares *= action.share_factor
    return shares, received


# ---------------------------------------------------------------- templates

class _Replay:
    def __init__(self, order, start, sessions, bars, actions):
        self.order, self.start, self.sessions = order, start, sessions
        self.bars, self.actions = bars, actions
        self.events: list[Event] = []
        self.positions: list[Position] = []
        self._series: dict[tuple[str, date], _Series] = {}

    def series(self, symbol: str, start: date | None = None) -> _Series:
        start = start or self.start
        if (symbol, start) not in self._series:
            leveraged = (STRESS_CLASSES[self.order["stress_class"]].leveraged
                         if symbol == self.order["trade_symbol"] else is_leveraged(symbol))
            actions = self.actions.get(symbol, KeyError(f"{symbol} 沒有公司行動資料"))
            sessions = [s for s in self.sessions if s >= start]
            self._series[(symbol, start)] = _Series(symbol, self.bars.get(symbol), actions, start, sessions, leveraged)
        return self._series[(symbol, start)]

    def result(self, status, invested, value, benchmarks=(), problem=""):
        ret = value / invested - 1 if value is not None and invested else None
        return OrderResult(self.order["id"], status, tuple(self.events), tuple(self.positions), invested,
                           value, ret, tuple(benchmarks), problem)


def _replay_dca(run: _Replay) -> OrderResult:
    order = run.order
    trade = run.series(order["trade_symbol"])
    shares = free = pending = invested = 0.0
    month, last_close, buys = None, None, []
    for day in run.sessions:
        problem = trade.failed_by(day)
        if problem:
            return run.result("not_evaluated", invested, None, problem=problem)
        bar = trade.bars.get(day)
        if bar:
            shares, received = _apply_actions(bar, day, shares, run.events)
            free += received
        if (day.year, day.month) != month:
            month = (day.year, day.month)
            pending, free = pending + DCA_CONTRIBUTION + free, 0.0
            invested += DCA_CONTRIBUTION
            buys.append((day, DCA_CONTRIBUTION))
            run.events.append(Event(day, "contribution", cash=DCA_CONTRIBUTION))
        if pending > 0:
            if bar is None:
                run.events.append(Event(day, "deferred", reason="停牌"))
            elif not trade.fillable(bar, day, "buy"):
                run.events.append(Event(day, "deferred", reason="一字鎖死"))
            else:
                bought = pending / (bar.open * (1 + BUY_FEE))
                run.events.append(Event(day, "buy", bar.open, bought, -pending))
                shares, pending = shares + bought, 0.0
        last_close = bar.close if bar else last_close
        market = shares * last_close if shares else 0.0
        run.positions.append(Position(day, shares, free + pending, market, bar is None))
    value = run.positions[-1].market_value + run.positions[-1].cash
    benchmark = _leg(run, TW_BENCHMARK, TW_BENCHMARK, buys, None, reinvest=True)
    return run.result("holding" if shares else "waiting", invested, value, [benchmark])


def market_benchmarks(order: dict) -> list[str]:
    if market_of(order["trade_symbol"]) == "tw":
        return [TW_BENCHMARK]
    return [US_BENCHMARK] + [order["benchmark"]] * (order["benchmark"] != US_BENCHMARK)


def _signal_close(signal: _Series, day: date) -> float | None:
    bar = signal.bars.get(day)
    return bar.close * bar.adjust if bar else None


def _replay_single(run: _Replay, can_enter, close_session) -> OrderResult:
    order, entry, exit_ = run.order, run.order["entry"], run.order["exit"]
    trade, signal = run.series(order["trade_symbol"]), run.series(order["signal_symbol"])
    rules = MARKETS[market_of(order["trade_symbol"])]
    tax = sell_tax(order["trade_symbol"], STRESS_CLASSES[order["stress_class"]].etf)
    state = "pending_buy" if entry["kind"] == "next_open" else "waiting"
    shares = cash = invested = 0.0
    waited = held = 0
    last_close = fill_day = exit_day = None
    close_pending = close_session is not None

    def not_entered(day, reason):
        run.events.append(Event(day, "not_entered", reason=reason))
        return "not_entered"

    for day in run.sessions:
        problem = trade.failed_by(day) or signal.failed_by(day)
        if problem:
            return run.result("not_evaluated", invested, None, problem=problem)
        bar = trade.bars.get(day)
        if bar:
            shares, received = _apply_actions(bar, day, shares, run.events)
            cash += received
        if close_pending and day >= close_session:
            close_pending = False
            if state in ("waiting", "pending_buy"):
                state = not_entered(day, "提前結束")
            elif state == "holding":
                state = "pending_sell"
                run.events.append(Event(day, "exit_signal", reason="提前平倉"))
        if state == "pending_buy":
            gate = can_enter(order, day)
            if gate.action not in GATE_ACTIONS:
                raise ValueError(f"can_enter 要回傳 {sorted(GATE_ACTIONS)} 之一，收到 {gate.action!r}")
            if gate.action == "reject":
                state = not_entered(day, gate.reason)
            elif gate.action == "defer":
                run.events.append(Event(day, "deferred", reason=gate.reason))
            elif bar is None:
                run.events.append(Event(day, "deferred", reason="停牌"))
            elif not trade.fillable(bar, day, "buy"):
                run.events.append(Event(day, "deferred", reason="一字鎖死"))
            else:
                shares, invested, state, fill_day = UNIT_CASH / (bar.open * (1 + rules.buy_fee)), UNIT_CASH, "holding", day
                run.events.append(Event(day, "buy", bar.open, shares, -UNIT_CASH))
        elif state == "pending_sell":
            if bar is None:
                run.events.append(Event(day, "deferred", reason="停牌"))
            elif not trade.fillable(bar, day, "sell"):
                run.events.append(Event(day, "deferred", reason="一字鎖死"))
            else:
                proceeds = shares * bar.open * (1 - rules.sell_fee - tax)
                run.events.append(Event(day, "sell", bar.open, shares, proceeds))
                shares, cash, state, exit_day = 0.0, cash + proceeds, "closed", day
        last_close = bar.close if bar else last_close
        level = _signal_close(signal, day)
        if state == "holding":
            held += 1
            reason = None
            if level is not None and level <= exit_["stop"]:
                reason = "觸及失效線"
            elif level is not None and "target" in exit_ and level >= exit_["target"]:
                reason = "達到目標"
            elif held >= exit_["max_horizon_sessions"]:
                reason = "到期"
            if reason:
                state = "pending_sell"
                run.events.append(Event(day, "exit_signal", level, reason=reason))
        elif state == "waiting":
            waited += 1
            touched = level is not None and (level <= entry["level"] if entry["op"] == "<=" else level >= entry["level"])
            if level is not None and level <= exit_["stop"]:
                state = not_entered(day, "先觸及失效線")
            elif touched:
                state = "pending_buy"
                run.events.append(Event(day, "trigger", level))
            elif waited >= entry["valid_sessions"]:
                state = not_entered(day, "過期")
        market = shares * last_close if shares else 0.0
        run.positions.append(Position(day, shares, cash, market, bar is None))
        if state in ("closed", "not_entered"):
            break
    status = {"waiting": "waiting", "pending_buy": "waiting", "holding": "holding", "pending_sell": "holding",
              "closed": "closed", "not_entered": "not_entered"}[state]
    if fill_day is None:
        return run.result(status, invested, None)
    last = run.positions[-1]
    benchmarks = [_leg(run, name, name, [(fill_day, UNIT_CASH)], exit_day, reinvest=False)
                  for name in market_benchmarks(order)]
    if order["stress_class"] in HOLD_BENCHMARK_CLASSES:
        symbol = order["trade_symbol"]
        benchmarks.append(_leg(run, f"hold:{symbol}", symbol, [(run.start, UNIT_CASH)], exit_day, reinvest=False))
    return run.result(status, invested, last.market_value + last.cash, benchmarks)


def _leg(run: _Replay, name, symbol, buys, sell_day, reinvest) -> BenchmarkResult:
    """Buy `symbol` at the open of each (day, amount) and sell all at `sell_day`'s open; locks are ignored.

    A day without a bar moves the trade to the next bar. Dividends wait for the next buy when
    `reinvest` (the dca rule), otherwise they stay as cash.
    """
    series = run.series(symbol, buys[0][0])
    rules, tax = MARKETS[market_of(symbol)], sell_tax(symbol, is_etf(symbol))
    shares = cash = free = pending = invested = 0.0
    last_close, queue = None, list(buys)
    for day in (s for s in run.sessions if s >= buys[0][0]):
        problem = series.failed_by(day)
        if problem:
            return BenchmarkResult(name, symbol, invested, not_evaluated=problem)
        bar = series.bars.get(day)
        if bar:
            shares, received = _apply_actions(bar, day, shares, [])
            free, cash = (free + received, cash) if reinvest else (free, cash + received)
        while queue and queue[0][0] <= day:
            amount = queue.pop(0)[1]
            pending, invested = pending + amount + (free if reinvest else 0.0), invested + amount
            free = 0.0 if reinvest else free
        if bar and pending > 0:
            shares, pending = shares + pending / (bar.open * (1 + rules.buy_fee)), 0.0
        if bar and sell_day is not None and day >= sell_day and shares:
            cash, shares = cash + shares * bar.open * (1 - rules.sell_fee - tax), 0.0
        last_close = bar.close if bar else last_close
        if sell_day is not None and day >= sell_day and not shares and not pending:
            break
    value = (shares * last_close if shares else 0.0) + cash + free + pending
    return BenchmarkResult(name, symbol, invested, value, value / invested - 1 if invested else None)


def hold_benchmark(symbol: str, start: date, sessions: Sequence[date], bars: Mapping[str, pd.DataFrame],
                   actions: Mapping[str, list[Action] | Exception], amount: float = UNIT_CASH) -> BenchmarkResult:
    """`amount` of `symbol` bought at `start`'s open and held through the last of `sessions`, priced like an
    order's benchmark leg; cash dividends stay as cash."""
    sessions = sorted({s for s in sessions if s >= start})
    if not sessions or sessions[0] != start:
        raise ValueError(f"sessions 要從起算日 {start} 開始")
    run = _Replay({"id": f"hold:{symbol}", "trade_symbol": None}, start, sessions, bars, actions)
    return _leg(run, symbol, symbol, [(start, amount)], None, reinvest=False)


def replay_order(order: dict, start: date, sessions: Sequence[date], bars: Mapping[str, pd.DataFrame],
                 actions: Mapping[str, list[Action] | Exception],
                 can_enter: Callable[[dict, date], Gate] = always_enter,
                 close_session: date | None = None) -> OrderResult:
    """Replay one order (its First seen version) from `start` through the last of `sessions`.

    `sessions` are the order's market sessions (XNYS for a US order); a symbol without a bar on one that has later bars is
    suspended, a symbol whose bars stop early is stale. `bars` and `actions` hold every symbol the
    order and its benchmarks use, from a few sessions before `start`; TAIEX takes []. `close_session`
    is when a close_event takes effect (`start_session` of its First seen).
    """
    sessions = sorted({s for s in sessions if s >= start})
    if not sessions or sessions[0] != start:
        raise ValueError(f"sessions 要從起算日 {start} 開始")
    run = _Replay(order, start, sessions, bars, actions)
    if order["template"] == "dca":
        if close_session is not None:
            raise ValueError(f"{order['id']}: dca 沒有 close_event")
        return _replay_dca(run)
    return _replay_single(run, can_enter, close_session)

