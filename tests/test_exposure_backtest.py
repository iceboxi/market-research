import importlib.util
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from market_research.exposure_backtest import (
    BUY_FEE,
    D2_CAGR_DIFF,
    D2_MDD_DIFF,
    ETF_SELL_TAX,
    SELL_FEE,
    ExposureMetrics,
    build_synthetic_631,
    compute_metrics,
    compute_stress_drifts,
    d1_cell_passes,
    evaluate_d1,
    evaluate_d2,
    fillable_bar,
    limit_pct,
    longest_recovery_days,
    mdd_recovery_days,
    simulate_portfolio,
    stress_group_adverse,
    worst_12m_return,
)

C = 10_000.0
NAN = math.nan
SELL_COST = SELL_FEE + ETF_SELL_TAX


def etf(rows):
    """Build bar DataFrame from (date, open, close) or full (date, open, high, low, close) rows."""
    out = []
    for r in rows:
        if len(r) == 3:
            d, o, c = r
            prices = [x for x in (o, c) if not math.isnan(x)]
            hi = max(prices) * 1.01 if prices else NAN
            lo = min(prices) * 0.99 if prices else NAN
            out.append((d, o, hi, lo, c))
        else:
            out.append(r)
    return pd.DataFrame(out, columns=["date", "open", "high", "low", "close"])


def buy_shares(cash: float, price: float) -> float:
    return (cash / (1.0 + BUY_FEE)) / price


def _load_fetch_history():
    path = Path(__file__).resolve().parents[1] / "knowledge" / "data" / "fetch_history.py"
    spec = importlib.util.spec_from_file_location("fetch_history", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- no-lookahead & L* definition

def test_no_lookahead_truncating_future_bars_keeps_prefix_identical():
    f50 = etf([
        ("2020-01-02", 100, 100), ("2020-01-03", 100, 105),
        ("2020-02-03", 106, 110), ("2020-02-04", 110, 108),
        ("2020-03-02", 108, 120), ("2020-04-01", 120, 80),
    ])
    f631 = etf([
        ("2020-01-02", 50, 50), ("2020-01-03", 50, 90),
        ("2020-02-03", 92, 95), ("2020-02-04", 95, 90),
        ("2020-03-02", 90, 110), ("2020-04-01", 110, 40),
    ])
    full = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    cut = 4
    part = simulate_portfolio(f50.iloc[:cut], {}, {}, f631.iloc[:cut], {}, {}, "V1", 1.5, start="2020-01-01")
    assert len(full.dates) == 6
    assert len(part.dates) == cut
    assert len(part.flows) == 2
    assert part.trades >= 4
    assert part.value[-1] > 0
    assert part.dates == full.dates[:cut]
    assert part.value == pytest.approx(full.value[:cut])
    assert part.exposures == pytest.approx(full.exposures[:cut])
    assert part.flows == full.flows[:2]


def test_order_sizing_uses_t_minus_1_close_not_t_close():
    base_50 = etf([("2020-01-02", 100, 100), ("2020-02-03", 100, 100)])
    alt_50 = etf([("2020-01-02", 100, 100), ("2020-02-03", 100, 500)])
    base_631 = etf([("2020-01-02", 50, 50), ("2020-02-03", 50, 50)])
    alt_631 = etf([("2020-01-02", 50, 50), ("2020-02-03", 50, 20)])
    s_base = simulate_portfolio(base_50, {}, {}, base_631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_alt = simulate_portfolio(alt_50, {}, {}, alt_631, {}, {}, "V1", 1.5, start="2020-01-01")
    exp_shares_50 = buy_shares(0.5 * C, 100) * 2
    exp_shares_631 = buy_shares(0.5 * C, 50) * 2
    assert s_base.value[1] == pytest.approx(exp_shares_50 * 100 + exp_shares_631 * 50)
    assert s_alt.value[1] == pytest.approx(exp_shares_50 * 500 + exp_shares_631 * 20)


def test_l_star_does_not_count_uninvested_cash_as_exposure_one():
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-15", 150, 150), ("2020-02-03", 150, 150)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-15", 50, 50), ("2020-02-03", 50, 60)])
    sh50_m1 = buy_shares(0.5 * C, 100)
    sh631_m1 = buy_shares(0.5 * C, 100)
    div_cash = sh50_m1 * 10.0
    n_cash = div_cash + C
    w_plus = sh50_m1 * 150.0 + sh631_m1 * 50.0 + n_cash
    l_star = 0.5 * w_plus
    vl = sh631_m1 * 50.0
    assert l_star - vl > 0.5 * n_cash

    s_v1 = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_v3 = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V3", 1.5, start="2020-01-01")

    for sim, cap_631 in ((s_v1, n_cash), (s_v3, 0.5 * n_cash)):
        b631 = min(cap_631, max(0.0, l_star - vl))
        b50 = n_cash - b631
        v50_end = (sh50_m1 + buy_shares(b50, 150.0)) * 150.0
        vl_end = (sh631_m1 + buy_shares(b631, 50.0)) * 60.0
        total = v50_end + vl_end
        assert sim.value[-1] == pytest.approx(total)
        assert sim.exposures[-1] == pytest.approx((v50_end + 2.0 * vl_end) / total)

    assert s_v1.value[-1] > s_v3.value[-1]


