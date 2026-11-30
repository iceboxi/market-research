import math

import numpy as np
import pandas as pd
import pytest

from market_research.rule_backtest import (
    BUY_FEE, Metrics, atr, cell_passes, max_drawdown, rule_passes, simulate, stop_states,
    swing_low_support, twr_index, xirr,
)

C = 10_000.0
NAN = math.nan


def etf(rows):
    """rows: (date, open, close) with a 1% range, or (date, open, high, low, close) as given."""
    out = []
    for r in rows:
        if len(r) == 3:
            d, o, c = r
            prices = [x for x in (o, c) if not math.isnan(x)]
            out.append((d, o, max(prices) * 1.01, min(prices) * 0.99, c))
        else:
            out.append(r)
    return pd.DataFrame(out, columns=["date", "open", "high", "low", "close"])


def shares_for(amount, price):
    return amount / (price * (1 + BUY_FEE))


# ---------------------------------------------------------------- signal

def test_atr_is_mean_of_last_true_ranges_including_today():
    high = [10, 12, 11, 15]
    low = [9, 10, 9, 11]
    close = [9.5, 11, 10, 14]
    # true ranges from day 1: max(2, 2.5, 0.5)=2.5; max(2, 0, 2)=2; max(4, 5, 1)=5
    out = atr(high, low, close, period=2)
    assert np.isnan(out[:2]).all()
    assert out[2] == pytest.approx((2.5 + 2) / 2)
    assert out[3] == pytest.approx((2 + 5) / 2)


def test_swing_low_is_usable_only_after_window_sessions():
    low = [100, 99, 98, 90, 97, 98, 99, 100]
    close = [101] * len(low)
    support = swing_low_support(low, close, window=2)
    assert np.isnan(support[:5]).all()
    assert support[5] == 90


def test_support_is_highest_confirmed_low_below_previous_close():
    low = [100, 90, 100, 100, 95, 100, 100, 100, 100]
    close = [110, 110, 110, 110, 110, 110, 110, 93, 97]
    support = swing_low_support(low, close, window=1)
    assert support[6] == 95
    assert support[8] == 90


def test_signal_states_ignore_future_bars():
    rng = np.random.default_rng(7)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, 400)))
    high, low = close * 1.01, close * 0.99
    full_support = swing_low_support(low, close, 10)
    full_stopped, full_line = stop_states(close, full_support, atr(high, low, close), 1.0)
    cut = 250
    part_support = swing_low_support(low[:cut], close[:cut], 10)
    part_stopped, part_line = stop_states(close[:cut], part_support, atr(high[:cut], low[:cut], close[:cut]), 1.0)
    np.testing.assert_array_equal(part_support, full_support[:cut])
    np.testing.assert_array_equal(part_stopped, full_stopped[:cut])
    np.testing.assert_array_equal(part_line, full_line[:cut])
    assert full_stopped.any() and not full_stopped.all()


def test_stop_starts_below_line_and_ends_only_above_line_plus_k_atr():
    close = [101, 99, 102, 106]
    support = [100] * 4
    stopped, line = stop_states(close, support, [5.0] * 4, k=1.0)
    assert stopped.tolist() == [False, True, True, False]
    assert np.isnan(line[0]) and line[1] == line[2] == 100 and np.isnan(line[3])


def test_k_zero_releases_on_any_close_above_the_line():
    stopped, _ = stop_states([101, 99, 100.5], [100] * 3, [5.0] * 3, k=0.0)
    assert stopped.tolist() == [False, True, False]


def test_line_stays_frozen_when_a_lower_support_appears():
    close = [101, 99, 90, 95, 104, 106]
    support = [100, 100, 80, 80, 80, 80]
    stopped, line = stop_states(close, support, [5.0] * 6, k=1.0)
    assert stopped.tolist() == [False, True, True, True, True, False]
    assert line[4] == 100


def test_nothing_is_stopped_before_the_rule_is_adopted():
    close = [99, 98, 99, 97]
    stopped, line = stop_states(close, [100] * 4, [5.0] * 4, k=1.0, first=2)
    assert stopped.tolist() == [False, False, True, True]
    assert np.isnan(line[:2]).all() and line[2] == 100


def test_missing_atr_never_releases_a_stop():
    stopped, _ = stop_states([101, 99, 120], [100] * 3, [5.0, 5.0, NAN], k=1.0)
    assert stopped.tolist() == [False, True, True]


# ---------------------------------------------------------------- execution

