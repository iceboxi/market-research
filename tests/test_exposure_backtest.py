import importlib.util
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from market_research.exposure_backtest import (
    BAND,
    BUY_FEE,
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
    """rows: (date, open, close) with a 1% range, or (date, open, high, low, close) as given."""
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
    assert part.dates == full.dates[:cut]
    assert part.value == pytest.approx(full.value[:cut])
    assert part.exposures == pytest.approx(full.exposures[:cut])
    assert part.flows == full.flows[:2]


def test_order_sizing_uses_t_minus_1_close_not_t_close():
    # Month 2 opens at 100 on 2020-02-03; changing day t close from 100 to 500 must not change shares bought.
    base_50 = etf([("2020-01-02", 100, 100), ("2020-02-03", 100, 100)])
    alt_50 = etf([("2020-01-02", 100, 100), ("2020-02-03", 100, 500)])
    base_631 = etf([("2020-01-02", 50, 50), ("2020-02-03", 50, 50)])
    alt_631 = etf([("2020-01-02", 50, 50), ("2020-02-03", 50, 20)])
    s_base = simulate_portfolio(base_50, {}, {}, base_631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_alt = simulate_portfolio(alt_50, {}, {}, alt_631, {}, {}, "V1", 1.5, start="2020-01-01")
    # Verify exposure/value reflects identical shares at different close prices on 2020-02-03.
    # Month 1 (E*=1.5): 0.5*C in 0050, 0.5*C in 00631L. Month 2 (t-1 closes equal): same 0.5*C / 0.5*C split.
    exp_shares_50 = buy_shares(0.5 * C, 100) * 2
    exp_shares_631 = buy_shares(0.5 * C, 50) * 2
    assert s_base.value[1] == pytest.approx(exp_shares_50 * 100 + exp_shares_631 * 50)
    assert s_alt.value[1] == pytest.approx(exp_shares_50 * 500 + exp_shares_631 * 20)


def test_l_star_does_not_count_uninvested_cash_as_exposure_one():
    # Month 1 (E*=1.5): 5,000 in 0050, 5,000 in 00631L.
    # Month 2: 0050 pays dividend 10/share and rises to 150 while 00631L drops to 50 -> L* - V_L > 0.5*N.
    # V1 allocates up to min(N, L* - V_L); V3 caps 00631L new-cash buy at (E*-1)*N = 0.5*N.
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-15", 150, 150), ("2020-02-03", 150, 150)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-15", 50, 50), ("2020-02-03", 50, 50)])
    sh50_m1 = buy_shares(0.5 * C, 100)
    sh631_m1 = buy_shares(0.5 * C, 100)
    div_cash = sh50_m1 * 10.0
    n_cash = div_cash + C
    v50 = sh50_m1 * 150.0
    vl = sh631_m1 * 50.0
    w_plus = v50 + vl + n_cash
    l_star = 0.5 * w_plus
    assert l_star - vl > 0.5 * n_cash

    s_v1 = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_v3 = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V3", 1.5, start="2020-01-01")

    b631_v1 = min(n_cash, max(0.0, l_star - vl))
    b50_v1 = n_cash - b631_v1
    exp_v1 = (sh50_m1 + buy_shares(b50_v1, 150.0)) * 150.0 + (sh631_m1 + buy_shares(b631_v1, 50.0)) * 50.0
    assert s_v1.value[-1] == pytest.approx(exp_v1)

    b631_v3 = min(0.5 * n_cash, max(0.0, l_star - vl))
    b50_v3 = n_cash - b631_v3
    exp_v3 = (sh50_m1 + buy_shares(b50_v3, 150.0)) * 150.0 + (sh631_m1 + buy_shares(b631_v3, 50.0)) * 50.0
    assert s_v3.value[-1] == pytest.approx(exp_v3)
    assert s_v1.exposures[-1] > s_v3.exposures[-1]