def test_lump_sum_v3_never_buys_00631l_after_month_one():
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-15", 90, 90), ("2020-02-03", 90, 90)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-15", 50, 50), ("2020-02-03", 50, 50)])
    sim = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V3", 1.5,
                             start="2020-01-01", lump_sum=True)
    assert sim.trades == 3
    sh50_m1 = buy_shares(0.5 * C, 100)
    sh631_m1 = buy_shares(0.5 * C, 100)
    expected = (sh50_m1 + buy_shares(sh50_m1 * 10.0, 90)) * 90 + sh631_m1 * 50
    assert sim.value[-1] == pytest.approx(expected)


# ---------------------------------------------------------------- suspension & limits & sell-before-buy

def test_suspension_values_held_shares_at_last_close_without_zeroing_or_dropping():
    f50 = etf([
        ("2020-01-02", 100, 100), ("2020-01-03", 105, 105),
        ("2020-01-06", 110, 110), ("2020-01-07", 110, 110),
    ])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-07", 50, 50)])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {"2020-01-07": 2.0}, "B1", 1.5, start="2020-01-01")
    assert len(sim.dates) == 4
    sh50 = buy_shares(0.5 * C, 100)
    sh631 = buy_shares(0.5 * C, 100)
    assert sim.value[1] == pytest.approx(sh50 * 105 + sh631 * 100)
    assert sim.value[2] == pytest.approx(sh50 * 110 + sh631 * 100)
    assert sim.value[3] == pytest.approx(sh50 * 110 + sh631 * 2.0 * 50)


def test_missing_open_and_nan_close_never_fill_or_value_at_zero():
    f50 = etf([("2020-01-02", NAN, 100), ("2020-01-03", 100, NAN), ("2020-01-06", 100, 110)])
    f631 = etf([("2020-01-02", 50, 50), ("2020-01-03", 50, 50), ("2020-01-06", 50, 55)])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {}, "B0", 1.0, start="2020-01-01")
    assert sim.value[0] == pytest.approx(C)
    assert sim.value[1] == pytest.approx(buy_shares(C, 100) * 100)
    assert sim.value[2] == pytest.approx(buy_shares(C, 100) * 110)


def test_split_or_dividend_on_nan_close_preserves_continuity():
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-03", 90, NAN), ("2020-01-06", 90, 90)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-03", 50, NAN), ("2020-01-06", 50, 50)])
    sim = simulate_portfolio(
        f50, {"2020-01-03": 10.0}, {}, f631, {}, {"2020-01-03": 2.0},
        "B1", 1.5, start="2020-01-01",
    )
    assert sim.trades == 2
    assert sim.value[0] == pytest.approx(buy_shares(0.5 * C, 100) * 100 * 2)
    assert sim.value[1] == pytest.approx(sim.value[0])
    assert sim.value[2] == pytest.approx(sim.value[0])


