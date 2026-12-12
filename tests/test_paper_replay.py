"""#254: one paper order's lifecycle, priced from raw bars and corporate actions; every expected value is hand-computed."""
from datetime import date

import pandas as pd
import pytest
from pytest import approx

from market_research.corporate_actions import Action, CorporateActionsUnavailable
from market_research.paper_replay import (DCA_CONTRIBUTION, UNIT_CASH, Event, Gate, Position, hold_benchmark,
                                          replay_order)

F = 0.001425
ETF_OUT, STOCK_OUT = 1 - F - 0.001, 1 - F - 0.003
PRE = date(2026, 12, 31)
S = [d.date() for d in pd.bdate_range("2027-01-04", periods=20)]


def line(*closes):
    """{day: (open, close)}: closes[0] is the close before S[0]; each open is the previous close."""
    rows, prev = {PRE: (closes[0], closes[0])}, closes[0]
    for day, close in zip(S, closes[1:]):
        rows[day], prev = (prev, close), close
    return rows


def lock(price):
    return (price, price, price, price)


def frame(rows):
    data = []
    for day, row in rows.items():
        o, c = row[0], row[-1]
        h, l = (row[1], row[2]) if len(row) == 4 else (max(o, c), min(o, c))
        data.append((pd.Timestamp(day), o, h, l, c))
    return pd.DataFrame(data, columns=["date", "open", "high", "low", "close"]).set_index("date")


def single(trade="0050.TW", signal=None, stress="tw_index_etf", entry=None, **exit_):
    return {"id": "O-20270101-test", "ledger": "experimental", "template": "single_leg", "source": "x.md#y",
            "signal_symbol": signal or trade, "trade_symbol": trade, "stress_class": stress, "units": 1,
            "entry": entry or {"kind": "next_open"}, "benchmark": "0050.TW",
            "exit": {"stop": 1, "max_horizon_sessions": 60} | exit_}


def touch(level, valid, op="<="):
    return {"kind": "touch", "op": op, "level": level, "valid_sessions": valid}


def run(order, data, days, actions=None, start=None, sessions=None, **kwargs):
    data = {"0050.TW": line(*[100] * (days + 1))} | data
    acts = {symbol: [] for symbol in data} | (actions or {})
    sessions = sessions or S[:days]
    return replay_order(order, start or sessions[0], sessions, {k: frame(v) for k, v in data.items()}, acts, **kwargs)


def kinds(result):
    return [(e.date, e.kind, e.reason) for e in result.events]


# ---------------------------------------------------------------- entry

def test_next_open_fills_at_the_start_open_with_the_buy_fee():
    result = run(single(), {"0050.TW": line(100, 101, 102)}, days=2)
    shares = UNIT_CASH / (100 * (1 + F))
    assert result.events == (Event(S[0], "buy", 100.0, approx(shares), -UNIT_CASH),)
    assert result.positions[1] == Position(S[1], approx(shares), 0.0, approx(shares * 102))
    assert (result.status, result.invested, result.value) == ("holding", UNIT_CASH, approx(shares * 102))
    assert result.ret == approx(shares * 102 / UNIT_CASH - 1)


def test_touch_triggers_at_a_close_and_fills_the_next_open():
    result = run(single(entry=touch(95, 3), stop=90), {"0050.TW": line(100, 98, 95, 96)}, days=3)
    assert kinds(result) == [(S[1], "trigger", ""), (S[2], "buy", "")]
    assert result.events[1].price == 95


def test_touch_expires_after_its_valid_sessions():
    result = run(single(entry=touch(95, 3), stop=90), {"0050.TW": line(100, 98, 97, 96, 94)}, days=4)
    assert kinds(result) == [(S[2], "not_entered", "過期")]
    assert (result.status, result.value, len(result.positions)) == ("not_entered", None, 3)


def test_touching_the_stop_while_waiting_cancels_the_entry():
    result = run(single(entry=touch(95, 5), stop=90), {"0050.TW": line(100, 98, 89, 95)}, days=3)
    assert kinds(result) == [(S[1], "not_entered", "先觸及失效線")]