def test_lump_sum_v3_never_buys_00631l_after_month_one():
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-15", 90, 90), ("2020-02-03", 90, 90)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-15", 50, 50), ("2020-02-03", 50, 50)])
    # V3 lump-sum buys 00631L only in month 1; month 2 dividend buys 0050 only even though V_L dropped.
    sim = simulate_portfolio(f50, {"2020-01-15": 10.0}, {}, f631, {}, {}, "V3", 1.5,
                             start="2020-01-01", lump_sum=True)
    assert sim.trades == 3  # M1 buy 0050, M1 buy 00631L, M2 div buys 0050 only
    sh50_m1 = buy_shares(0.5 * C, 100)
    sh631_m1 = buy_shares(0.5 * C, 100)
    expected = (sh50_m1 + buy_shares(sh50_m1 * 10.0, 90)) * 90 + sh631_m1 * 50
    assert sim.value[-1] == pytest.approx(expected)


# ---------------------------------------------------------------- suspension & limits & sell-before-buy

def test_suspension_values_held_shares_at_last_close_without_zeroing_or_dropping():
    # 00631L suspended on 2020-01-03..01-06 while 0050 trades; resumes 2020-01-07 with 1-for-2 split.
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
    # Day 0: 0050 open NaN -> cash stays uninvested at C.
    assert sim.value[0] == pytest.approx(C)
    # Day 1: 0050 fills at open=100, close is NaN -> last_close_50 falls back to prior valid close (100), not 0!
    assert sim.value[1] == pytest.approx(buy_shares(C, 100) * 100)
    assert sim.value[2] == pytest.approx(buy_shares(C, 100) * 110)


def test_sell_before_buy_and_deferred_sell_defer_paired_buy():
    # Month 1 (E*=1.25): 0.75*C in 0050, 0.25*C in 00631L.
    # Month 1 end (2020-01-31): 00631L surges so V_L > L* + 0.1*W.
    # Month 2 Day 1 (2020-02-03): 00631L one-price limit-down -> sell deferred -> paired 0050 buy ALSO deferred.
    # Month 2 Day 2 (2020-02-04): 00631L fillable -> sells at 02-04 open using 02-03 close shares, buys 0050 same day.
    f50 = etf([
        ("2020-01-02", 100, 100), ("2020-01-31", 100, 100),
        ("2020-02-03", 100, 100), ("2020-02-04", 100, 100),
    ])
    f631 = etf([
        ("2020-01-02", 50, 50), ("2020-01-31", 200, 200),
        ("2020-02-03", 160, 160, 160, 160),  # -20% one-price lock down!
        ("2020-02-04", 150, 165, 148, 150),
    ])
    sim = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.25, start="2020-01-01")

    sh50 = buy_shares(0.75 * C, 100)
    sh631 = buy_shares(0.25 * C, 50)
    v50 = sh50 * 100
    vl = sh631 * 200
    w_plus = v50 + vl + C
    l_star = 0.25 * w_plus
    # Rebalance triggered on 2020-02-03: V1 puts buy_631 = 0, buy_50 = C, sell_631 = vl - l_star.
    sell_target = vl - l_star
    assert sell_target > 0

    # On 2020-02-03: 0050 buys with C; 00631L sell is deferred -> paired 0050 buy has NOT happened yet.
    sh50_after_c = sh50 + buy_shares(C, 100)
    assert sim.value[2] == pytest.approx(sh50_after_c * 100 + sh631 * 160)
    assert sim.deferred_contributions == 1

    # On 2020-02-04: deferred sell recomputes shares from 02-03 close (160), capped at sh631.
    sell_sh = min(sh631, sell_target / 160.0)
    net_proceeds = sell_sh * 150.0 * (1.0 - SELL_COST)
    sh631_end = sh631 - sell_sh
    sh50_end = sh50_after_c + buy_shares(net_proceeds, 100)
    assert sim.value[3] == pytest.approx(sh50_end * 100 + sh631_end * 150)
    assert sim.total_taxes == pytest.approx(sell_sh * 150.0 * ETF_SELL_TAX)