def test_a_buy_carried_into_the_next_month_keeps_its_order_and_counts_in_w_plus_not_n():
    # Decided on #234 (2026-12-06): the carried cash is in W+ but not in the new money N.
    f50 = etf([("2020-01-02", 100, 100), ("2020-02-03", NAN, 100), ("2020-03-02", 100, 100),
               ("2020-03-03", 100, 100)])
    f631 = etf([("2020-01-02", 50, 50), ("2020-02-03", 50, 40), ("2020-03-02", 40, 40),
                ("2020-03-03", 44, 44)])
    sh50 = buy_shares(0.5 * C, 100)
    sh631 = buy_shares(0.5 * C, 50) * 2
    carried_50 = 0.5 * C

    b1 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "B1", 1.5, start="2020-01-01")
    assert b1.deferred_contributions == 1
    b1_50 = sh50 + buy_shares(carried_50 + 0.5 * C, 100)
    b1_631 = sh631 + buy_shares(0.5 * C, 40)
    assert b1.value[3] == pytest.approx(b1_50 * 100 + b1_631 * 44)

    v3 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V3", 1.5, start="2020-01-01")
    v_l = sh631 * 40
    w_plus = sh50 * 100 + v_l + carried_50 + C
    buy_631 = min(0.5 * C, max(0.0, 0.5 * w_plus - v_l))
    assert 0.5 * (w_plus - carried_50) - v_l < buy_631
    v3_50 = sh50 + buy_shares(carried_50 + C - buy_631, 100)
    v3_631 = sh631 + buy_shares(buy_631, 40)
    assert v3.value[3] == pytest.approx(v3_50 * 100 + v3_631 * 44)


def test_a_carried_00631l_buy_counts_toward_v_l_and_the_planned_exposure():
    # Decided on #234 (2026-12-07): the unfilled 00631L order counts toward V_L.
    f50 = etf([("2020-01-02", 100, 100), ("2020-02-03", 100, 100), ("2020-03-02", 100, 100),
               ("2020-03-03", 100, 100)])
    f631 = etf([("2020-01-02", 50, 50), ("2020-02-03", NAN, 50), ("2020-03-02", 50, 50),
                ("2020-03-03", 55, 55)])
    sh50 = buy_shares(0.5 * C, 100) * 2
    sh631 = buy_shares(0.5 * C, 50)
    carried_631 = 0.5 * C
    w_plus = sh50 * 100 + sh631 * 50 + carried_631 + C
    v_l = sh631 * 50 + carried_631

    b1 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "B1", 1.5, start="2020-01-01")
    assert b1.planned_exposures_non_deferred == pytest.approx([1.5, 1.0 + (v_l + 0.5 * C) / w_plus])
    assert b1.value[3] == pytest.approx(
        (sh50 + buy_shares(0.5 * C, 100)) * 100 + (sh631 + buy_shares(carried_631 + 0.5 * C, 50)) * 55)

    v1 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    buy_631 = min(C, max(0.0, 0.5 * w_plus - v_l))
    assert v1.planned_exposures_non_deferred == pytest.approx([1.5, 1.0 + (v_l + buy_631) / w_plus])
    assert v1.value[3] == pytest.approx(
        (sh50 + buy_shares(C - buy_631, 100)) * 100 + (sh631 + buy_shares(carried_631 + buy_631, 50)) * 55)


def test_sell_before_buy_and_deferred_sell_defer_paired_buy():
    f50 = etf([
        ("2020-01-02", 100, 100), ("2020-01-31", 100, 100),
        ("2020-02-03", 100, 100), ("2020-02-04", 100, 100),
    ])
    f631 = etf([
        ("2020-01-02", 50, 50), ("2020-01-31", 200, 200),
        ("2020-02-03", 160, 160, 160, 160),
        ("2020-02-04", 150, 165, 148, 150),
    ])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.25, start="2020-01-01")

    sh50 = buy_shares(0.75 * C, 100)
    sh631 = buy_shares(0.25 * C, 50)
    w_plus = sh50 * 100 + sh631 * 200 + C
    sell_target = sh631 * 200 - 0.25 * w_plus
    assert sell_target > 0

    sh50_after_c = sh50 + buy_shares(C, 100)
    assert sim.value[2] == pytest.approx(sh50_after_c * 100 + sh631 * 160)
    assert sim.deferred_contributions == 1

    sell_sh = min(sh631, sell_target / 160.0)
    net_proceeds = sell_sh * 150.0 * (1.0 - SELL_COST)
    sh631_end = sh631 - sell_sh
    sh50_end = sh50_after_c + buy_shares(net_proceeds, 100)
    assert sim.value[3] == pytest.approx(sh50_end * 100 + sh631_end * 150)
    assert sim.total_taxes == pytest.approx(sell_sh * 150.0 * ETF_SELL_TAX)


