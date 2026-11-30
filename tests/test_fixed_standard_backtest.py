import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from market_research.fixed_standard_backtest import (
    AVOID, BUY, SELL_FEE, SELL_TAX, WATCH, Judgment, Metrics, Stock, available, beats, filing_deadline,
    judge, month_ends, next_target, portfolio_metrics, quarterly_ocf, quarterly_roe, reward_to_risk,
    simulate_stock, valuation, verdict,
)
from market_research.rule_backtest import BUY_FEE

D = date


def stock(daily_rows=(), quarters=None, cash=None, factors=None):
    """daily_rows: (date, open, close[, high, low]) with pbr 1.0; a 1% range unless given."""
    rows = []
    for r in daily_rows:
        d, o, c = r[:3]
        h, lo = (r[3], r[4]) if len(r) == 5 else (max(o, c) * 1.01, min(o, c) * 0.99)
        rows.append((d, o, h, lo, c, 1.0))
    daily = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "pbr"]).set_index("date")
    q = quarters if quarters is not None else pd.DataFrame(
        columns=["eps", "net_income", "equity", "inventory", "ocf_ytd"])
    return Stock("TEST", daily, q, cash or {}, factors or {})


def j(label):
    return Judgment(label, "")


def after_cost_buy(cash, price):
    return cash / (price * (1 + BUY_FEE))


# ---------------------------------------------------------------- availability

@pytest.mark.parametrize("quarter,deadline", [
    (D(2014, 3, 31), D(2014, 5, 15)),
    (D(2012, 6, 30), D(2012, 9, 14)),
    (D(2013, 6, 30), D(2013, 8, 14)),
    (D(2012, 9, 30), D(2012, 11, 14)),
    (D(2010, 12, 31), D(2011, 4, 30)),
    (D(2011, 12, 31), D(2012, 3, 31)),
])
def test_filing_deadline_uses_the_later_old_deadlines(quarter, deadline):
    assert filing_deadline(quarter) == deadline


def test_available_quarters_respect_the_deadline():
    series = {D(2017, 9, 30): 1, D(2017, 12, 31): 2}
    assert available(series, D(2018, 3, 30), 2) is None
    assert available(series, D(2018, 3, 31), 2) == [D(2017, 9, 30), D(2017, 12, 31)]


def test_month_ends_leave_out_the_partial_last_month():
    sessions = [D(2026, 10, 30), D(2026, 11, 2), D(2026, 11, 26)]
    assert month_ends(sessions, D(2026, 11, 26)) == [D(2026, 10, 30)]


# ---------------------------------------------------------------- ROE and valuation

def quarters_frame(rows):
    """rows: (quarter_end, eps, net_income, equity, inventory, ocf_ytd)."""
    frame = pd.DataFrame(rows, columns=["q", "eps", "net_income", "equity", "inventory", "ocf_ytd"])
    return frame.set_index("q")


def test_total_roe_is_net_income_over_quarter_end_equity():
    s = stock(quarters=quarters_frame([(D(2014, 6, 30), 2.54, 6.0, 24.0, 1.0, 1.0)]))
    assert quarterly_roe(s, "total") == {D(2014, 6, 30): pytest.approx(0.25)}


def test_per_share_roe_uses_close_over_pbr_within_ten_days():
    s = stock(daily_rows=[(D(2014, 6, 27), 7, 8)],
              quarters=quarters_frame([(D(2014, 6, 30), 2.0, 1, 1, 1, 1), (D(2014, 9, 30), 2.0, 1, 1, 1, 1)]))
    roe = quarterly_roe(s, "per_share")
    assert roe[D(2014, 6, 30)] == pytest.approx(2.0 / 8.0)
    assert D(2014, 9, 30) not in roe


def test_single_quarter_cash_flow_from_year_to_date():
    s = stock(quarters=quarters_frame([(D(2020, 3, 31), 0, 0, 1, 0, 10.0), (D(2020, 6, 30), 0, 0, 1, 0, 4.0),
                                       (D(2020, 12, 31), 0, 0, 1, 0, 9.0)]))
    assert quarterly_ocf(s) == {D(2020, 3, 31): 10.0, D(2020, 6, 30): -6.0}


