"""#252: US paper orders: raw prices and actions, NYSE sessions, SPY and sector benchmarks, NT$ ledgers via TWD=X."""
from datetime import date, datetime, time

import exchange_calendars as xcals
import pandas as pd
import pytest
from pytest import approx

from market_research.paper_ledger import MissingBars, build_ledgers
from market_research.paper_orders import PaperBook
from market_research.paper_replay import UNIT_CASH, replay_order
from market_research.paper_us import load_fx, load_us_bars
from market_research.corporate_actions import Action
from tests.test_paper_ledger import (D, INDEX_ETFS, SHARES_AT_100, STOCKS, TPE, experimental, frame, line, order,
                                     rec, status)

U = [s.date() for s in xcals.get_calendar("XNYS").sessions_in_range("2027-01-04", "2027-08-31")]
PRE_US = date(2026, 12, 31)
WEEKDAYS = [d.date() for d in pd.bdate_range("2026-12-21", "2027-08-31")]
MLK, LNY_LAST_US, AFTER_LNY = date(2027, 1, 18), date(2027, 2, 10), date(2027, 2, 11)


def us_order(oid, symbol="NET", stress="us_stock", benchmark="SPY", **exit_):
    return {"id": oid, "ledger": "experimental", "template": "single_leg", "source": "x.md#y",
            "signal_symbol": symbol, "trade_symbol": symbol, "stress_class": stress, "units": 1,
            "entry": {"kind": "next_open"}, "benchmark": benchmark,
            "exit": {"stop": 1, "max_horizon_sessions": 252} | exit_}


def us_rec(entry, day):
    """Merged at 20:00 Taipei on `day`, before that day's NYSE open (22:30 Taipei in winter)."""
    seen = datetime.combine(day, time(20), TPE)
    return {"section": "orders", "first_seen": seen, "commit": "c1", "entry": entry,
            "field_first_seen": {key: {"first_seen": seen, "commit": "c1", "value": value} for key, value in entry.items()}}


def us_rows(first, changes=None, gaps=None):
    """{day: (open, close)} on PRE_US then U: flat at `first`; changes[day] = close, or (open, close); opens follow."""
    rows, prev = {PRE_US: (first, first)}, first
    for day in U:
        change = (changes or {}).get(day, prev)
        open_, close = change if isinstance(change, tuple) else (prev, change)
        rows[day], prev = (open_, close), close
    return rows


def fx_at(rate=30.0, **overrides):
    rates = {day: rate for day in WEEKDAYS}
    for key, value in overrides.items():
        day = date.fromisoformat(key.removeprefix("d").replace("_", "-"))
        if value is None:
            rates.pop(day)
        else:
            rates[day] = value
    return rates


def fx_from(day, rate, base=30.0):
    return {d: (rate if d >= day else base) for d in WEEKDAYS}


def build_us(records, last, us_data, fx, tw_data=None, actions=None, us_last=None):
    sessions = [d for d in D if d <= last]
    us_last = us_last or max(u for u in U if u < last)  # the last NYSE close before the TW close
    orders = [r["entry"] for r in records]
    data = {"0050.TW": line(100)} | {o["trade_symbol"]: line(100) for o in orders if o["trade_symbol"].endswith(".TW")}
    data |= tw_data or {}
    us = {"SPY": us_rows(100)} | {o["benchmark"]: us_rows(100) for o in orders if not o["benchmark"].endswith(".TW")}
    us |= us_data
    bars = {symbol: frame(rows) for symbol, rows in (data | us).items()}
    acts = {symbol: [] for symbol in bars} | (actions or {})
    return build_ledgers(PaperBook(orders=tuple(orders)), {r["entry"]["id"]: r for r in records}, sessions, bars, acts,
                         (), [u for u in U if u <= us_last], fx)


def nav(report, day):
    return next(p for p in experimental(report).nav if p.date == day)


# ---------------------------------------------------------------- loader

class FakeTicker:
    def __init__(self, frame):
        self.frame, self.calls = frame, []

    def __call__(self, symbol):
        self.calls.append(symbol)
        return self

    def history(self, **kwargs):
        self.kwargs = kwargs
        return self.frame