def test_one_price_limit_up_defers_buy_and_deferred_sell_caps_at_held_shares():
    f50 = etf([
        ("2020-01-02", 100, 100),
        ("2020-01-31", 100, 100),
        ("2020-02-03", 110, 110, 110, 110),
        ("2020-02-04", 112, 112),
        ("2020-02-05", 115, 115),
    ])
    f631 = etf([
        ("2020-01-02", 50, 50),
        ("2020-01-31", 1000, 1000),
        ("2020-02-03", 800, 800, 800, 800),
        ("2020-02-04", 640, 640, 640, 640),
        ("2020-02-05", 550, 550),
    ])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.25, start="2020-01-01")
    sh50 = buy_shares(0.75 * C, 100)
    sh631 = buy_shares(0.25 * C, 50)
    assert sim.value[2] == pytest.approx(sh50 * 110 + sh631 * 800 + C)
    assert sim.deferred_contributions == 1

    sh50_m2 = sh50 + buy_shares(C, 112.0)
    assert sim.value[3] == pytest.approx(sh50_m2 * 112.0 + sh631 * 640.0)

    net_proceeds = sh631 * 550.0 * (1.0 - SELL_COST)
    sh50_end = sh50_m2 + buy_shares(net_proceeds, 115.0)
    assert sim.value[4] == pytest.approx(sh50_end * 115.0)
    assert sim.exposures[4] == pytest.approx(1.0)


def test_v2_sells_0050_to_buy_00631l_when_below_lower_band():
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-31", 1000, 1000), ("2020-02-03", 1000, 1000)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-31", 10, 10), ("2020-02-03", 10, 10)])
    s_v1 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_v2 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V2", 1.5, start="2020-01-01")
    assert s_v2.total_taxes > 0
    assert s_v1.total_taxes == 0
    assert s_v2.exposures[-1] > s_v1.exposures[-1]
    assert s_v2.exposures[-1] == pytest.approx(1.5, abs=0.01)


def test_limit_pct_switches_7_10_and_14_20_on_2015_06_01():
    assert limit_pct("2015-05-29", leveraged=False) == 7.0
    assert limit_pct("2015-06-01", leveraged=False) == 10.0
    assert limit_pct("2015-05-29", leveraged=True) == 14.0
    assert limit_pct("2015-06-01", leveraged=True) == 20.0

    assert fillable_bar(113.8, 113.8, 113.8, 113.8, 100.0, "2015-05-29", "buy", leveraged=True) is False
    assert fillable_bar(113.8, 113.8, 113.8, 113.8, 100.0, "2015-06-01", "buy", leveraged=True) is True
    assert fillable_bar(119.8, 119.8, 119.8, 119.8, 100.0, "2015-06-01", "buy", leveraged=True) is False
    assert fillable_bar(86.2, 86.2, 86.2, 86.2, 100.0, "2015-05-29", "sell", leveraged=True) is False
    assert fillable_bar(86.2, 86.2, 86.2, 86.2, 100.0, "2015-06-01", "sell", leveraged=True) is True


# ---------------------------------------------------------------- stress test & recovery & verdicts

def test_stress_drift_sign_and_synthetic_close_execution():
    taiex_15 = pd.DataFrame({"date": ["2015-01-05", "2015-01-06"], "return_index": [100.0, 101.0]})
    taiex = pd.DataFrame({
        "date": ["2015-01-05", "2015-01-06", "2024-01-02", "2024-01-03", "2026-03-30", "2026-03-31"],
        "return_index": [100.0, 101.0, 101.0, 102.01, 102.01, 103.0301],
    })
    e631 = pd.DataFrame({
        "date": ["2015-01-05", "2015-01-06", "2024-01-02", "2024-01-03", "2026-03-30", "2026-03-31"],
        "close": [100.0, 102.5, 102.5, 103.525, 103.525, 10.0],
    })
    drifts = compute_stress_drifts(taiex, e631, {"2026-03-31": 22.0})
    assert drifts["zero"] == 0.0
    assert drifts["2015_2023"] == pytest.approx(0.005)
    assert drifts["2024_2026"] == pytest.approx(-0.010 / 3.0)

    syn_pos = build_synthetic_631(taiex_15, 0.005, start="2015-01-05", end="2015-01-06")
    syn_neg = build_synthetic_631(taiex_15, -0.010, start="2015-01-05", end="2015-01-06")
    assert syn_pos["open"].isna().all()
    assert syn_pos["close"].iloc[1] == pytest.approx(100.0 * (1.0 + 0.02 + 0.005))
    assert syn_neg["close"].iloc[1] == pytest.approx(100.0 * (1.0 + 0.02 - 0.010))

    f50 = etf([("2015-01-05", 10, 10), ("2015-01-06", 10, 11)])
    sim = simulate_portfolio(f50, {}, {}, syn_pos, {}, {}, "V1", 1.5,
                             start="2015-01-05", end="2015-01-06", fill_price="close", check_limits=False)
    assert sim.trades == 2
    assert sim.value[0] == pytest.approx(buy_shares(0.5 * C, 10) * 10 + buy_shares(0.5 * C, 100) * 100)


