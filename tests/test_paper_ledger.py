"""#251: orders combined into the two paper ledgers; expected values are hand-computed from #218 and risk-policy."""
from datetime import date, datetime, time, timedelta
import json
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
import pytest
from pytest import approx

from market_research import paper_orders
from market_research.corporate_actions import Action
from market_research.paper_ledger import Halt, Resume, build_ledgers
from market_research.paper_orders import PaperBook
from market_research.paper_replay import UNIT_CASH

F = 0.001425
STOCK_OUT = 1 - F - 0.003
PRE = date(2026, 12, 31)
D = [s.date() for s in xcals.get_calendar("XTAI").sessions_in_range("2027-01-04", "2027-08-31")]
TPE = ZoneInfo("Asia/Taipei")
SHARES_AT_100 = UNIT_CASH / (100 * (1 + F))
STOCKS = ["2330.TW", "2317.TW", "2454.TW", "2303.TW", "2412.TW", "2882.TW", "2881.TW"]
INDEX_ETFS = ["0050.TW", "006208.TW", "00692.TW", "00850.TW", "00878.TW"]
HALTED = "停止新增：帳本從高點回撤到 −50%，要等 resume"


def merged_for(day, hour=20):
    """A merge time whose next TW open is `day`: an evening on the calendar day before."""
    return datetime.combine(day - timedelta(days=1), time(hour), TPE)


def order(oid, symbol="2330.TW", stress="tw_stock", **exit_):
    return {"id": oid, "ledger": "experimental", "template": "single_leg", "source": "x.md#y",
            "signal_symbol": symbol, "trade_symbol": symbol, "stress_class": stress, "units": 1,
            "entry": {"kind": "next_open"}, "benchmark": "0050.TW",
            "exit": {"stop": 1, "max_horizon_sessions": 252} | exit_}


DCA = {"id": "O-20270104-dca", "ledger": "verified", "template": "dca", "source": "x.md#y",
       "signal_symbol": "0050.TW", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf", "units": 1,
       "benchmark": "0050.TW"}


def rec(entry, day, hour=20, section="orders", close_day=None):
    seen = merged_for(day, hour)
    fields = {key: {"first_seen": seen, "commit": "c1", "value": value} for key, value in entry.items()}
    if close_day:
        fields["close_event"] = {"first_seen": merged_for(close_day), "commit": "c2", "value": {"reason": "x"}}
    return {"section": section, "first_seen": seen, "commit": "c1", "entry": entry, "field_first_seen": fields}


def resume(rid, day):
    return rec({"id": rid, "ledger": "experimental", "reason": "x", "policy": "risk-policy.md#y"}, day,
               section="resumes")


def line(*closes):
    """{day: (open, close)}: closes[0] on PRE, then D[0], D[1], …; each open is the previous close, then flat."""
    rows, prev = {PRE: (closes[0], closes[0])}, closes[0]
    for i, day in enumerate(D):
        close = closes[i + 1] if i + 1 < len(closes) else prev
        rows[day], prev = (prev, close), close
    return rows


def frame(rows):
    data = [(pd.Timestamp(day), row[0], max(row), min(row), row[-1]) for day, row in rows.items()]
    return pd.DataFrame(data, columns=["date", "open", "high", "low", "close"]).set_index("date")


def build(records, last, data=None, book=None, sessions=None, actions=None, closed_sessions=()):
    sessions = [d for d in D if d <= last] if sessions is None else sessions
    orders = [r["entry"] for r in records if r["section"] == "orders"]
    data = {symbol: line(100) for symbol in {o["trade_symbol"] for o in orders} | {"0050.TW"}} | (data or {})
    bars = {symbol: frame(rows) for symbol, rows in data.items()}
    actions = {symbol: [] for symbol in data} | (actions or {})
    book = PaperBook(orders=tuple(orders)) if book is None else book
    return build_ledgers(book, {r["entry"]["id"]: r for r in records}, sessions, bars, actions, closed_sessions)