def test_plain_dca_buys_each_first_session_at_open_with_fee():
    frame = etf([("2020-01-02", 10, 10), ("2020-01-03", 11, 12), ("2020-02-03", 20, 20)])
    sim = simulate(frame, {}, {}, "plain", start="2020-01-01")
    expected = shares_for(C, 10) + shares_for(C, 20)
    assert sim.value[-1] == pytest.approx(expected * 20)
    assert sim.buys == 2 and sim.months == 2


def signal(pairs):
    return [d for d, _ in pairs], np.array([s for _, s in pairs])


def test_stop_decision_uses_the_previous_close():
    frame = etf([("2020-01-02", 10, 10), ("2020-02-03", 20, 20), ("2020-03-02", 40, 40)])
    dates, stopped = signal([("2020-01-02", False), ("2020-02-03", True), ("2020-03-02", True)])
    sim = simulate(frame, {}, {}, "no_rebuy", dates, stopped, start="2020-01-01")
    # February was decided on the January close (not stopped); March on the February close.
    assert sim.value[-1] == pytest.approx((shares_for(C, 10) + shares_for(C, 20)) * 40 + C)
    assert sim.skipped_months == 1


def stop_then_release_case(variant):
    frame = etf([("2020-01-31", 10, 10), ("2020-02-03", 10, 10), ("2020-02-10", 10, 10),
                 ("2020-02-11", 8, 8), ("2020-03-02", 8, 8), ("2020-04-01", 8, 8)])
    dates, stopped = signal([("2020-01-31", True), ("2020-02-03", True), ("2020-02-10", False),
                             ("2020-02-11", False), ("2020-03-02", False), ("2020-04-01", False)])
    return simulate(frame, {}, {}, variant, dates, stopped, start="2020-02-01")


def test_lump_on_release_buys_parked_cash_at_the_next_open():
    sim = stop_then_release_case("lump_on_release")
    assert sim.buys == 3
    assert sim.value[-1] == pytest.approx(shares_for(3 * C, 8) * 8)


def test_staged_catches_up_at_most_one_contribution_a_month():
    sim = stop_then_release_case("staged")
    # Feb parked; Mar buys its own C plus the Feb backlog; Apr only its own.
    assert sim.value[-1] == pytest.approx(shares_for(3 * C, 8) * 8)
    assert sim.buys == 2


def test_no_rebuy_keeps_parked_cash_out_for_good():
    sim = stop_then_release_case("no_rebuy")
    assert sim.value[-1] == pytest.approx(shares_for(2 * C, 8) * 8 + C)


def test_one_price_limit_up_defers_the_buy():
    frame = etf([("2019-12-31", 10, 10), ("2020-01-02", 11, 11, 11, 11), ("2020-01-03", 11.5, 11.5)])
    sim = simulate(frame, {}, {}, "plain", start="2019-12-01")
    assert sim.value[-1] == pytest.approx((shares_for(C, 10) + shares_for(C, 11.5)) * 11.5)


def test_one_price_day_inside_the_limit_still_fills():
    frame = etf([("2019-12-31", 10, 10), ("2020-01-02", 10.5, 10.5, 10.5, 10.5)])
    sim = simulate(frame, {}, {}, "plain", start="2019-12-01")
    assert sim.value[-1] == pytest.approx((shares_for(C, 10) + shares_for(C, 10.5)) * 10.5)


def test_missing_open_defers_the_buy_instead_of_filling_at_zero():
    frame = etf([("2020-01-02", NAN, 10), ("2020-01-03", 12, 12)])
    sim = simulate(frame, {}, {}, "plain", start="2020-01-01")
    assert sim.value[0] == pytest.approx(C)
    assert sim.value[-1] == pytest.approx(shares_for(C, 12) * 12)


def test_split_multiplies_shares_and_keeps_value():
    frame = etf([("2020-01-02", 100, 100), ("2020-01-03", 25, 25)])
    sim = simulate(frame, {}, {"2020-01-03": 4.0}, "plain", start="2020-01-01")
    assert sim.value[1] == pytest.approx(sim.value[0])


def test_one_price_split_day_is_judged_on_the_adjusted_previous_close():
    # Unadjusted, 27.5 looks like -72.5% from 100; adjusted for the split it is +10%, a lock.
    frame = etf([("2020-01-31", 100, 100), ("2020-02-03", 27.5, 27.5, 27.5, 27.5), ("2020-02-04", 28, 28)])
    sim = simulate(frame, {}, {"2020-02-03": 4.0}, "plain", start="2020-01-01")
    assert sim.value[-1] == pytest.approx((shares_for(C, 100) * 4 + shares_for(C, 28)) * 28)