def test_a_trigger_locked_past_its_valid_sessions_still_fills():
    rows = line(100, 97, 95) | {S[2]: lock(104.5), S[3]: (104.5, 104.0)}
    result = run(single(entry=touch(95, 2), stop=90), {"0050.TW": rows}, days=4)
    assert kinds(result) == [(S[1], "trigger", ""), (S[2], "deferred", "一字鎖死"), (S[3], "buy", "")]
    assert result.events[-1].price == 104.5


def test_a_breakout_touch_triggers_at_or_above_its_level():
    result = run(single(entry=touch(105, 5, ">="), stop=95), {"0050.TW": line(100, 103, 105, 106)}, days=3)
    assert kinds(result) == [(S[1], "trigger", ""), (S[2], "buy", "")]
    assert result.events[1].price == 105


def test_a_rejected_gate_records_its_reason_and_a_deferred_gate_waits():
    rejected = run(single(), {}, days=2, can_enter=lambda order, day: Gate("reject", "風險預算超過 60%"))
    assert kinds(rejected) == [(S[0], "not_entered", "風險預算超過 60%")]
    deferred = run(single(), {}, days=2,
                   can_enter=lambda order, day: Gate("defer", "帳本 not_evaluated") if day == S[0] else Gate("enter"))
    assert kinds(deferred) == [(S[0], "deferred", "帳本 not_evaluated"), (S[1], "buy", "")]


# ---------------------------------------------------------------- exit

@pytest.mark.parametrize("closes, exit_, reason, sell_day, sell_price", [
    ((100, 100, 94, 95), {"stop": 95}, "觸及失效線", 2, 94),
    ((100, 100, 106, 107), {"stop": 95, "target": 105}, "達到目標", 2, 106),
    ((100, 94, 95), {"stop": 95}, "觸及失效線", 1, 94),  # the fill day's close already exits
    ((100, 100, 101, 102, 103), {"stop": 95, "max_horizon_sessions": 3}, "到期", 3, 102),
])
def test_exits_decide_at_a_close_and_sell_at_the_next_open(closes, exit_, reason, sell_day, sell_price):
    result = run(single(**exit_), {"0050.TW": line(*closes)}, days=len(closes) - 1)
    shares = UNIT_CASH / (100 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[sell_day - 1], "exit_signal", reason), (S[sell_day], "sell", "")]
    assert result.events[-1].cash == approx(shares * sell_price * ETF_OUT)
    assert (result.status, result.value) == ("closed", approx(shares * sell_price * ETF_OUT))
    assert result.positions[-1].date == S[sell_day]


def test_close_event_while_waiting_cancels_the_entry():
    result = run(single(entry=touch(90, 10), stop=80), {"0050.TW": line(100, 99, 98, 97)}, days=3,
                 close_session=S[2])
    assert kinds(result) == [(S[2], "not_entered", "提前結束")]


def test_close_event_after_a_trigger_cancels_the_pending_buy():
    result = run(single(entry=touch(98, 10), stop=80), {"0050.TW": line(100, 99, 98, 97)}, days=3,
                 close_session=S[2])
    assert kinds(result) == [(S[1], "trigger", ""), (S[2], "not_entered", "提前結束")]


def test_close_event_while_holding_sells_at_its_open():
    result = run(single(stop=80), {"0050.TW": line(100, 101, 102, 103)}, days=3, close_session=S[2])
    shares = UNIT_CASH / (100 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[2], "exit_signal", "提前平倉"), (S[2], "sell", "")]
    assert result.value == approx(shares * 102 * ETF_OUT)


def test_close_event_after_the_order_closed_changes_nothing():
    data = {"0050.TW": line(100, 100, 94, 95, 96, 97)}
    plain = run(single(stop=95), data, days=5)
    closed = run(single(stop=95), data, days=5, close_session=S[4])
    assert kinds(plain) == [(S[0], "buy", ""), (S[1], "exit_signal", "觸及失效線"), (S[2], "sell", "")]
    assert closed == plain


# ---------------------------------------------------------------- price limits, suspension, data