def status(report):
    return {o.id: (o.status, o.reason) for o in report.orders}


def experimental(report):
    return report.ledgers[1]


def kinds(entry):
    return [(e.date, e.kind, e.reason) for e in entry.result.events]


def test_a_flow_on_a_not_evaluated_day_joins_the_next_evaluated_day():
    from market_research.paper_ledger import NavPoint, _metrics
    points = [NavPoint(D[0], 10_000.0, 0.0), NavPoint(D[1], None, None, False, "x"), NavPoint(D[2], 21_000.0, 0.0)]
    metrics = _metrics(points, {D[0]: 10_000.0, D[1]: 10_000.0}, D[0], 0, None, False)
    assert (metrics.as_of, metrics.cumulative_return) == (D[2], approx(0.05))  # 21,000 ÷ (10,000 + 10,000)


# ---------------------------------------------------------------- entry checks

def test_the_seventh_stock_order_is_rejected_by_the_risk_budget():
    report = build([rec(order(f"O-20270104-{i:02d}", s), D[0]) for i, s in enumerate(STOCKS)], last=D[1])
    assert [status(report)[f"O-20270104-{i:02d}"] for i in range(7)] == \
        [("holding", "")] * 6 + [("not_entered", "風險預算 67.9% 超過 60%")]  # 7 × 97,000 ÷ 1,000,000
    day0 = experimental(report).nav[0]
    assert (day0.nav, day0.cash) == (approx(400_000 + 6 * SHARES_AT_100 * 100), approx(400_000))


def test_a_second_00631L_unit_is_rejected_by_the_exposure_cap():
    first = [rec(order(f"O-20270104-{i:02d}", s, "tw_index_etf"), D[0]) for i, s in enumerate(INDEX_ETFS[:2] * 2)]
    first += [rec(order(f"O-20270104-1{i}", s, "tw_2x_etf"), D[0])
              for i, s in enumerate(["00675L.TW", "00675L.TW", "00631L.TW"])]
    second = rec(order("O-20270105-00", "00631L.TW", "tw_2x_etf"), D[1])
    report = build([*first, second], last=D[1])
    held = SHARES_AT_100 * 100
    nav = 300_000 + 7 * held
    exposure = (4 * held + 2 * 3 * held + 2 * UNIT_CASH) / nav
    assert f"{exposure:.2f}" == "1.20"
    assert {status(report)[r["entry"]["id"]] for r in first} == {("holding", "")}
    assert status(report)["O-20270105-00"] == ("not_entered", "0050＋00631L 曝險 1.20 倍超過 1.05 倍")


def test_a_third_unit_of_one_symbol_is_rejected():
    held = [rec(order(f"O-20270104-{i}", "0050.TW", "tw_index_etf"), D[0]) for i in "ab"]
    third = rec(order("O-20270105-a", "0050.TW", "tw_index_etf"), D[1])
    other = rec(order("O-20270105-b", "2330.TW"), D[1])
    report = build([*held, third, other], last=D[1])
    assert status(report)["O-20270105-a"] == ("not_entered", "0050.TW 會變成 3 單位，上限 2")
    assert status(report)["O-20270105-b"] == ("holding", "")


def test_an_order_without_a_unit_of_cash_is_rejected():
    etfs = [rec(order(f"O-20270104-{i:02d}", s, "tw_index_etf"), D[0]) for i, s in enumerate(INDEX_ETFS * 2)]
    eleventh = rec(order("O-20270104-99", "2330.TW"), D[0])
    report = build([*etfs, eleventh], last=D[0])
    assert {status(report)[r["entry"]["id"]] for r in etfs} == {("holding", "")}
    # 10 × 56,000 + 97,000 = 657,000 of 1,000,000
    assert status(report)["O-20270104-99"] == ("not_entered", "現金 0 不足 100,000；風險預算 65.7% 超過 60%")