def test_v2_sells_0050_to_buy_00631l_when_below_lower_band():
    # Month 1 (E*=1.5): 0.5*C each. 0050 rises 10x to 1,000 while 00631L drops to 10 on 01-31
    # so V_L + N is still well below L* - 0.1*W.
    f50 = etf([("2020-01-02", 100, 100), ("2020-01-31", 1000, 1000), ("2020-02-03", 1000, 1000)])
    f631 = etf([("2020-01-02", 100, 100), ("2020-01-31", 10, 10), ("2020-02-03", 10, 10)])
    s_v1 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V1", 1.5, start="2020-01-01")
    s_v2 = simulate_portfolio(f50, {}, {}, f631, {}, {}, "V2", 1.5, start="2020-01-01")
    # V2 sells 0050 and buys more 00631L -> higher 00631L exposure and higher taxes paid.
    assert s_v2.total_taxes > 0
    assert s_v1.total_taxes == 0
    assert s_v2.exposures[-1] > s_v1.exposures[-1]
    assert s_v2.exposures[-1] == pytest.approx(1.5, abs=0.01)


def test_limit_pct_switches_7_10_and_14_20_on_2015_06_01():
    assert limit_pct("2015-05-29", leveraged=False) == 7.0
    assert limit_pct("2015-06-01", leveraged=False) == 10.0
    assert limit_pct("2015-05-29", leveraged=True) == 14.0
    assert limit_pct("2015-06-01", leveraged=True) == 20.0

    # +13.8% one-price move on 00631L locks before 2015-06-01 (>13.5%), fills on/after 2015-06-01 (<19.5%).
    assert fillable_bar(113.8, 113.8, 113.8, 113.8, 100.0, "2015-05-29", "buy", leveraged=True) is False
    assert fillable_bar(113.8, 113.8, 113.8, 113.8, 100.0, "2015-06-01", "buy", leveraged=True) is True
    assert fillable_bar(119.8, 119.8, 119.8, 119.8, 100.0, "2015-06-01", "buy", leveraged=True) is False
    assert fillable_bar(86.2, 86.2, 86.2, 86.2, 100.0, "2015-05-29", "sell", leveraged=True) is False
    assert fillable_bar(86.2, 86.2, 86.2, 86.2, 100.0, "2015-06-01", "sell", leveraged=True) is True


# ---------------------------------------------------------------- stress test & recovery & verdicts

def test_stress_drift_sign_and_synthetic_close_execution():
    # 2015-01-06: 2*r_tri = +2%, r_l = +2.5% -> d = +0.5%
    taiex_15 = pd.DataFrame({"date": ["2015-01-05", "2015-01-06"], "return_index": [100.0, 101.0]})
    e631_15 = pd.DataFrame({"date": ["2015-01-05", "2015-01-06"], "close": [100.0, 102.5]})
    # 2024-01-03: 2*r_tri = +2%, r_l = +1.0% -> d = -1.0%; 2026-03-31 excluded split day.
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
    # 2024-01-02 (0), 2024-01-03 (-0.010), 2026-03-30 (0); 2026-03-31 excluded.
    assert drifts["2024_2026"] == pytest.approx(-0.010 / 3.0)

    syn_pos = build_synthetic_631(taiex_15, 0.005, start="2015-01-05", end="2015-01-06")
    syn_neg = build_synthetic_631(taiex_15, -0.010, start="2015-01-05", end="2015-01-06")
    assert syn_pos["open"].isna().all()
    assert syn_pos["close"].iloc[1] == pytest.approx(100.0 * (1.0 + 0.02 + 0.005))
    assert syn_neg["close"].iloc[1] == pytest.approx(100.0 * (1.0 + 0.02 - 0.010))

    # Synthetic simulation fills at day t close even when open is NaN.
    f50 = etf([("2015-01-05", 10, 10), ("2015-01-06", 10, 11)])
    sim = simulate_portfolio(f50, {}, {}, syn_pos, {}, {}, "V1", 1.5,
                             start="2015-01-05", end="2015-01-06", fill_price="close", check_limits=False)
    assert sim.trades == 2
    assert sim.value[0] == pytest.approx(buy_shares(0.5 * C, 10) * 10 + buy_shares(0.5 * C, 100) * 100)