def test_reward_to_risk():
    assert reward_to_risk(150, 80, 100) == pytest.approx(0.5 / 0.2)
    assert math.isinf(reward_to_risk(150, 100, 100))


def test_valuation_known_answer():
    roes = [0.02] * 16 + [-0.05, -0.05, -0.05, -0.05]
    window = [1.0, 2.0, 3.0, 4.0, 5.0]
    base, bear = valuation(close=50.0, pbr=2.0, pbr_window=window, roes=roes)
    book = 25.0
    norm = (16 * 0.02 - 4 * 0.05) / 20
    assert base == pytest.approx(book * (1 + 4 * norm) * 3.0)
    assert bear == pytest.approx(book * (1 - 0.20) * 1.8)


# ---------------------------------------------------------------- judgment

def synthetic(roe_value, ocf_ytd=(5.0, 10.0), inventory=1.0, close=10.0, pbr_cycle=(1.0, 2.0, 3.0), pbr_today=2.0):
    days = pd.bdate_range("2013-01-01", "2019-12-31").date
    daily = pd.DataFrame({"open": close, "high": close, "low": close, "close": close,
                          "pbr": [pbr_cycle[i % len(pbr_cycle)] for i in range(len(days))]}, index=list(days))
    daily.loc[T, "pbr"] = pbr_today
    qs = pd.date_range("2013-03-31", "2019-09-30", freq="QE").date
    frame = pd.DataFrame({"eps": 1.0, "net_income": [roe_value * 100] * len(qs), "equity": 100.0,
                          "inventory": inventory, "ocf_ytd": np.nan}, index=list(qs))
    for q, v in zip(qs[-2:], ocf_ytd):
        frame.at[q, "ocf_ytd"] = v
    if ocf_ytd and qs[-2].month != 3:
        frame.at[date(qs[-2].year, qs[-2].month - 3, 30 if qs[-2].month - 3 in (6, 9) else 31), "ocf_ytd"] = 0.0
    return Stock("SYN", daily, frame, {}, {})


T = D(2019, 12, 31)


def judged(s, **kw):
    return judge(s, T, quarterly_roe(s, "total"), quarterly_ocf(s), **kw)


def test_erosion_avoids_even_when_cash_flow_is_unknown():
    assert judged(synthetic(-0.03, ocf_ytd=())).label == AVOID


def test_negative_cash_flow_with_heavy_inventory_avoids():
    assert judged(synthetic(0.02, ocf_ytd=(-5.0, -12.0), inventory=60.0)).label == AVOID


def test_unknown_cash_flow_without_erosion_is_not_evaluated_unless_ignored():
    s = synthetic(0.02, ocf_ytd=())
    assert judged(s).label is None
    assert judged(s, missing_cash_flow="ignore").label in (BUY, WATCH)


def test_buy_needs_reward_to_risk_of_one():
    # Base ÷ close = (1 + 4 × 5%) × P50 ÷ today's PBR, so a low PBR today is the cheap case.
    rich = synthetic(0.05, pbr_today=1.0)
    pricey = synthetic(0.05, pbr_today=5.0)
    assert judged(rich).label == BUY
    assert judged(pricey).label == WATCH


def test_halted_evaluation_day_is_not_evaluated():
    s = synthetic(0.02)
    s.daily.drop(index=T, inplace=True)
    assert judged(s).reason == "停牌" and judged(s).label is None


def test_short_pbr_history_is_not_evaluated():
    s = synthetic(0.02)
    short = Stock("SYN", s.daily[s.daily.index >= D(2016, 1, 1)], s.quarters, {}, {})
    assert judged(short).label is None


# ---------------------------------------------------------------- positions

@pytest.mark.parametrize("label,holding,expected", [
    (BUY, False, True), (WATCH, False, False), (AVOID, False, False),
    (BUY, True, True), (WATCH, True, True), (AVOID, True, False), (None, True, True), (None, False, False),
])
def test_three_state_policy(label, holding, expected):
    assert next_target("three_state", label, holding) is expected


@pytest.mark.parametrize("label", [None, AVOID, WATCH])
@pytest.mark.parametrize("holding", [False, True])
def test_buy_hold_always_targets_a_position(label, holding):
    # A first buy deferred by a limit-up lock must survive a following not_evaluated month.
    assert next_target("buy_hold", label, holding) is True