def test_same_day_orders_go_by_first_seen_then_id():
    late = rec(order("O-20270104-a", STOCKS[0]), D[0], hour=21)
    early = [rec(order(f"O-20270104-{c}", s), D[0]) for c, s in zip("bcdefg", STOCKS[1:])]
    assert status(build([late, *early], last=D[0]))["O-20270104-a"][0] == "not_entered"
    tied = status(build([rec(order(f"O-20270104-{c}", s), D[0]) for c, s in zip("abcdefg", STOCKS)], last=D[0]))
    assert (tied["O-20270104-a"][0], tied["O-20270104-g"][0]) == ("holding", "not_entered")


def test_the_stress_table_in_effect_on_the_entry_day_decides(monkeypatch):
    lower = {"tw_index_etf": 0.56, "tw_2x_etf": 0.84, "tw_stock": 0.85}
    monkeypatch.setattr(paper_orders, "STRESS_LOSS", paper_orders.STRESS_LOSS + ((D[3], lower),))
    six = [rec(order(f"O-20270104-{i}", s), D[0]) for i, s in enumerate(STOCKS[:6])]
    before, after = rec(order("O-20270106-a", "2891.TW"), D[2]), rec(order("O-20270107-a", "2886.TW"), D[3])
    report = build([*six, before, after], last=D[3])
    held, nav = 6 * SHARES_AT_100 * 100, 400_000 + 6 * SHARES_AT_100 * 100
    assert f"{(held * 0.97 + 97_000) / nav:.1%}" == "67.9%"
    assert (held * 0.85 + 85_000) / nav < 0.60 < (held * 0.85 + 97_000) / nav  # both terms use the new table
    assert status(report)["O-20270106-a"] == ("not_entered", "風險預算 67.9% 超過 60%")
    assert status(report)["O-20270107-a"] == ("holding", "")


def test_a_dividend_counts_in_the_nav_and_returns_to_cash_when_the_order_closes():
    report = build([rec(order("O-20270104-a", max_horizon_sessions=3), D[0])], last=D[3],
                   data={"2330.TW": line(100, 100, 95)}, actions={"2330.TW": [Action(D[1], "cash_dividend", cash=5.0)]})
    nav = experimental(report).nav
    assert (nav[1].nav, nav[1].cash) == (approx(900_000 + SHARES_AT_100 * 100), 900_000)
    assert nav[3].cash == approx(900_000 + SHARES_AT_100 * 95 * STOCK_OUT + SHARES_AT_100 * 5)


def test_cash_held_by_open_orders_cannot_fund_a_new_one():
    etfs = [rec(order(f"O-20270104-{i:02d}", s, "tw_index_etf"), D[0]) for i, s in enumerate(INDEX_ETFS * 2)]
    later = rec(order("O-20270106-a", "2330.TW"), D[2])
    dividends = {s: [Action(D[1], "cash_dividend", cash=10.5)] for s in INDEX_ETFS}
    report = build([*etfs, later], last=D[2], actions=dividends,
                   data={s: line(100, 100, 89.5) | {D[1]: (89.5, 89.5)} for s in INDEX_ETFS})
    assert experimental(report).nav[1].cash == 0
    assert status(report)["O-20270106-a"][1].startswith("現金 0 不足 100,000")


def test_holdings_are_valued_at_the_previous_close_not_the_entry_day_close():
    five = [rec(order(f"O-20270104-{i}", s), D[0]) for i, s in enumerate(STOCKS[:5])]
    sixth = rec(order("O-20270105-a", STOCKS[5]), D[1])
    report = build([*five, sixth], last=D[1], data={s: line(100, 100, 110) for s in STOCKS[:5]})
    held = 5 * SHARES_AT_100
    assert (held * 100 * 0.97 + 97_000) / (500_000 + held * 100) < 0.60  # D0's close
    assert (held * 110 * 0.97 + 97_000) / (500_000 + held * 110) > 0.60  # D1's close
    assert status(report)["O-20270105-a"] == ("holding", "")