def test_recovery_days_distinguishes_recovered_and_unrecovered():
    assert mdd_recovery_days([100, 120, 60, 120, 118]) == 2  # late tiny pullback doesn't erase recovery!
    assert mdd_recovery_days([100, 120, 60, 119]) is None
    assert mdd_recovery_days([100, 110, 120]) == 0

    assert longest_recovery_days([100, 120, 60, 120, 118]) == (2, True)
    assert longest_recovery_days([100, 120, 60, 119]) == (2, False)
    assert longest_recovery_days([100, 110, 120]) == (0, True)


def test_worst_12m_return_handles_leap_year():
    dates = ["2019-02-28", "2020-02-29", "2021-02-28"]
    idx = np.array([1.0, 0.8, 0.9])
    assert worst_12m_return(dates, idx) == pytest.approx(-0.2)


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
    # V2 unrecovered while V3 recovered -> recovery_adverse True.
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=400), _em(mdd=-0.60, mdd_rec=None), 1.5, "zero", 0.0).adverse is True
    # Both unrecovered -> compare MDD only.
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=None), _em(mdd=-0.61, mdd_rec=None), 1.5, "zero", 0.0).adverse is False
    assert stress_group_adverse(_em(mdd=-0.60, mdd_rec=None), _em(mdd=-0.62, mdd_rec=None), 1.5, "zero", 0.0).adverse is True
    # Recovery diff >= 250 trading days.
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

    # Main favors averaging (V2 +0.6pp, MDD diff <= 2pp), 0/6 stress adverse -> support_averaging.
    main_avg = {
        (1.25, "V2"): _em(twr=0.226, mdd=-0.41), (1.25, "V3"): _em(twr=0.220, mdd=-0.40),
        (1.5, "V2"): _em(twr=0.256, mdd=-0.45), (1.5, "V3"): _em(twr=0.250, mdd=-0.44),
    }
    assert evaluate_d2(main_avg, stress_ok, drifts).outcome == "support_averaging"

    # Even 1/6 stress adverse blocks support_averaging -> inconclusive.
    stress_one_bad = dict(stress_ok)
    stress_one_bad[(1.5, "2024_2026", "V2")] = _em(mdd=-0.68, mdd_rec=800)
    assert evaluate_d2(main_avg, stress_one_bad, drifts).outcome == "inconclusive"

    # All 6 stress adverse -> support_no_averaging (even if main is neutral).
    stress_all_bad = {
        (t, dk, v): _em(mdd=(-0.68 if v == "V2" else -0.65), mdd_rec=800)
        for t in (1.25, 1.5) for dk in drifts for v in ("V2", "V3")
    }
    assert evaluate_d2(main_neutral, stress_all_bad, drifts).outcome == "support_no_averaging"


# ---------------------------------------------------------------- fetch_history strict ETF check

def test_fetch_history_strict_etf_rejects_missing_split_and_accepts_valid_split():
    fh = _load_fetch_history()
    px = [
        {"date": "2026-03-24", "close": 443.15},
        {"date": "2026-03-31", "close": 19.26},
    ]
    with pytest.raises(RuntimeError, match="without action"):
        fh.total_return_index(px, [], [], limit_before=14.0, limit_after=20.0, strict=True)

    # Pre-2015-06-01 uses 14% limit: 16% unadjusted break must fail strict check.
    px_early = [{"date": "2015-05-04", "close": 20.0}, {"date": "2015-05-05", "close": 23.2}]
    with pytest.raises(RuntimeError, match="exceeds 14.0%"):
        fh.total_return_index(px_early, [], [], limit_before=14.0, limit_after=20.0, strict=True)

    # With 1-for-22 split, 2026-03-31 move is ~ -4.37% -> continuous TRI.
    split = [{"date": "2026-03-31", "PostReductionReferencePrice": 20.14, "ClosingPriceonTheLastTradingDay": 443.15}]
    tri, _ = fh.total_return_index(px, [], split, limit_before=14.0, limit_after=20.0, strict=True)
    assert tri["2026-03-31"] / tri["2026-03-24"] == pytest.approx(19.26 / 20.14)