def test_buy_is_filled_at_the_next_open():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 12, 13)])
    sleeve = simulate_stock(s, [D(2020, 1, 31), D(2020, 2, 3)], {D(2020, 1, 31): j(BUY)}, "three_state")
    assert sleeve.values[0] == 1.0
    assert sleeve.values[1] == pytest.approx(after_cost_buy(1.0, 12) * 13)


def test_avoid_sells_at_the_next_open_with_fee_and_tax():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 10), (D(2020, 2, 28), 10, 10), (D(2020, 3, 2), 20, 20)])
    days = list(s.daily.index)
    sleeve = simulate_stock(s, days, {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(AVOID)}, "three_state")
    assert sleeve.values[-1] == pytest.approx(after_cost_buy(1.0, 10) * 20 * (1 - SELL_FEE - SELL_TAX))
    assert sleeve.trades == [(D(2020, 2, 3), "買進", 10.0), (D(2020, 3, 2), "賣出", 20.0)]


def test_watch_keeps_holding():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 10), (D(2020, 2, 28), 10, 10), (D(2020, 3, 2), 20, 20)])
    sleeve = simulate_stock(s, list(s.daily.index), {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(WATCH)}, "three_state")
    assert sleeve.values[-1] == pytest.approx(after_cost_buy(1.0, 10) * 20)


def test_limit_down_lock_defers_the_sell():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 10), (D(2020, 2, 28), 10, 10),
               (D(2020, 3, 2), 9, 9, 9, 9), (D(2020, 3, 3), 8, 8)])
    sleeve = simulate_stock(s, list(s.daily.index), {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(AVOID)}, "three_state")
    assert sleeve.values[-1] == pytest.approx(after_cost_buy(1.0, 10) * 8 * (1 - SELL_FEE - SELL_TAX))


def test_a_new_signal_replaces_an_unfilled_buy():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 11, 11, 11, 11), (D(2020, 2, 28), 12.1, 12.1, 12.1, 12.1),
               (D(2020, 3, 2), 12, 12)])
    sleeve = simulate_stock(s, list(s.daily.index), {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(AVOID)},
                            "three_state")
    # 2/3 and 2/28 are both locked limit-up; the 2/28 close turns the target off before 3/2 opens.
    assert sleeve.values == [1.0] * 4 and sleeve.buys == 0


def test_dividend_waits_for_the_next_execution_day():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 10), (D(2020, 2, 10), 10, 9),
               (D(2020, 2, 28), 9, 9), (D(2020, 3, 2), 9, 9)], cash={D(2020, 2, 10): 1.0})
    days = list(s.daily.index)
    sleeve = simulate_stock(s, days, {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(WATCH)}, "three_state")
    held = after_cost_buy(1.0, 10)
    assert sleeve.values[2] == pytest.approx(held * 9 + held)
    assert sleeve.exposure[3] < 1.0
    assert sleeve.values[-1] == pytest.approx((held + after_cost_buy(held, 9)) * 9)


def test_a_dividend_on_a_closed_day_is_paid_on_the_next_bar():
    s = stock([(D(2016, 7, 1), 10, 10), (D(2016, 7, 4), 10, 10), (D(2016, 7, 11), 9, 9)],
              cash={D(2016, 7, 8): 1.0})
    sleeve = simulate_stock(s, list(s.daily.index), {D(2016, 7, 1): j(BUY)}, "three_state")
    held = after_cost_buy(1.0, 10)
    assert sleeve.values[-1] == pytest.approx(held * 9 + held)


def test_a_later_signal_cancels_an_unfilled_buy_by_the_actual_position():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 11, 11, 11, 11), (D(2020, 2, 28), 12.1, 12.1, 12.1, 12.1),
               (D(2020, 3, 2), 12, 12)])
    sleeve = simulate_stock(s, list(s.daily.index), {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(WATCH)},
                            "three_state")
    assert sleeve.values[-1] == 1.0 and sleeve.trades == []


def test_capital_reduction_changes_shares_not_value():
    s = stock([(D(2014, 8, 29), 8, 8), (D(2014, 9, 1), 8, 8), (D(2014, 9, 9), 80, 80)], factors={D(2014, 9, 9): 0.1})
    sleeve = simulate_stock(s, list(s.daily.index), {D(2014, 8, 29): j(BUY)}, "three_state")
    assert sleeve.values[2] == pytest.approx(sleeve.values[1])