# ---------------------------------------------------------------- halt and resume

FALL = [100.0, 100.0] + [100 * 0.9 ** k for k in range(1, 19)]  # PRE, D0, then −10% a day through D18


def halt_scenario(resume_day=D[21]):
    six = [rec(order(f"O-20270104-{i}", s), D[0]) for i, s in enumerate(STOCKS[:6])]
    blocked = rec(order("O-20270129-a", "2891.TW"), D[19])
    after = [rec(order("O-20270202-a", "2886.TW"), D[21]), rec(order("O-20270203-a", "2884.TW"), D[22])]
    records = [*six, blocked, *after] + ([resume("R-20270201-a", resume_day)] if resume_day else [])
    return records, {s: line(*FALL) for s in STOCKS[:6]}


def nav_at(k):
    """Experimental NAV at D[k] in the halt scenario: six stocks falling, two flat orders after the resume."""
    stocks = 6 * SHARES_AT_100 * FALL[min(k, 18) + 1]
    added = (k >= 21) + (k >= 22)
    return 400_000 - added * UNIT_CASH + added * SHARES_AT_100 * 100 + stocks


def test_minus_fifty_halts_new_orders_and_a_resume_restarts_the_high_water_but_not_the_drawdown():
    records, data = halt_scenario()
    report = build(records, last=D[22], data=data)
    ledger = experimental(report)
    assert nav_at(16) > 500_000 >= nav_at(17)  # half the capital: the high water before any close
    assert ledger.halts == (Halt(D[17], approx(nav_at(17)), 1_000_000),)
    assert status(report)["O-20270129-a"] == ("not_entered", HALTED)
    assert ledger.resumes == (Resume("R-20270201-a", D[21], True),)
    # still below half the capital on D21, so a high water kept from the start would halt the D22 order
    assert nav_at(21) < 500_000
    assert (status(report)["O-20270202-a"], status(report)["O-20270203-a"]) == (("holding", ""), ("holding", ""))
    assert [p.halted for p in ledger.nav] == [False] * 17 + [True] * 4 + [False] * 2
    assert ledger.metrics.max_drawdown == approx(nav_at(22) / 1_000_000 - 1)


def test_an_entry_is_judged_on_the_previous_close_not_its_own():
    records, data = halt_scenario(resume_day=None)
    on_halt_day = rec(order("O-20270127-a", "2892.TW"), D[17])
    after = rec(order("O-20270128-a", "2880.TW"), D[18])
    report = build([*records[:6], on_halt_day, after], last=D[18], data=data)
    assert [h.date for h in experimental(report).halts] == [D[17]]
    assert status(report)["O-20270127-a"] == ("holding", "")  # D16's close was above half the capital
    assert status(report)["O-20270128-a"] == ("not_entered", HALTED)


def test_a_resume_while_not_halted_does_not_restart_the_high_water():
    records, data = halt_scenario(resume_day=D[10])
    ledger = experimental(build(records, last=D[19], data=data))
    assert ledger.resumes == (Resume("R-20270201-a", D[10], False),)
    assert [h.date for h in ledger.halts] == [D[17]]


def test_only_the_first_of_two_resumes_on_one_day_applies():
    records, data = halt_scenario()
    ledger = experimental(build([*records, resume("R-20270201-b", D[21])], last=D[21], data=data))
    assert ledger.resumes == (Resume("R-20270201-a", D[21], True), Resume("R-20270201-b", D[21], False))


# ---------------------------------------------------------------- not_evaluated, edits and deletions