def yahoo(rows, tz="America/New_York"):
    """Yahoo-shaped history: (day, close, dividend, split) with Close and Dividends split-adjusted to today."""
    index = pd.DatetimeIndex([pd.Timestamp(day) for day, *_ in rows]).tz_localize(tz)
    return pd.DataFrame({"Open": [r[1] for r in rows], "High": [r[1] for r in rows], "Low": [r[1] for r in rows],
                         "Close": [r[1] for r in rows], "Adj Close": [r[1] * 0.97 for r in rows], "Volume": 1,
                         "Dividends": [r[2] for r in rows], "Stock Splits": [r[3] for r in rows]}, index=index)


def test_the_us_loader_undoes_yahoos_split_adjustment_of_prices_and_dividends():
    # AAPL around its 2020-08-31 4:1 split as Yahoo serves it; the raw values are the day's own quotes.
    ticker = FakeTicker(yahoo([(date(2020, 8, 7), 111.1125, 0.205, 0), (date(2020, 8, 28), 124.8075, 0, 0),
                               (date(2020, 8, 31), 129.04, 0, 4.0)]))
    bars, actions = load_us_bars("AAPL", date(2020, 8, 3), ticker)
    assert ticker.calls == ["AAPL"] and ticker.kwargs["auto_adjust"] is False and ticker.kwargs["start"] == "2020-08-03"
    assert list(bars.index) == [date(2020, 8, 7), date(2020, 8, 28), date(2020, 8, 31)]
    assert list(bars["close"]) == approx([444.45, 499.23, 129.04])
    assert list(bars["open"]) == approx([444.45, 499.23, 129.04])
    assert actions == [Action(date(2020, 8, 7), "cash_dividend", cash=approx(0.82)),
                       Action(date(2020, 8, 31), "split", share_factor=4.0)]


def test_a_negative_us_dividend_raises():
    with pytest.raises(ValueError, match="股利無效"):
        load_us_bars("NET", date(2027, 1, 4), FakeTicker(yahoo([(date(2027, 1, 4), 10.0, -1.5, 0)])))