def test_a_one_price_ten_percent_bar_locks_a_stock_but_not_a_two_times_etf():
    stock = run(single("2330.TW", stress="tw_stock"), {"2330.TW": {PRE: (1000, 1000), S[0]: lock(1100),
                                                                   S[1]: (1100, 1090)}}, days=2)
    assert kinds(stock)[:2] == [(S[0], "deferred", "一字鎖死"), (S[1], "buy", "")]
    etf = run(single("00631L.TW", stress="tw_2x_etf"), {"00631L.TW": {PRE: (20, 20), S[0]: lock(22),
                                                                     S[1]: (22, 22.5)}}, days=2)
    assert kinds(etf)[0] == (S[0], "buy", "") and etf.events[0].price == 22


def test_a_two_times_etf_locks_at_twenty_percent_and_fails_past_twenty_one():
    locked = run(single("00631L.TW", stress="tw_2x_etf"), {"00631L.TW": {PRE: (20, 20), S[0]: lock(24),
                                                                        S[1]: (24, 24.5)}}, days=2)
    assert kinds(locked)[:2] == [(S[0], "deferred", "一字鎖死"), (S[1], "buy", "")]
    gap = run(single("00631L.TW", stress="tw_2x_etf"), {"00631L.TW": line(20, 20, 24.3)}, days=2)
    assert gap.status == "not_evaluated" and "超過 21%" in gap.not_evaluated


def test_a_limit_down_lock_defers_the_sell():
    rows = line(100, 100, 94) | {S[2]: lock(84.6), S[3]: (84.6, 85)}
    result = run(single(stop=95), {"0050.TW": rows}, days=4)
    shares = UNIT_CASH / (100 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[1], "exit_signal", "觸及失效線"), (S[2], "deferred", "一字鎖死"),
                             (S[3], "sell", "")]
    assert result.value == approx(shares * 84.6 * ETF_OUT)


def test_a_fifteen_percent_move_is_a_limit_for_a_two_times_etf_but_unexplained_for_a_stock():
    etf = run(single("00631L.TW", stress="tw_2x_etf"), {"00631L.TW": line(20, 20, 23)}, days=2)
    assert etf.status == "holding" and etf.positions[1].market_value == approx(etf.positions[1].shares * 23)
    stock = run(single("2330.TW", stress="tw_stock"), {"2330.TW": line(1000, 1000, 1150)}, days=2)
    assert stock.status == "not_evaluated" and "公司行動解釋不了" in stock.not_evaluated
    assert [p.date for p in stock.positions] == [S[0]] and stock.value is None


def test_a_suspended_stock_keeps_its_last_close_and_defers_the_sell():
    order = single("2330.TW", signal="TAIEX", stress="tw_stock", stop=19000)
    data = {"TAIEX": line(20000, 20000, 18500, 18600, 18700),
            "2330.TW": {PRE: (1000, 1000), S[0]: (1000, 1010), S[3]: (1000, 990)}}
    result = run(order, data, days=4)
    shares = UNIT_CASH / (1000 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[1], "exit_signal", "觸及失效線"), (S[2], "deferred", "停牌"),
                             (S[3], "sell", "")]
    assert result.positions[1] == Position(S[1], approx(shares), 0.0, approx(shares * 1010), True)
    assert result.value == approx(shares * 1000 * STOCK_OUT)


@pytest.mark.parametrize("rows, actions, reason", [
    ({PRE: (0.0, 0.0), S[0]: (100, 100)}, [], "前一日收盤無效"),
    ({PRE: (float("nan"), float("nan")), S[0]: (150, 150)}, [], "前一日收盤無效"),
    (line(100, 100), [Action(S[0], "split", share_factor=0.0)], "公司行動的數值無效"),
])
def test_an_invalid_previous_close_or_action_is_not_evaluated(rows, actions, reason):
    result = run(single(), {"0050.TW": rows}, days=1, actions={"0050.TW": actions})
    assert result.status == "not_evaluated" and reason in result.not_evaluated


def test_failed_actions_stale_bars_and_a_bad_reference_are_not_evaluated():
    failed = run(single(), {}, days=2, actions={"0050.TW": CorporateActionsUnavailable("402")})
    assert (failed.status, failed.positions) == ("not_evaluated", ())
    assert "公司行動查不到" in failed.not_evaluated
    stale = run(single(), {"0050.TW": line(100, 100, 101)}, days=2, sessions=S[:4])
    assert stale.status == "not_evaluated" and [p.date for p in stale.positions] == S[:2]
    assert stale.not_evaluated == f"0050.TW 日線只到 {S[1]}，應該有 {S[3]}"
    bad = run(single(), {"0050.TW": line(100, 100, 100)}, days=2,
              actions={"0050.TW": [Action(S[1], "cash_dividend", cash=150.0)]})
    assert bad.status == "not_evaluated" and "參考價 ≤ 0" in bad.not_evaluated