def test_a_holding_order_without_data_makes_the_ledger_not_evaluated_and_defers_new_orders():
    six = [rec(order(f"O-20270104-{i}", s), D[0]) for i, s in enumerate(STOCKS[:6])]
    new = rec(order("O-20270108-a", "2891.TW"), D[4])
    stale = {s: {d: row for d, row in line(100).items() if d <= D[2]} for s in STOCKS[:6]}
    report = build([*six, new], last=D[5], data=stale)
    ledger = experimental(report)
    assert [p.nav is None for p in ledger.nav] == [False] * 3 + [True] * 3
    assert f"O-20270104-0：2330.TW 日線只到 {D[2]}" in ledger.nav[3].not_evaluated
    assert ledger.halts == ()  # six units valued at zero would be −60%
    assert ledger.metrics.as_of == D[2]
    entry = next(o for o in report.orders if o.id == "O-20270108-a")
    assert entry.status == "waiting"
    assert [(day, kind, reason.split("：")[0]) for day, kind, reason in kinds(entry)] == \
        [(D[4], "deferred", f"帳本 {D[3]} 無法評估"), (D[5], "deferred", f"帳本 {D[4]} 無法評估")]


def test_metrics_stop_at_the_last_complete_day():
    stale = rec(order("O-20270104-a", "2330.TW"), D[0])
    closing = [rec(order(f"O-20270104-{c}", s, "tw_index_etf", max_horizon_sessions=2), D[0])
               for c, s in zip("bcd", INDEX_ETFS)]
    data = {"2330.TW": {d: row for d, row in line(100).items() if d <= D[1]}, "0050.TW": line(100, 100, 102, 104)}
    full = experimental(build([stale, *closing], last=D[4], data=data))
    early = experimental(build([stale, *closing], last=D[1], data=data))
    assert full.metrics == early.metrics
    assert (full.metrics.as_of, full.metrics.settled_orders) == (D[1], 0)
    assert full.metrics.benchmark_return == approx(SHARES_AT_100 * 102 / UNIT_CASH - 1)


def test_the_ledger_benchmark_buys_0050_like_an_order_benchmark():
    data = {"0050.TW": {PRE: (100, 100), D[0]: (110, 110), D[1]: (110, 112)}}
    report = build([rec(order("O-20270104-a"), D[0])], last=D[0], data=data)
    assert experimental(report).metrics.benchmark_return == approx(1 / (1 + F) - 1)  # bought in the lock
    report = build([rec(order("O-20270104-a"), D[0])], last=D[1], data=data)
    order_benchmark = report.orders[0].result.benchmarks[0]
    assert experimental(report).metrics.benchmark_return == approx(order_benchmark.ret)
    assert order_benchmark.ret == approx(112 / (110 * (1 + F)) - 1)


def test_deleted_and_edited_orders_count_in_their_first_seen_version():
    lost = order("O-20270104-a", "2330.TW")
    edited = order("O-20270104-b", "2317.TW", stop=95)
    closing = order("O-20270104-c", "2454.TW")
    tampered = order("O-20270104-d", "2303.TW")
    records = [rec(lost, D[0]), rec(edited, D[0]), rec(closing, D[0], close_day=D[2]),
               rec(tampered, D[0], close_day=D[2])]
    book = PaperBook(orders=(edited | {"exit": {"stop": 50, "max_horizon_sessions": 252}},
                             closing | {"close_event": {"reason": "x"}}, tampered | {"close_event": {"reason": "y"}}))
    report = build(records, last=D[3], book=book, data={s: line(100, 100, 90) for s in STOCKS[:2]})
    marks = {o.id: (o.status, o.edited, o.deleted) for o in report.orders}
    assert marks == {"O-20270104-a": ("holding", False, True), "O-20270104-b": ("closed", True, False),
                     "O-20270104-c": ("closed", False, False), "O-20270104-d": ("closed", True, False)}
    assert ("exit_signal", "提前平倉") in [(k, r) for _, k, r in kinds(report.orders[2])]
    lost_pnl = SHARES_AT_100 * 90 - UNIT_CASH
    edited_pnl = SHARES_AT_100 * 90 * STOCK_OUT - UNIT_CASH  # stop 95 at D1's close, sold at D2's open
    closing_pnl = SHARES_AT_100 * 100 * STOCK_OUT - UNIT_CASH
    assert experimental(report).nav[-1].nav == approx(1_000_000 + lost_pnl + edited_pnl + 2 * closing_pnl)