@pytest.mark.parametrize("history, message", [
    (pd.DataFrame(), "Yahoo 沒有 2027-01-04 以後的日線"),
    (None, "Yahoo 沒有 2027-01-04 以後的日線"),
    (yahoo([(date(2027, 1, 4), 10.0, 0, 0)]).drop(columns=["Stock Splits"]), "缺少欄位 ['Stock Splits']"),
    (yahoo([(date(2027, 1, 4), 10.0, 0, -2.0)]), "分割比例無效"),
])
def test_the_us_loader_raises_instead_of_returning_nothing(history, message):
    with pytest.raises(ValueError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_us_bars("NET", date(2027, 1, 4), FakeTicker(history))


def test_the_fx_loader_keys_twd_x_by_its_own_date_and_drops_bad_rates():
    frame = yahoo([(date(2027, 1, 4), 30.5, 0, 0), (date(2027, 1, 5), float("nan"), 0, 0),
                   (date(2027, 1, 6), 30.7, 0, 0)], tz="Europe/London")
    ticker = FakeTicker(frame)
    assert load_fx(date(2027, 1, 4), ticker) == {date(2027, 1, 4): 30.5, date(2027, 1, 6): 30.7}
    assert ticker.calls == ["TWD=X"]
    with pytest.raises(ValueError, match="TWD=X: Yahoo 沒有"):
        load_fx(date(2027, 1, 4), FakeTicker(pd.DataFrame()))
    with pytest.raises(ValueError, match="沒有有效匯率"):
        load_fx(date(2027, 1, 4), FakeTicker(yahoo([(date(2027, 1, 4), float("nan"), 0, 0)], tz="Europe/London")))


# ---------------------------------------------------------------- one US order

def replay_us(entry, data, actions=None, last=None):
    sessions = [u for u in U if u <= (last or U[10])]
    bars = {symbol: frame(rows) for symbol, rows in ({"SPY": us_rows(100)} | data).items()}
    acts = {symbol: [] for symbol in bars} | (actions or {})
    return replay_order(entry, U[0], sessions, bars, acts)


def test_a_us_order_trades_raw_prices_and_books_dividends_as_cash_without_moving_its_levels():
    # Ex-dividend US$2 on U[2]: the close 106.5 is at the stop 107 on raw prices. Lifting it by the
    # dividend, as TW levels are, would give 106.5 × 110 ÷ 108 = 108.47 and no exit.
    rows = us_rows(110, {U[2]: (108.0, 106.5)})
    result = replay_us(us_order("O-1", stop=107), {"NET": rows},
                       {"NET": [Action(U[2], "cash_dividend", cash=2.0)]})
    shares = UNIT_CASH / 110  # no fees
    assert [(e.date, e.kind, e.price) for e in result.events] == [
        (U[0], "buy", 110.0), (U[2], "cash_dividend", 2.0), (U[2], "exit_signal", 106.5), (U[3], "sell", 106.5)]
    assert result.events[1].cash == approx(shares * 2)
    assert (result.status, result.value) == ("closed", approx(shares * (106.5 + 2)))


def test_a_us_split_moves_the_level_line_and_the_share_count():
    rows = us_rows(100, {U[1]: (25.0, 24.0)})
    result = replay_us(us_order("O-1", stop=90), {"NET": rows}, {"NET": [Action(U[1], "split", share_factor=4.0)]})
    assert [(e.date, e.kind) for e in result.events] == [(U[0], "buy"), (U[1], "share_change")]
    assert result.status == "holding"  # 24 × 4 = 96 is above the stop 90; unadjusted, 24 would hit it
    assert result.positions[1].shares == approx(4000) and result.positions[1].market_value == approx(96_000)


def test_a_us_order_has_no_price_limits():
    result = replay_us(us_order("O-1"), {"NET": us_rows(100, {U[1]: 130.0, U[2]: (100.0, 100.0)})})
    assert result.status == "holding" and result.positions[1].market_value == approx(130_000)
    assert result.not_evaluated == ""  # a TW stock would be not_evaluated past 10% + 1 point


def test_a_us_order_compares_with_spy_its_sector_etf_and_holding_the_same_stock():
    entry = us_order("O-1", benchmark="CIBR", target=120)
    result = replay_us(entry, {"NET": us_rows(100, {U[0]: 110.0, U[1]: 125.0}),
                               "SPY": us_rows(100, {U[0]: 101.0, U[1]: 102.0, U[2]: 105.0}),
                               "CIBR": us_rows(100, {U[0]: 95.0, U[1]: 92.0, U[2]: 90.0})})
    assert (result.status, result.ret) == ("closed", approx(0.25))  # bought at 100, sold at U[2]'s open 125
    assert [(b.name, b.ret) for b in result.benchmarks] == [("SPY", approx(0.02)), ("CIBR", approx(-0.08)),
                                                            ("hold:NET", approx(0.25))]
    spy_only = replay_us(us_order("O-2", benchmark="SPY"), {"NET": us_rows(100)})
    assert [b.name for b in spy_only.benchmarks] == ["SPY", "hold:NET"]
    etf = replay_us(us_order("O-3", "QQQ", "us_sector_etf"), {"QQQ": us_rows(100)})
    assert [b.name for b in etf.benchmarks] == ["SPY"]  # only stocks also compare with holding themselves


# ---------------------------------------------------------------- NT$ ledger

def test_a_us_order_enters_the_ledger_at_the_next_tw_close_converted_at_twd_x():
    # Bought at U[0] = 2027-01-04 at 22:30 Taipei, after that day's TW close: the ledger starts on 01-05.
    report = build_us([us_rec(us_order("O-us"), U[0])], last=D[2], us_data={"NET": us_rows(100, {U[0]: 110.0})},
                      fx=fx_from(U[1], 33.0))
    points = experimental(report).nav
    assert [p.date for p in points] == [D[1], D[2]]
    assert (points[0].nav, points[0].cash) == (approx(1_010_000), approx(900_000))  # 1,000 sh × 110 at 30 ÷ 30
    assert points[1].nav == approx(1_000_000 - UNIT_CASH + 110_000 * 33 / 30)  # 01-05's close at 01-05's TWD=X


def test_tw_and_us_holidays_use_the_last_nyse_close_before_each_tw_close():
    closes = {date(2027, 1, 15): 110.0, date(2027, 2, 3): 120.0, date(2027, 2, 8): 125.0, LNY_LAST_US: 130.0,
              AFTER_LNY: 200.0}
    report = build_us([us_rec(us_order("O-us"), U[0])], last=AFTER_LNY, us_data={"NET": us_rows(100, closes)},
                      fx=fx_at(30.0, d2027_01_18=40.0, d2027_02_10=32.0, d2027_02_11=50.0))
    value = lambda close, rate: 1_000_000 - UNIT_CASH + 1000 * close * rate / 30  # noqa: E731
    # MLK (01-18): NYSE shut, TW open. Both 01-18 and 01-19 stand on 01-15's close and TWD=X, not 01-18's 40.
    assert nav(report, MLK).nav == approx(value(110, 30))
    assert nav(report, date(2027, 1, 19)).nav == approx(value(110, 30))
    # Lunar New Year: TW shut 02-04..02-10, NYSE open. 02-11 stands on 02-10, not 02-11 itself.
    assert [p.date for p in experimental(report).nav if date(2027, 2, 3) <= p.date <= AFTER_LNY] == [
        date(2027, 2, 3), AFTER_LNY]
    assert nav(report, AFTER_LNY).nav == approx(value(130, 32))


def test_a_missing_twd_x_rate_makes_that_ledger_day_not_evaluated():
    data = {"NET": us_rows(100, {U[0]: 110.0})}
    report = build_us([us_rec(us_order("O-us"), U[0])], last=D[3], us_data=data, fx=fx_at(d2027_01_05=None))
    points = experimental(report).nav
    assert (points[1].date, points[1].nav, points[1].not_evaluated) == (D[2], None, "O-us：TWD=X 2027-01-05 沒有匯率")
    # one missing rate skips one day: the metrics go on to the last evaluated day, chained over the gap
    metrics = experimental(report).metrics
    assert (points[2].nav, metrics.as_of, metrics.cumulative_return) == (approx(1_010_000), D[3], approx(0.01))
    failed = build_us([us_rec(us_order("O-us"), U[0])], last=D[2], us_data=data, fx=ValueError("TWD=X: 逾時"))
    assert [p.not_evaluated for p in experimental(failed).nav] == ["O-us：TWD=X 查不到：TWD=X: 逾時"] * 2


def test_a_us_entry_is_judged_on_the_tw_close_of_its_own_date():
    tw = [rec(order(f"O-20270104-{i:02d}", s), D[0]) for i, s in enumerate(STOCKS[:6])]
    report = build_us([*tw, us_rec(us_order("O-us"), U[0])], last=D[2], us_data={"NET": us_rows(100)}, fx=fx_at())
    # the six TW stocks filled at 01-04's TW open; NET opens that evening, after the TW close
    risk = (6 * SHARES_AT_100 * 100 * 0.97 + UNIT_CASH * 0.97) / (400_000 + 6 * SHARES_AT_100 * 100)
    assert f"{risk:.1%}" == "67.9%"
    assert status(report)["O-us"] == ("not_entered", "風險預算 67.9% 超過 60%")
    # Ten ETF units take all the cash on 01-04 and hit their target at its close; they sell at 01-05's TW
    # open. A US order that evening is judged on 01-05's close, which holds the proceeds; 01-04's close has no cash.
    etfs = [rec(order(f"O-20270104-e{i}", s, "tw_index_etf", target=104), D[0]) for i, s in enumerate(INDEX_ETFS * 2)]
    sold = build_us([*etfs, us_rec(us_order("O-us"), U[1])], last=D[3], us_data={"NET": us_rows(100)}, fx=fx_at(),
                    tw_data={s: line(100, 105) for s in INDEX_ETFS})
    assert {status(sold)[f"O-20270104-e{i}"] for i in range(10)} == {("closed", "")}
    assert status(sold)["O-us"] == ("holding", "")


def test_a_us_fill_overnight_counts_against_the_next_tw_open():
    us = us_rec(us_order("O-us"), U[0])  # filled 01-04 22:30 Taipei
    tw = [rec(order(f"O-20270105-{i:02d}", s), D[1]) for i, s in enumerate(STOCKS[:6])]  # 01-05 09:00
    report = build_us([us, *tw], last=D[2], us_data={"NET": us_rows(100)}, fx=fx_at())
    assert status(report)["O-us"] == ("holding", "")
    assert [status(report)[f"O-20270105-{i:02d}"] for i in range(6)] == \
        [("holding", "")] * 5 + [("not_entered", "風險預算 67.9% 超過 60%")]  # 7 × 97,000 ÷ 1,000,000


def test_us_and_tw_orders_see_nothing_after_the_tw_close_they_are_judged_on():
    cut = date(2027, 1, 19)
    records = [rec(order("O-20270104-tw", STOCKS[0]), D[0]), us_rec(us_order("O-us"), U[0]),
               us_rec(us_order("O-later", "CRWD"), date(2027, 1, 15))]
    future = {date(2027, 1, 19): 50.0, date(2027, 1, 20): 40.0}  # NET's own 01-19 close is after the 01-19 TW close
    data = {"NET": us_rows(100, {U[0]: 110.0, **future}), "CRWD": us_rows(100, {date(2027, 1, 19): 300.0})}
    full = build_us(records, last=D[20], us_data=data, fx=fx_at(d2027_01_19=99.0))
    cut_data = {s: {d: r for d, r in rows.items() if d < cut} for s, rows in
                (data | {"SPY": us_rows(100)}).items()}
    early = build_us(records, last=cut, us_data=cut_data, fx={d: r for d, r in fx_at().items() if d < cut})
    compared = [(p.date, p.nav, p.cash) for p in experimental(early).nav]
    assert len(compared) >= 10 and compared[-1][0] == cut
    assert [(p.date, p.nav, p.cash) for p in experimental(full).nav if p.date <= cut] == compared
    for entry in early.orders:
        same = next(o for o in full.orders if o.id == entry.id)
        assert [e for e in same.result.events if e.date < cut] == list(entry.result.events)


# ---------------------------------------------------------------- missing daily bars (#268)

def without(rows, *days):
    return {day: row for day, row in rows.items() if day not in days}


def gapped(us_data, last=D[6], us_last=U[4], entry=None):
    report = build_us([us_rec(entry or us_order("O-20270104-net", benchmark="CIBR"), U[0])], last,
                      {"NET": us_rows(100), "SPY": us_rows(100), "CIBR": us_rows(100)} | us_data, fx_at(), us_last=us_last)
    return report, report.orders[0]


@pytest.mark.parametrize("days", [(), (U[1],), (U[1], U[3])])
def test_sessions_without_a_bar_between_two_bars_are_named(days):
    _, entry = gapped({"NET": without(us_rows(100), *days)})
    assert entry.missing_bars == ((MissingBars("NET", days),) if days else ())
    assert entry.status == "holding"


def test_missing_last_bars_stay_a_stale_series_and_are_not_named_twice():
    _, entry = gapped({"NET": without(us_rows(100), U[1], *U[4:])})
    assert (entry.status, entry.reason) == ("not_evaluated", f"NET 日線只到 {U[3]}，應該有 {U[4]}")
    assert entry.missing_bars == (MissingBars("NET", (U[1],)),)
    later = us_rows(100)
    _, today = gapped({"NET": without(later, U[4])})  # Yahoo already has the day after the evaluation day
    assert today.status == "not_evaluated" and today.missing_bars == ()


def test_a_benchmark_gap_is_named_and_changes_no_trade_or_nav():
    prices = {"NET": us_rows(100, {U[2]: 110})}
    full, whole = gapped(prices)
    part, entry = gapped(prices | {"CIBR": without(us_rows(100), U[2])})
    assert (whole.missing_bars, entry.missing_bars) == ((), (MissingBars("CIBR", (U[2],)),))
    assert entry.result == whole.result and entry.result.ret == approx(0.10)
    assert part.ledgers == full.ledgers


def test_a_gap_that_hides_a_touch_is_named():
    entry = us_order("O-20270104-net") | {"entry": {"kind": "touch", "op": "<=", "level": 95, "valid_sessions": 20}}
    dip = us_rows(100, {U[2]: 90, U[3]: 100})
    assert gapped({"NET": dip}, entry=entry)[1].status == "holding"
    _, hidden = gapped({"NET": without(dip, U[2])}, entry=entry)
    assert (hidden.status, hidden.missing_bars) == ("waiting", (MissingBars("NET", (U[2],)),))


def test_a_gap_after_the_order_ended_is_not_named():
    entry = us_order("O-20270104-net", max_horizon_sessions=1)
    _, closed = gapped({"NET": without(us_rows(100), U[3])}, entry=entry)
    assert (closed.status, closed.missing_bars) == ("closed", ())
