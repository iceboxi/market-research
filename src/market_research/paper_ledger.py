"""Paper ledgers (#218, #251): orders combined into the verified (dca) and experimental ledgers.

Invariant: an entry on session t is judged on the ledger at t−1's close plus the orders already filled
on t (earlier First seen, then id), and every order counts in its First seen version, deleted or edited
ones included. A ledger day with a holding order that cannot be priced is not_evaluated, never zero.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
import heapq
import math
from typing import Callable, Mapping, Sequence

import pandas as pd

from market_research.corporate_actions import Action
from market_research.paper_orders import TW_BENCHMARK, PaperBook, start_session, stress_loss
from market_research.paper_replay import UNIT_CASH, Gate, OrderResult, always_enter, hold_benchmark, replay_order
from market_research.rule_backtest import xirr

EXPERIMENTAL_CAPITAL = 1_000_000.0
RISK_BUDGET = 0.60
EXPOSURE_CAP = 1.05
EXPOSURE_WEIGHT = {"tw_index_etf": 1.0, "tw_2x_etf": 2.0}  # TAIEX exposure per NT$ held
MAX_UNITS_PER_SYMBOL = 2
HALT_DRAWDOWN = -0.50
ANNUALIZE_AFTER_DAYS = 180
CONCLUDE_AFTER_MONTHS, CONCLUDE_AFTER_SETTLED = 6, 10

ResultsFn = Callable[[dict, date, Callable[[dict, date], Gate], "date | None"], OrderResult]
BenchmarkFn = Callable[[date, date], float | None]  # (start, as_of) → 0050 buy-and-hold return


@dataclass(frozen=True)
class NavPoint:
    date: date
    nav: float | None
    cash: float | None
    halted: bool = False
    not_evaluated: str = ""


@dataclass(frozen=True)
class Metrics:
    as_of: date | None  # the last complete day; later days are not_evaluated
    days: int
    cumulative_return: float | None
    max_drawdown: float | None
    return_over_mdd: float | None
    annualized_twr: float | None
    xirr: float | None
    benchmark_return: float | None
    settled_orders: int
    conclusion: str  # 只記錄 | 可以下結論


@dataclass(frozen=True)
class Halt:
    date: date
    nav: float
    high_water: float


@dataclass(frozen=True)
class Resume:
    id: str
    date: date
    applied: bool  # False: the ledger was not halted that day, so the high water did not reset


@dataclass(frozen=True)
class LedgerSummary:
    name: str
    start: date | None
    nav: tuple[NavPoint, ...]
    metrics: Metrics
    halts: tuple[Halt, ...] = ()
    resumes: tuple[Resume, ...] = ()


@dataclass(frozen=True)
class OrderEntry:
    id: str
    ledger: str
    template: str
    trade_symbol: str
    first_seen: datetime
    start: date | None
    status: str  # not_started | waiting | holding | closed | not_entered | not_evaluated
    reason: str
    edited: bool
    deleted: bool
    order: dict  # the First seen version, whose levels the replay used
    result: OrderResult | None


@dataclass(frozen=True)
class LedgerReport:
    as_of: date
    ledgers: tuple[LedgerSummary, ...]
    orders: tuple[OrderEntry, ...]

    def to_json(self) -> dict:
        return {"schema": 1, **_plain(self)}


def _plain(value):
    if is_dataclass(value):
        return {f.name: _plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


# ---------------------------------------------------------------- orders

@dataclass
class _Order:
    id: str
    entry: dict
    first_seen: datetime
    start: date | None
    close_session: date | None
    edited: bool
    deleted: bool
    result: OrderResult | None = None


def _effective(first_seen: datetime, sessions: Sequence[date], closed_sessions) -> date | None:
    """The session a record merged at `first_seen` takes effect, or None when that is after the last one."""
    day = start_session(first_seen, closed_sessions)
    if day > sessions[-1]:
        return None
    if day not in sessions:
        raise ValueError(f"{day} 不在 sessions 裡：sessions 和 closed_sessions 要用同一份交易日曆")
    return day


def _orders(book: PaperBook, history: dict, sessions: Sequence[date], closed_sessions) -> list[_Order]:
    current = {order["id"]: order for order in book.orders}
    orders = []
    for oid, record in sorted(history.items(), key=lambda item: (item[1]["first_seen"], item[0])):
        if record["section"] != "orders":
            continue
        entry, now = record["entry"], current.get(oid)
        close = record["field_first_seen"].get("close_event")
        orders.append(_Order(
            oid, entry, record["first_seen"],
            _effective(record["first_seen"], sessions, closed_sessions),
            _effective(close["first_seen"], sessions, closed_sessions) if close else None,
            edited=now is not None and (_without_close(now) != _without_close(entry)
                                        or (close is not None and now.get("close_event") != close["value"])),
            deleted=now is None,
        ))
    return orders


def _without_close(order: dict) -> dict:
    return {key: value for key, value in order.items() if key != "close_event"}


def _entry(order: _Order) -> OrderEntry:
    result = order.result
    if result is None:
        status, reason = "not_started", ""
    else:
        status = result.status
        reason = result.not_evaluated or next((e.reason for e in result.events if e.kind == "not_entered"), "")
    return OrderEntry(order.id, order.entry["ledger"], order.entry["template"], order.entry["trade_symbol"],
                      order.first_seen, order.start, status, reason, order.edited, order.deleted, order.entry, result)


def _value_on(result: OrderResult, day: date) -> float | None:
    position = next((p for p in result.positions if p.date == day), None)
    return None if position is None else position.market_value + position.cash


# ---------------------------------------------------------------- experimental ledger

class _Track:
    """An order's money in its ledger: nothing before the fill, its position while held, its proceeds after.

    Dividends paid while held count in the NAV but stay with the order until it closes (#218 計價).
    """

    def __init__(self, order: _Order):
        result = order.result
        self.order = order
        self.positions = {p.date: p for p in result.positions}
        self.fill = next((e.date for e in result.events if e.kind == "buy"), None)
        self.exit = next((e.date for e in result.events if e.kind == "sell"), None)

    def holding(self, day: date) -> bool:
        return self.fill is not None and self.fill <= day and (self.exit is None or day < self.exit)

    def change(self, day: date) -> tuple[float, float] | None:
        """(NAV change, cash change) against not having the order; None when the held order has no price."""
        if self.fill is None or day < self.fill:
            return 0.0, 0.0
        if not self.holding(day):
            pnl = self.order.result.value - UNIT_CASH
            return pnl, pnl
        position = self.positions.get(day)
        if position is None:
            return None
        return position.market_value + position.cash - UNIT_CASH, -UNIT_CASH


@dataclass(frozen=True)
class _State:
    nav: float
    cash: float
    holdings: tuple[tuple[str, str, float], ...]  # (trade symbol, stress class, market value)
    halted: bool
    not_evaluated: str = ""


class _Experimental:
    def __init__(self, orders: list[_Order], sessions: Sequence[date], resume_days: dict[date, list[str]]):
        self.orders, self.sessions, self.resume_days = orders, list(sessions), resume_days
        self.start = min((o.start for o in orders), default=None)

    def series(self, tracks: list[_Track], through: date | None = None):
        """(NavPoints from the ledger start, halts, resumes); the halt is judged on evaluated closes only.

        The high water starts at the capital, like the reported drawdown, and at a resume restarts from
        that day's close.
        """
        points, halts, resumes = [], [], []
        halted, high = False, EXPERIMENTAL_CAPITAL
        for day in self.sessions:
            if self.start is None or day < self.start or (through is not None and day > through):
                continue
            for rid in self.resume_days.get(day, ()):
                resumes.append(Resume(rid, day, halted))
                if halted:
                    halted, high = False, None
            changes = [track.change(day) for track in tracks]
            stuck = [track.order for track, change in zip(tracks, changes) if change is None]
            if stuck:
                reason = "；".join(f"{o.id}：{o.result.not_evaluated or '沒有這天的持倉'}" for o in stuck)
                points.append(NavPoint(day, None, None, halted, reason))
                continue
            nav = EXPERIMENTAL_CAPITAL + sum(change[0] for change in changes)
            cash = EXPERIMENTAL_CAPITAL + sum(change[1] for change in changes)
            high = nav if high is None else max(high, nav)
            if not halted and nav <= high * (1 + HALT_DRAWDOWN):
                halted = True
                halts.append(Halt(day, nav, high))
            points.append(NavPoint(day, nav, cash, halted))
        return points, halts, resumes

    def state(self, tracks: list[_Track], day: date) -> _State:
        """The ledger at the close before `day`, with a resume taking effect on `day` applied."""
        index = self.sessions.index(day)
        prev = self.sessions[index - 1] if index else None
        if prev is None or prev < self.start:
            return _State(EXPERIMENTAL_CAPITAL, EXPERIMENTAL_CAPITAL, (), False)
        point = self.series(tracks, prev)[0][-1]
        if point.nav is None:
            return _State(math.nan, math.nan, (), point.halted, f"帳本 {prev} 無法評估：{point.not_evaluated}")
        holdings = tuple((t.order.entry["trade_symbol"], t.order.entry["stress_class"], t.positions[prev].market_value)
                         for t in tracks if t.holding(prev))
        return _State(point.nav, point.cash, holdings, point.halted and day not in self.resume_days)

    def decide(self, order: _Order, day: date, finished: list[_Order]) -> Gate:
        tracks = [_Track(o) for o in finished]
        state = self.state(tracks, day)
        if state.not_evaluated:
            return Gate("defer", state.not_evaluated)
        if state.halted:
            return Gate("reject", "停止新增：帳本從高點回撤到 −50%，要等 resume")
        symbol, stress_class = order.entry["trade_symbol"], order.entry["stress_class"]
        new = [(t.order.entry["trade_symbol"], t.order.entry["stress_class"]) for t in tracks if t.fill == day]
        new.append((symbol, stress_class))
        reasons = []
        cash = state.cash - UNIT_CASH * (len(new) - 1)
        if cash < UNIT_CASH:
            reasons.append(f"現金 {cash:,.0f} 不足 {UNIT_CASH:,.0f}")
        units = sum(1 for held, *_ in (*state.holdings, *new) if held == symbol)
        if units > MAX_UNITS_PER_SYMBOL:
            reasons.append(f"{symbol} 會變成 {units} 單位，上限 {MAX_UNITS_PER_SYMBOL}")
        risk = (sum(value * stress_loss(cls, day) for _, cls, value in state.holdings)
                + sum(UNIT_CASH * stress_loss(cls, day) for _, cls in new)) / state.nav
        if risk > RISK_BUDGET:
            reasons.append(f"風險預算 {risk:.1%} 超過 {RISK_BUDGET:.0%}")
        if stress_class in EXPOSURE_WEIGHT:
            exposure = (sum(value * EXPOSURE_WEIGHT.get(cls, 0.0) for _, cls, value in state.holdings)
                        + sum(UNIT_CASH * EXPOSURE_WEIGHT.get(cls, 0.0) for _, cls in new)) / state.nav
            if exposure > EXPOSURE_CAP:
                reasons.append(f"0050＋00631L 曝險 {exposure:.2f} 倍超過 {EXPOSURE_CAP} 倍")
        return Gate("reject", "；".join(reasons)) if reasons else Gate("enter")

    def run(self, results_fn: ResultsFn) -> None:
        """Replay every order, deciding entries in session, First seen, id order."""
        decisions: dict[str, dict[date, Gate]] = {o.id: {} for o in self.orders}

        def probe(order: _Order) -> date | None:
            """Replay with the decisions so far; the first session still waiting for one, else None."""
            asked = []

            def gate(_, day):
                if day in decisions[order.id]:
                    return decisions[order.id][day]
                asked.append(day)
                return Gate("defer", "等待帳本判定")
            order.result = results_fn(order.entry, order.start, gate, order.close_session)
            return asked[0] if asked else None

        queue, finished = [], []

        def schedule(order: _Order) -> None:
            day = probe(order)
            if day is None:
                finished.append(order)
            else:
                heapq.heappush(queue, (day, order.first_seen, order.id, order))

        for order in self.orders:
            schedule(order)
        while queue:
            day, _, _, order = heapq.heappop(queue)
            decisions[order.id][day] = self.decide(order, day, finished)
            schedule(order)


# ---------------------------------------------------------------- metrics

def _months_later(day: date, months: int) -> date:
    year, month = divmod(day.month - 1 + months, 12)
    year, month = day.year + year, month + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _complete(points: Sequence[NavPoint]) -> list[NavPoint]:
    """The points up to the last complete day: metrics stop at the first not_evaluated day (#218)."""
    complete = []
    for point in points:
        if point.nav is None:
            break
        complete.append(point)
    return complete


def _metrics(points: Sequence[NavPoint], flows: dict[date, float], start: date | None, settled: int,
             benchmark_return: float | None, needs_settled: bool) -> Metrics:
    evaluated = _complete(points)
    if not evaluated:
        return Metrics(None, 0, None, None, None, None, None, benchmark_return, settled, "只記錄")
    level, prev, peak, mdd = 1.0, 0.0, 1.0, 0.0
    for point in evaluated:
        level *= point.nav / (prev + flows.get(point.date, 0.0))
        peak = max(peak, level)
        mdd = min(mdd, level / peak - 1)
        prev = point.nav
    as_of = evaluated[-1].date
    days = (as_of - start).days
    annualized = rate = None
    if days >= ANNUALIZE_AFTER_DAYS:
        annualized = level ** (365 / days) - 1
        cash_flows = [(d.isoformat(), -amount) for d, amount in sorted(flows.items()) if d <= as_of]
        try:
            rate = xirr(cash_flows + [(as_of.isoformat(), evaluated[-1].nav)])
        except ValueError:  # xirr has no root in [−99%, 1000%]: shown as missing rather than clipped
            rate = None
    concluded = (_months_later(start, CONCLUDE_AFTER_MONTHS) <= as_of
                 and (not needs_settled or settled >= CONCLUDE_AFTER_SETTLED))
    return Metrics(as_of, days, level - 1, mdd, (level - 1) / -mdd if mdd < 0 else None, annualized, rate,
                   benchmark_return, settled, "可以下結論" if concluded else "只記錄")


# ---------------------------------------------------------------- ledgers

def _verified(orders: list[_Order], sessions: Sequence[date], results_fn: ResultsFn) -> LedgerSummary:
    for order in orders:
        order.result = results_fn(order.entry, order.start, always_enter, None)
    start = min((o.start for o in orders), default=None)
    flows: dict[date, float] = {}
    for order in orders:
        for event in order.result.events:
            if event.kind == "contribution":
                flows[event.date] = flows.get(event.date, 0.0) + event.cash
    points = []
    for day in (s for s in sessions if start is not None and s >= start):
        started = [o for o in orders if o.start <= day]
        values = [_value_on(o.result, day) for o in started]
        if any(v is None for v in values):
            reason = "；".join(f"{o.id}：{o.result.not_evaluated or '沒有這天的持倉'}"
                              for o, v in zip(started, values) if v is None)
            points.append(NavPoint(day, None, None, False, reason))
        else:
            cash = sum(next(p.cash for p in o.result.positions if p.date == day) for o in started)
            points.append(NavPoint(day, sum(values), cash))
    return LedgerSummary("verified", start, tuple(points), _metrics(points, flows, start, 0, None, False))


def _experimental(orders: list[_Order], sessions: Sequence[date], resume_days, results_fn: ResultsFn,
                  benchmark_fn: BenchmarkFn) -> LedgerSummary:
    ledger = _Experimental(orders, sessions, resume_days)
    ledger.run(results_fn)
    tracks = [_Track(o) for o in orders]
    points, halts, resumes = ledger.series(tracks)
    complete = _complete(points)
    as_of = complete[-1].date if complete else None
    settled = sum(1 for t in tracks if as_of is not None and t.exit is not None and t.exit <= as_of)
    benchmark_return = benchmark_fn(ledger.start, as_of) if as_of is not None else None
    flows = {ledger.start: EXPERIMENTAL_CAPITAL} if ledger.start else {}
    metrics = _metrics(points, flows, ledger.start, settled, benchmark_return, True)
    return LedgerSummary("experimental", ledger.start, tuple(points), metrics, tuple(halts), tuple(resumes))


def build_ledgers(book: PaperBook, history: dict, sessions: Sequence[date], bars: Mapping[str, pd.DataFrame],
                  actions: Mapping[str, list[Action] | Exception], closed_sessions=()) -> LedgerReport:
    """Both ledgers and every order, through the last of `sessions`.

    `history` is `order_history` on main and `book` the current file, for the 合併後改過 and 已刪除
    marks. `sessions` are the market's sessions without `closed_sessions`, the calendar `start_session`
    uses; `bars` and `actions` are what `replay_order` takes, with 0050.TW from the earliest start.
    """
    sessions = sorted(set(sessions))
    if not sessions:
        raise ValueError("sessions 是空的")

    def results_fn(order, start, can_enter, close_session):
        return replay_order(order, start, sessions, bars, actions, can_enter, close_session)

    def benchmark_fn(start, as_of):
        held = hold_benchmark(TW_BENCHMARK, start, [s for s in sessions if s <= as_of], bars, actions)
        return None if held.not_evaluated else held.ret

    orders = _orders(book, history, sessions, closed_sessions)
    started = [o for o in orders if o.start is not None]
    resume_days: dict[date, list[str]] = {}
    for rid, record in sorted(history.items(), key=lambda item: (item[1]["first_seen"], item[0])):
        if record["section"] == "resumes" and record["entry"].get("ledger") == "experimental":
            day = _effective(record["first_seen"], sessions, closed_sessions)
            if day is not None:
                resume_days.setdefault(day, []).append(rid)
    ledgers = (
        _verified([o for o in started if o.entry["ledger"] == "verified"], sessions, results_fn),
        _experimental([o for o in started if o.entry["ledger"] == "experimental"], sessions, resume_days,
                      results_fn, benchmark_fn),
    )
    return LedgerReport(sessions[-1], ledgers, tuple(_entry(o) for o in orders))