def test_an_order_merged_after_the_last_session_has_not_started():
    report = build([rec(order("O-20270104-a"), D[0]), rec(order("O-20270106-a", "2317.TW"), D[2])], last=D[1])
    assert status(report)["O-20270106-a"] == ("not_started", "")
    assert experimental(report).start == D[0]


def test_sessions_that_disagree_with_the_calendar_raise():
    with pytest.raises(ValueError, match="同一份交易日曆"):
        build([rec(order("O-20270105-a"), D[1])], last=D[2], sessions=[D[0], D[2]])
    with pytest.raises(ValueError, match="sessions 是空的"):
        build([], last=D[0], sessions=[])


def test_a_closed_session_moves_the_start_to_the_next_open():
    report = build([rec(order("O-20270105-a"), D[1])], last=D[2], sessions=[D[0], D[2]], closed_sessions=[D[1]])
    assert next(o for o in report.orders).start == D[2]
    assert kinds(report.orders[0]) == [(D[2], "buy", "")]


# ---------------------------------------------------------------- metrics

def test_returns_drawdown_and_the_0050_benchmark_are_time_weighted():
    days = [date(2027, 1, 28), date(2027, 1, 29), date(2027, 2, 1), date(2027, 2, 2)]
    assert all(day in D for day in days)
    prices = {PRE: (100, 100), days[0]: (100, 110), days[1]: (110, 99), days[2]: (99, 108.9),
              days[3]: (108.9, 108.9)}
    report = build([rec(DCA, days[0])], last=days[3], data={"0050.TW": prices})
    verified = report.ledgers[0]
    first = 10_000 / (100 * (1 + F))
    second = 10_000 / (99 * (1 + F))
    navs = [first * 110, first * 99, (first + second) * 108.9, (first + second) * 108.9]
    assert [p.nav for p in verified.nav] == approx(navs)
    level = navs[0] / 10_000 * navs[1] / navs[0] * navs[2] / (navs[1] + 10_000)
    m = verified.metrics
    assert (m.cumulative_return, m.max_drawdown) == (approx(level - 1), approx(99 / 110 - 1))
    assert m.return_over_mdd == approx((level - 1) / (1 - 99 / 110))
    assert (m.annualized_twr, m.xirr, m.conclusion) == (None, None, "只記錄")

    single = build([rec(order("O-20270104-a", "0050.TW", "tw_index_etf"), D[0])], last=D[2],
                   data={"0050.TW": line(100, 100, 110, 99)})
    m = experimental(single).metrics
    navs = [900_000 + SHARES_AT_100 * close for close in (100, 110, 99)]
    assert (m.cumulative_return, m.max_drawdown) == (approx(navs[2] / 1_000_000 - 1), approx(navs[2] / navs[1] - 1))
    assert m.benchmark_return == approx(SHARES_AT_100 * 99 / UNIT_CASH - 1)


@pytest.mark.parametrize("days, annualized", [(0, False), (179, False), (180, True)])
def test_annualized_twr_and_xirr_wait_for_180_days(days, annualized):
    start = date(2027, 1, 7)
    last = start + timedelta(days=days)
    assert last in D
    m = build([rec(DCA, start)], last=last).ledgers[0].metrics
    contributions = sorted({min(d for d in D if (d.year, d.month) == (x.year, x.month) and d >= start)
                            for x in D if start <= x <= last})
    level = 1.0
    for k in range(len(contributions)):
        held = k * 10_000 / (1 + F)
        level *= (held + 10_000 / (1 + F)) / (held + 10_000)
    assert (m.days, m.cumulative_return) == (days, approx(level - 1))
    if not annualized:
        assert (m.annualized_twr, m.xirr) == (None, None)
        return
    assert m.annualized_twr == approx(level ** (365 / days) - 1)
    nav = len(contributions) * 10_000 / (1 + F)
    npv = sum(-10_000 / (1 + m.xirr) ** ((d - start).days / 365) for d in contributions) + nav / (1 + m.xirr) ** (days / 365)
    assert npv == approx(0, abs=1e-3) and m.xirr < 0