def test_halted_sessions_carry_the_last_close():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 12), (D(2020, 2, 5), 12, 15)])
    sessions = [D(2020, 1, 31), D(2020, 2, 3), D(2020, 2, 4), D(2020, 2, 5)]
    sleeve = simulate_stock(s, sessions, {D(2020, 1, 31): j(BUY)}, "three_state")
    assert sleeve.values[2] == sleeve.values[1]


def test_slippage_costs_both_sides():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 10), (D(2020, 2, 28), 10, 10), (D(2020, 3, 2), 10, 10)])
    days = list(s.daily.index)
    plan = {D(2020, 1, 31): j(BUY), D(2020, 2, 28): j(AVOID)}
    clean = simulate_stock(s, days, plan, "three_state").values[-1]
    slipped = simulate_stock(s, days, plan, "three_state", slippage=0.002).values[-1]
    assert slipped == pytest.approx(clean * (1 - 0.002) / (1 + 0.002))


def test_start_held_buys_unless_the_first_judgment_avoids():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 12)])
    days = list(s.daily.index)
    held = simulate_stock(s, days, {D(2020, 1, 31): j(WATCH)}, "three_state", start_held=True)
    flat = simulate_stock(s, days, {D(2020, 1, 31): j(WATCH)}, "three_state")
    avoided = simulate_stock(s, days, {D(2020, 1, 31): j(AVOID)}, "three_state", start_held=True)
    assert held.values[-1] > 1.0 and flat.values[-1] == 1.0 and avoided.values[-1] == 1.0
    assert avoided.flat_on_avoid and not held.flat_on_avoid


def test_buy_hold_enters_at_the_first_open_regardless_of_judgment():
    s = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 12)])
    sleeve = simulate_stock(s, list(s.daily.index), {D(2020, 1, 31): j(AVOID)}, "buy_hold")
    assert sleeve.values[-1] == pytest.approx(after_cost_buy(1.0, 10) * 12)


def test_portfolio_is_the_average_of_equal_sleeves():
    a = stock([(D(2020, 1, 31), 10, 10), (D(2020, 2, 3), 10, 20)])
    days = list(a.daily.index)
    in_ = simulate_stock(a, days, {D(2020, 1, 31): j(BUY)}, "three_state")
    out = simulate_stock(a, days, {D(2020, 1, 31): j(WATCH)}, "three_state")
    m = portfolio_metrics([in_, out])
    assert m.exposure == pytest.approx(np.mean([0.0, in_.values[1] / (in_.values[1] + 1.0)]))


# ---------------------------------------------------------------- pass rule

def m(cagr, mdd, sells=1, flat=False):
    return Metrics(cagr=cagr, mdd=mdd, exposure=1.0, sells=sells, flat_on_avoid=flat)


@pytest.mark.parametrize("rule,expected", [
    (m(0.150, -0.39), True),     # lags 0.5 points, drawdown 11 points better
    (m(0.170, -0.50), True),     # leads 1.5 points, same drawdown
    (m(0.155, -0.50), False),    # leads only 0.5 points, same drawdown
    (m(0.130, -0.30), False),    # lags 2 points
    (m(0.150, -0.45), False),    # drawdown gain under 10 points, no lead
    (m(-0.01, -0.01), False),    # negative return can't pass on the ratio
])
def test_beats_the_preregistered_rule(rule, expected):
    assert beats(rule, m(0.155, -0.50)) is expected


def test_verdict_needs_two_stocks_that_also_avoided_risk():
    win, hold = m(0.150, -0.39), m(0.155, -0.50)
    never_sold = m(0.150, -0.39, sells=0)
    checks = verdict(win, hold, {"a": (win, hold), "b": (never_sold, hold), "c": (hold, hold)}, win, hold, win)
    assert list(checks.values()) == [True, False, True, True]
    checks = verdict(win, hold, {"a": (win, hold), "b": (m(0.150, -0.39, 0, True), hold), "c": (hold, hold)},
                     win, hold, win)
    assert all(checks.values())