def test_recovery_days_distinguishes_recovered_and_unrecovered():
    assert mdd_recovery_days([100, 120, 60, 120, 118]) == 2
    assert mdd_recovery_days([100, 120, 60, 119]) is None
    assert mdd_recovery_days([100, 110, 120]) == 0

    assert longest_recovery_days([100, 120, 60, 120, 118]) == (2, True)
    assert longest_recovery_days([100, 120, 60, 119]) == (2, False)
    assert longest_recovery_days([100, 110, 120]) == (0, True)


def test_worst_12m_return_handles_leap_year():
    dates = ["2019-02-28", "2020-02-29", "2021-02-28"]
    idx = np.array([1.0, 0.8, 0.9])
    assert worst_12m_return(dates, idx) == pytest.approx(-0.2)


def test_all_deferred_contributions_fails_d1_cap_closed():
    f50 = etf([("2020-01-02", NAN, 100), ("2021-01-04", NAN, 100)])
    f631 = etf([("2020-01-02", NAN, 50), ("2021-01-04", NAN, 50)])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    mt = compute_metrics(sim)
    assert math.isnan(mt.max_planned_exposure)
    assert d1_cell_passes(mt, _em(twr=-0.1, mdd=-0.5, exp_max=1.8), 1.5).c3_cap is False


def _em(twr=0.10, mdd=-0.30, exp_max=1.55, planned_max=1.55, mdd_rec=100) -> ExposureMetrics:
    ratio = twr / abs(mdd) if mdd else math.inf
    return ExposureMetrics(
        twr_cagr=twr, mdd=mdd, reward_to_drawdown=ratio, xirr=twr, worst_12m=-0.20,
        max_recovery_days=mdd_rec or 100, max_recovery_recovered=mdd_rec is not None,
        mdd_recovery_days=mdd_rec, exposure_mean=1.4, exposure_max=exp_max, exposure_min=1.2,
        max_planned_exposure=planned_max, trades=10, total_fees=100, total_taxes=10, total_costs=110,
    )


def test_d1_verdict_checks_both_targets_and_all_three_criteria():
    b1_125 = _em(twr=0.20, mdd=-0.42, exp_max=1.55)
    v1_125_ok = _em(twr=0.20, mdd=-0.40, exp_max=1.36, planned_max=1.35)
    b1_150 = _em(twr=0.25, mdd=-0.48, exp_max=1.80)
    v1_150_ok = _em(twr=0.25, mdd=-0.44, exp_max=1.60, planned_max=1.60)

    assert d1_cell_passes(v1_125_ok, b1_125, 1.25).passed is True
    assert d1_cell_passes(_em(twr=0.18, mdd=-0.40, exp_max=1.36, planned_max=1.35), b1_125, 1.25).c1_ratio is False
    assert d1_cell_passes(_em(twr=0.20, mdd=-0.405, exp_max=1.36, planned_max=1.35), b1_125, 1.25).passed is False
    assert d1_cell_passes(_em(twr=0.20, mdd=-0.40, exp_max=1.36, planned_max=1.36), b1_125, 1.25).passed is False
    assert d1_cell_passes(_em(twr=0.20, mdd=-0.40, exp_max=1.55, planned_max=1.35), b1_125, 1.25).passed is False

    verdict = evaluate_d1({(1.25, "B1"): b1_125, (1.25, "V1"): v1_125_ok, (1.5, "B1"): b1_150, (1.5, "V1"): v1_150_ok})
    assert verdict.passed is True
    assert "實盤通過" in verdict.label

    fail_verdict = evaluate_d1({
        (1.25, "B1"): b1_125, (1.25, "V1"): _em(twr=0.20, mdd=-0.405, exp_max=1.36, planned_max=1.35),
        (1.5, "B1"): b1_150, (1.5, "V1"): v1_150_ok,
    })
    assert fail_verdict.passed is False