# ---------------------------------------------------------------- corporate actions

def test_cash_dividend_is_credited_and_does_not_trip_the_stop():
    rows = line(100, 100) | {S[1]: (97, 97), S[2]: (97, 98)}
    result = run(single(stop=98), {"0050.TW": rows}, days=3,
                 actions={"0050.TW": [Action(S[1], "cash_dividend", cash=3.0)]})
    shares = UNIT_CASH / (100 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[1], "cash_dividend", "")]
    assert result.positions[2] == Position(S[2], approx(shares), approx(shares * 3), approx(shares * 98))
    assert result.value == approx(shares * 101)


def test_a_split_scales_the_shares_and_leaves_the_price_line_untouched():
    rows = line(100, 100) | {S[1]: (25, 25), S[2]: (25, 24.5)}
    split = Action(S[1], "split", share_factor=4.0, price_before=100.0, price_after=25.0)
    result = run(single(stop=95), {"0050.TW": rows}, days=3, actions={"0050.TW": [split]})
    shares = UNIT_CASH / (100 * (1 + F))
    assert kinds(result) == [(S[0], "buy", ""), (S[1], "share_change", "split")]
    assert result.positions[2].shares == approx(4 * shares)
    assert result.value == approx(4 * shares * 24.5)
    tripped = run(single(stop=99), {"0050.TW": rows}, days=3, actions={"0050.TW": [split]})
    assert kinds(tripped)[-1] == (S[2], "exit_signal", "觸及失效線")  # adjusted 24.5 × 4 = 98 ≤ 99


def test_an_action_on_the_start_session_adjusts_the_line_but_not_the_shares_bought_that_open():
    rows = {PRE: (100, 100), S[0]: (97, 97), S[1]: (97, 98)}
    result = run(single(stop=98), {"0050.TW": rows}, days=2,
                 actions={"0050.TW": [Action(S[0], "cash_dividend", cash=3.0)]})
    assert kinds(result) == [(S[0], "buy", "")]  # adjusted 97 × 100 / 97 = 100 > 98, and no dividend is paid
    assert result.value == approx(UNIT_CASH / (97 * (1 + F)) * 98)


def test_same_day_cash_and_stock_dividends_apply_cash_first_and_keep_the_value():
    actions = [Action(S[1], "stock_dividend", share_factor=1.1), Action(S[1], "cash_dividend", cash=10.0)]
    result = run(single("2330.TW", stress="tw_stock", stop=800), {"2330.TW": line(1000, 1000) | {S[1]: (900, 900)}},
                 days=2, actions={"2330.TW": actions})
    shares = UNIT_CASH / (1000 * (1 + F))
    assert result.positions[1] == Position(S[1], approx(1.1 * shares), approx(10 * shares), approx(1.1 * shares * 900))
    assert result.value == approx(shares * 1000)


def test_stock_dividend_and_reduction_change_the_share_count():
    stock = run(single("2330.TW", stress="tw_stock", stop=800), {"2330.TW": line(1000, 1000) | {S[1]: (909.1, 910)}},
                days=2, actions={"2330.TW": [Action(S[1], "stock_dividend", share_factor=1.1)]})
    shares = UNIT_CASH / (1000 * (1 + F))
    assert stock.positions[1].shares == approx(1.1 * shares) and stock.value == approx(1.1 * shares * 910)
    reduction = Action(S[1], "reduction", share_factor=0.1, price_before=10.0, price_after=100.0)
    reduced = run(single("2408.TW", stress="tw_stock", stop=8), {"2408.TW": line(10, 10) | {S[1]: (100, 101)}},
                  days=2, actions={"2408.TW": [reduction]})
    shares = UNIT_CASH / (10 * (1 + F))
    assert reduced.positions[1].shares == approx(0.1 * shares) and reduced.status == "holding"


# ---------------------------------------------------------------- dca