def test_one_price_ex_dividend_day_is_judged_on_the_dividend_adjusted_previous_close():
    # Unadjusted, 9.9 looks like -1% from 10; against the 9.0 ex-dividend reference it is +10%, a lock.
    frame = etf([("2020-01-31", 10, 10), ("2020-02-03", 9.9, 9.9, 9.9, 9.9), ("2020-02-04", 10, 10)])
    sim = simulate(frame, {"2020-02-03": 1.0}, {}, "plain", start="2020-01-01")
    held = shares_for(C, 10)
    assert sim.value[-1] == pytest.approx((held + shares_for(C + held, 10)) * 10)


def test_cash_dividend_is_paid_on_the_ex_date_and_reinvested_next_month():
    frame = etf([("2020-01-02", 10, 10), ("2020-01-10", 9, 9), ("2020-02-03", 9, 9)])
    sim = simulate(frame, {"2020-01-10": 1.0}, {}, "plain", start="2020-01-01")
    held = shares_for(C, 10)
    assert sim.value[1] == pytest.approx(held * 9 + held * 1.0)
    assert sim.value[2] == pytest.approx((held + shares_for(C + held, 9)) * 9)


def test_an_action_on_a_day_without_a_bar_applies_on_the_next_bar():
    frame = etf([("2020-01-02", 10, 10), ("2020-01-13", 9, 9)])
    sim = simulate(frame, {"2020-01-10": 1.0}, {}, "plain", start="2020-01-01")
    held = shares_for(C, 10)
    assert sim.value[1] == pytest.approx(held * 9 + held * 1.0)


def test_lump_sum_contributes_once_and_reinvests_dividends():
    frame = etf([("2020-01-02", 10, 10), ("2020-01-10", 9, 9), ("2020-02-03", 9, 9)])
    sim = simulate(frame, {"2020-01-10": 1.0}, {}, "lump_sum", start="2020-01-01")
    held = shares_for(C, 10)
    assert len(sim.flows) == 1
    assert sim.value[2] == pytest.approx((held + shares_for(held, 9)) * 9)


def test_signal_variants_require_a_signal():
    with pytest.raises(ValueError):
        simulate(etf([("2020-01-02", 10, 10)]), {}, {}, "lump_on_release")


# ---------------------------------------------------------------- metrics

def test_contributions_do_not_count_as_returns():
    frame = etf([("2020-01-02", 10, 10), ("2020-02-03", 10, 10), ("2020-03-02", 10, 10)])
    index = twr_index(simulate(frame, {}, {}, "plain", start="2020-01-01"))
    # Price never moves, so the index only loses the fee paid on each new contribution.
    assert index[0] == pytest.approx(1 / (1 + BUY_FEE))
    assert index[1] / index[0] == pytest.approx(2 / (2 + BUY_FEE))
    assert index[2] / index[1] == pytest.approx(3 / (3 + BUY_FEE))


def test_twr_follows_the_price_between_contributions():
    frame = etf([("2020-01-02", 10, 10), ("2020-01-03", 12, 12), ("2020-02-03", 12, 6)])
    index = twr_index(simulate(frame, {}, {}, "plain", start="2020-01-01"))
    assert index[1] / index[0] == pytest.approx(1.2)
    assert max_drawdown(index) < -0.4


def test_xirr_known_answer():
    assert xirr([("2021-01-01", -100.0), ("2022-01-01", 110.0)]) == pytest.approx(0.10, abs=1e-9)
    assert xirr([("2021-01-01", -100.0), ("2021-07-02", -100.0), ("2022-01-01", 200.0)]) == pytest.approx(0.0, abs=1e-9)


def test_max_drawdown_known_answer():
    assert max_drawdown([1.0, 1.2, 0.9, 1.3]) == pytest.approx(-0.25)


def m(xirr_, mdd):
    return Metrics(xirr=xirr_, twr_cagr=0, mdd=mdd, multiple=0, exposure=0, skipped=0, buys=0)


@pytest.mark.parametrize("rule,expected", [
    (m(0.099, -0.47), True),    # small lag, drawdown 3 points better
    (m(0.101, -0.50), True),    # higher XIRR, same drawdown
    (m(0.095, -0.40), False),   # lags more than 0.25 points a year
    (m(0.099, -0.49), False),   # drawdown gain under 2 points and no XIRR edge
    (m(0.090, -0.30), False),   # holding cash: better ratio, too much lag
    (m(0.1001, -0.5005), False),  # higher XIRR but worse drawdown and ratio
])
def test_cell_passes_the_preregistered_rule(rule, expected):
    assert cell_passes(rule, m(0.10, -0.50)) is expected


def test_rule_passes_needs_six_of_nine_cells():
    six = {i: i < 6 for i in range(9)}
    five = {i: i < 5 for i in range(9)}
    assert rule_passes(six) and not rule_passes(five)