def test_d2_stress_adverse_and_verdict_branches():
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=400), _em(mdd=-0.60, mdd_rec=None), 1.5, "zero", 0.0).adverse is True
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=None), _em(mdd=-0.61, mdd_rec=None), 1.5, "zero", 0.0).adverse is False
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=None), _em(mdd=-0.62, mdd_rec=None), 1.5, "zero", 0.0).adverse is True
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=400), _em(mdd=-0.60, mdd_rec=650), 1.5, "zero", 0.0).adverse is True

    drifts = {"zero": 0.0, "2015_2023": 0.0001, "2024_2026": -0.0002}
    main_neutral = {
        (1.25, "V2"): _em(twr=0.22, mdd=-0.40), (1.25, "V3"): _em(twr=0.22, mdd=-0.40),
        (1.5, "V2"): _em(twr=0.25, mdd=-0.44), (1.5, "V3"): _em(twr=0.25, mdd=-0.44),
    }
    stress_ok = {
        (t, dk, v): _em(mdd=-0.65, mdd_rec=800)
        for t in (1.25, 1.5) for dk in drifts for v in ("V2", "V3")
    }
    assert evaluate_d2(main_neutral, stress_ok, drifts).outcome == "inconclusive"

    main_no_avg = {
        (1.25, "V2"): _em(twr=0.220, mdd=-0.42), (1.25, "V3"): _em(twr=0.216, mdd=-0.40),
        (1.5, "V2"): _em(twr=0.250, mdd=-0.46), (1.5, "V3"): _em(twr=0.246, mdd=-0.44),
    }
    assert evaluate_d2(main_no_avg, stress_ok, drifts).outcome == "support_no_averaging"

    main_avg = {
        (1.25, "V2"): _em(twr=0.226, mdd=-0.41), (1.25, "V3"): _em(twr=0.220, mdd=-0.40),
        (1.5, "V2"): _em(twr=0.256, mdd=-0.45), (1.5, "V3"): _em(twr=0.250, mdd=-0.44),
    }
    assert evaluate_d2(main_avg, stress_ok, drifts).outcome == "support_averaging"

    stress_one_bad = dict(stress_ok)
    stress_one_bad[(1.5, "2024_2026", "V2")] = _em(mdd=-0.68, mdd_rec=800)
    assert evaluate_d2(main_avg, stress_one_bad, drifts).outcome == "inconclusive"

    stress_all_bad = {
        (t, dk, v): _em(mdd=(-0.68 if v == "V2" else -0.65), mdd_rec=800)
        for t in (1.25, 1.5) for dk in drifts for v in ("V2", "V3")
    }
    assert evaluate_d2(main_neutral, stress_all_bad, drifts).outcome == "support_no_averaging"
    assert evaluate_d2(main_avg, stress_all_bad, drifts).outcome == "support_no_averaging"

    main_tie = {
        (1.25, "V2"): _em(twr=0.225, mdd=-0.42), (1.25, "V3"): _em(twr=0.220, mdd=-0.40),
        (1.5, "V2"): _em(twr=0.255, mdd=-0.46), (1.5, "V3"): _em(twr=0.250, mdd=-0.44),
    }
    for target in (1.25, 1.5):
        assert main_tie[(target, "V2")].twr_cagr - main_tie[(target, "V3")].twr_cagr == pytest.approx(D2_CAGR_DIFF)
        assert main_tie[(target, "V3")].mdd - main_tie[(target, "V2")].mdd == pytest.approx(D2_MDD_DIFF)
    tie = evaluate_d2(main_tie, stress_ok, drifts)
    assert (tie.main_no_avg, tie.main_avg, tie.outcome) == (True, True, "inconclusive")


# ---------------------------------------------------------------- fetch_history strict ETF check

def test_fetch_history_strict_etf_rejects_missing_split_and_accepts_valid_split():
    fh = _load_fetch_history()
    px = [
        {"date": "2026-03-24", "close": 443.15},
        {"date": "2026-03-31", "close": 19.26},
    ]
    with pytest.raises(RuntimeError, match="without action"):
        fh.total_return_index(px, [], [], limit_before=14.0, limit_after=20.0, strict=True)

    px_early = [{"date": "2015-05-04", "close": 20.0}, {"date": "2015-05-05", "close": 23.2}]
    with pytest.raises(RuntimeError, match="exceeds 14.0%"):
        fh.total_return_index(px_early, [], [], limit_before=14.0, limit_after=20.0, strict=True)

    split = [{"date": "2026-03-31", "PostReductionReferencePrice": 20.14, "ClosingPriceonTheLastTradingDay": 443.15}]
    tri, _ = fh.total_return_index(px, [], split, limit_before=14.0, limit_after=20.0, strict=True)
    assert tri["2026-03-31"] / tri["2026-03-24"] == pytest.approx(19.26 / 20.14)