DCA = {"id": "O-20270101-dca", "ledger": "verified", "template": "dca", "source": "x.md#y",
       "signal_symbol": "0050.TW", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf", "units": 1,
       "benchmark": "0050.TW"}


def test_dca_invests_on_the_start_and_each_month_and_adds_dividends_next_month():
    days = [date(2027, 1, 27), date(2027, 1, 28), date(2027, 1, 29), date(2027, 2, 1), date(2027, 2, 2)]
    rows = {date(2027, 1, 26): (100, 100), days[0]: (100, 100), days[1]: (98, 98), days[2]: (98, 98),
            days[3]: lock(107.8), days[4]: (109, 108)}
    result = run(DCA, {"0050.TW": rows}, days=5, sessions=days,
                 actions={"0050.TW": [Action(days[1], "cash_dividend", cash=2.0)]})
    first = DCA_CONTRIBUTION / (100 * (1 + F))
    second_cash = DCA_CONTRIBUTION + 2 * first
    second = second_cash / (109 * (1 + F))
    assert kinds(result) == [(days[0], "contribution", ""), (days[0], "buy", ""), (days[1], "cash_dividend", ""),
                             (days[3], "contribution", ""), (days[3], "deferred", "一字鎖死"), (days[4], "buy", "")]
    assert result.events[-1].cash == approx(-second_cash)
    assert result.positions[3] == Position(days[3], approx(first), approx(second_cash), approx(first * 107.8))
    assert (result.invested, result.value) == (2 * DCA_CONTRIBUTION, approx((first + second) * 108))
    # The benchmark ignores the lock and buys on the contribution day itself.
    bench = result.benchmarks[0]
    assert (bench.name, bench.invested) == ("0050.TW", 2 * DCA_CONTRIBUTION)
    assert bench.value == approx((first + second_cash / (107.8 * (1 + F))) * 108)


# ---------------------------------------------------------------- benchmarks

def test_benchmarks_pay_the_same_costs_on_the_same_days():
    order = single("2330.TW", stress="tw_stock", entry=touch(950, 5), stop=900)
    data = {"2330.TW": line(1000, 960, 950, 940, 890, 880), "0050.TW": line(100, 100, 101, 102, 103, 104)}
    result = run(order, data, days=5)
    shares = UNIT_CASH / (950 * (1 + F))
    assert kinds(result) == [(S[1], "trigger", ""), (S[2], "buy", ""), (S[3], "exit_signal", "觸及失效線"),
                             (S[4], "sell", "")]
    assert result.value == approx(shares * 890 * STOCK_OUT)
    market, hold = result.benchmarks
    assert (market.name, market.value) == ("0050.TW", approx(UNIT_CASH / (101 * (1 + F)) * 103 * ETF_OUT))
    assert (hold.name, hold.value) == ("hold:2330.TW", approx(UNIT_CASH / (1000 * (1 + F)) * 890 * STOCK_OUT))
    assert hold.ret == approx(hold.value / UNIT_CASH - 1)


def test_a_benchmark_suspended_on_the_exit_day_sells_at_its_next_bar():
    order = single("2330.TW", stress="tw_stock", stop=950)
    data = {"2330.TW": line(1000, 1000, 940, 950, 960),
            "0050.TW": {PRE: (100, 100), S[0]: (100, 101), S[1]: (101, 102), S[3]: (105, 106)}}
    result = run(order, data, days=4)
    assert kinds(result)[-1] == (S[2], "sell", "")
    assert result.benchmarks[0].value == approx(UNIT_CASH / (100 * (1 + F)) * 105 * ETF_OUT)


def test_two_times_etf_holds_itself_and_a_failed_benchmark_is_not_evaluated_alone():
    data = {"00631L.TW": line(20, 20, 21)}
    result = run(single("00631L.TW", stress="tw_2x_etf"), data, days=2,
                 actions={"0050.TW": CorporateActionsUnavailable("402")})
    assert result.status == "holding" and result.value == approx(UNIT_CASH / (20 * (1 + F)) * 21)
    market, hold = result.benchmarks
    assert "公司行動查不到" in market.not_evaluated and market.value is None
    assert (hold.name, hold.value) == ("hold:00631L.TW", approx(result.value))