@pytest.mark.parametrize("orders, last, conclusion", [
    (10, date(2027, 7, 5), "可以下結論"),
    (9, date(2027, 7, 5), "只記錄"),
    (10, date(2027, 7, 2), "只記錄"),
])
def test_conclusions_wait_for_six_months_and_ten_settled_orders(orders, last, conclusion):
    records = [rec(order(f"O-20270104-{i:02d}", s, "tw_index_etf", max_horizon_sessions=2), D[0])
               for i, s in enumerate((INDEX_ETFS * 2)[:orders])]
    m = experimental(build(records, last=last)).metrics
    assert (m.settled_orders, m.conclusion) == (orders, conclusion)


# ---------------------------------------------------------------- no lookahead and JSON

@pytest.mark.parametrize("cut", [5, 18, 19, 21])
def test_removing_data_after_t_leaves_everything_through_t_unchanged(cut):
    records, data = halt_scenario()
    t = D[cut]
    full = build(records, last=D[22], data=data)
    data = {s: line(100) for s in ["0050.TW", "2891.TW", "2886.TW", "2884.TW"]} | data
    early = build(records, last=t, data={s: {d: r for d, r in rows.items() if d <= t} for s, rows in data.items()})
    a, b = experimental(full), experimental(early)
    assert [p.date for p in b.nav] == D[:cut + 1] and b.nav == a.nav[:cut + 1]
    assert (b.halts, b.resumes) == (tuple(h for h in a.halts if h.date <= t), tuple(r for r in a.resumes if r.date <= t))
    compared = 0
    for x, y in zip(full.orders, early.orders, strict=True):
        if y.result is None:
            assert x.start > t
            continue
        assert list(y.result.events) == [e for e in x.result.events if e.date <= t]
        assert list(y.result.positions) == [p for p in x.result.positions if p.date <= t]
        compared += 1
    assert compared == sum(1 for o in full.orders if o.start <= t) >= 6


def test_the_report_serializes_to_json():
    six = [rec(order(f"O-20270104-{i}", s), D[0]) for i, s in enumerate(STOCKS[:6])]
    stale = {s: {d: row for d, row in line(100).items() if d <= D[1]} for s in STOCKS[:6]}
    report = build([*six, rec(DCA, D[0])], last=D[2], data=stale, book=PaperBook(orders=(DCA,)))
    data = json.loads(json.dumps(report.to_json(), allow_nan=False, ensure_ascii=False))
    assert (data["schema"], data["as_of"]) == (1, D[2].isoformat())
    assert [ledger["name"] for ledger in data["ledgers"]] == ["verified", "experimental"]
    assert data["ledgers"][1]["nav"][2]["nav"] is None and data["ledgers"][1]["nav"][1]["nav"] > 0
    assert {o["id"]: o["deleted"] for o in data["orders"]}["O-20270104-0"] is True
    assert data["orders"][0]["result"]["events"][0]["date"] == D[0].isoformat()
    assert data["orders"][0]["order"] == order("O-20270104-0", STOCKS[0])


def test_an_unscheduled_closure_is_not_a_missing_bar_but_an_open_day_is():
    rows = {day: row for day, row in line(100).items() if day != D[1]}
    data = {"0050.TW": rows, "2330.TW": rows}
    records = [rec(order("O-20270104-a"), D[0])]
    closed = build(records, last=D[2], data=data, sessions=[D[0], D[2]], closed_sessions=[D[1]])
    opened = build(records, last=D[2], data=data)
    assert closed.orders[0].missing_bars == ()
    assert [(gap.symbol, gap.dates) for gap in opened.orders[0].missing_bars] == [("2330.TW", (D[1],)), ("0050.TW", (D[1],))]