def test_contract_violations_raise_and_repeated_sessions_count_once():
    with pytest.raises(ValueError, match="can_enter 要回傳"):
        run(single(), {}, days=1, can_enter=lambda order, day: Gate("allow"))
    with pytest.raises(ValueError, match="dca 沒有 close_event"):
        run(DCA, {}, days=1, close_session=S[0])
    twice = run(single(max_horizon_sessions=2), {"0050.TW": line(100, 100, 100, 100)}, days=3,
                sessions=[S[0], S[0], S[1], S[2]])
    assert kinds(twice) == [(S[0], "buy", ""), (S[1], "exit_signal", "到期"), (S[2], "sell", "")]


def test_an_index_etf_order_has_only_the_market_benchmark_and_none_before_entry():
    assert [b.name for b in run(single(), {}, days=2).benchmarks] == ["0050.TW"]
    waiting = run(single(entry=touch(50, 5), stop=40), {}, days=2)
    assert (waiting.status, waiting.benchmarks) == ("waiting", ())


# ---------------------------------------------------------------- no lookahead

def _truncate(data, actions, day):
    return ({symbol: {d: row for d, row in rows.items() if d <= day} for symbol, rows in data.items()},
            {symbol: [a for a in acts if a.date <= day] for symbol, acts in actions.items()})


@pytest.mark.parametrize("order", [
    single("2330.TW", stress="tw_stock", entry=touch(950, 3), stop=880, target=1000),
    single("2330.TW", signal="TAIEX", stress="tw_stock", stop=19000, max_horizon_sessions=4),
    single("2330.TW", signal="TAIEX", stress="tw_stock", stop=18000, max_horizon_sessions=6),  # holds through S[5]
    DCA | {"trade_symbol": "2330.TW", "signal_symbol": "2330.TW", "stress_class": "tw_stock"},
])
def test_dropping_later_bars_and_actions_leaves_earlier_events_unchanged(order):
    data = {"2330.TW": line(1000, 960, 950, 940, 1000, 1020) | {S[2]: lock(1045), S[6]: (1020, 990),
                                                                S[7]: (990, 995)},
            "TAIEX": line(20000, 20000, 19800, 19900, 18900, 19100, 19200, 19300, 19400),
            "0050.TW": line(*[100] * 9)}
    actions = {"2330.TW": [Action(S[4], "cash_dividend", cash=5.0)], "TAIEX": [], "0050.TW": []}
    data["2330.TW"][S[4]] = (995, 1000)
    assert S[5] not in data["2330.TW"]  # suspended on S[5]
    full = replay_order(order, S[0], S[:8], {k: frame(v) for k, v in data.items()}, actions)
    assert full.events and full.status != "not_evaluated"
    for day in S[:8]:
        if day not in data["2330.TW"]:
            continue
        cut, cut_actions = _truncate(data, actions, day)
        early = replay_order(order, S[0], [s for s in S[:8] if s <= day], {k: frame(v) for k, v in cut.items()},
                             cut_actions)
        assert [e for e in early.events if e.date <= day] == [e for e in full.events if e.date <= day], day
        assert [p for p in early.positions if p.date <= day] == [p for p in full.positions if p.date <= day], day


def test_hold_benchmark_ignores_locks_waits_out_a_suspension_and_keeps_dividends_as_cash():
    def hold(rows, days, actions=()):
        return hold_benchmark("0050.TW", S[0], S[:days], {"0050.TW": frame(rows)}, {"0050.TW": list(actions)})
    locked = hold({PRE: (100, 100), S[0]: lock(110), S[1]: (110, 112)}, days=2)
    assert locked.value == approx(UNIT_CASH / (110 * (1 + F)) * 112)
    suspended = hold({PRE: (100, 100), S[1]: (101, 102)}, days=2)
    assert suspended.value == approx(UNIT_CASH / (101 * (1 + F)) * 102)
    paid = hold(line(100, 100, 98), days=2, actions=[Action(S[1], "cash_dividend", cash=2.0)])
    assert paid.value == approx(UNIT_CASH / (100 * (1 + F)) * 100)
    assert "日線只到" in hold({PRE: (100, 100)}, days=1).not_evaluated
    with pytest.raises(ValueError, match="sessions 要從起算日"):
        hold_benchmark("0050.TW", S[1], [S[0]], {}, {})
