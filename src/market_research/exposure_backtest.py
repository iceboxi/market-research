"""Pre-registered backtest of 0050 + 00631L exposure cap and averaging-down rules (#228). Not advice.

Invariant: monthly order amounts use t-1 closes only (dividends and cash contribution do not
count as exposure-1 assets in L*), sells execute before paired buys on the same session, and
suspended or limit-locked bars defer orders instead of filling at zero or going negative cash.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from market_research.rule_backtest import BUY_FEE, LIMIT_10PCT_FROM, max_drawdown, twr_index, xirr

SELL_FEE = BUY_FEE
ETF_SELL_TAX = 0.001
TARGETS = (1.25, 1.5)
BAND = 0.1
CONTRIBUTION = 10_000.0
MAIN_START = "2014-11-01"
STRESS_START = "2005-01-01"
STRESS_END = "2014-10-31"
DRIFT_EXCLUDED_DATES = frozenset({"2025-06-18", "2026-03-31"})

MIN_D1_MDD_GAIN = 0.02
D2_MDD_DIFF = 0.02
D2_CAGR_DIFF = 0.005
D2_RECOVERY_DIFF_DAYS = 250

VARIANTS = ("B0", "B1", "V1", "V2", "V3")
VARIANT_LABELS = {
    "B0": "B0 單純 0050 定期定額",
    "B1": "B1 同曝險無上限",
    "V1": "V1 上限・新資金優先（主版）",
    "V2": "V2 雙向再平衡（完全攤平）",
    "V3": "V3 不攤平",
}


def limit_pct(day: str, leveraged: bool = False) -> float:
    base = 10.0 if day >= LIMIT_10PCT_FROM else 7.0
    return 2.0 * base if leveraged else base


def fillable_bar(
    open_: float,
    high: float,
    low: float,
    close: float,
    prev_close_adjusted: float,
    day: str,
    side: str = "buy",
    leveraged: bool = False,
    check_limits: bool = True,
    fill_price: str = "open",
) -> bool:
    """False without a valid fill price, or on a one-price lock against the order side."""
    px = open_ if fill_price == "open" else close
    if not (np.isfinite(px) and px > 0):
        return False
    if check_limits and fill_price == "open":
        one_price = open_ == high == low == close
        if one_price and np.isfinite(prev_close_adjusted) and prev_close_adjusted > 0:
            change = close / prev_close_adjusted - 1.0
            threshold = (limit_pct(day, leveraged) - 0.5) / 100.0
            return change < threshold if side == "buy" else change > -threshold
    return True


@dataclass
class PortfolioSimulation:
    dates: list[str] = field(default_factory=list)
    value: list[float] = field(default_factory=list)
    exposures: list[float] = field(default_factory=list)
    planned_exposures_non_deferred: list[float] = field(default_factory=list)
    flows: list[tuple[str, float]] = field(default_factory=list)
    session_flows: list[float] = field(default_factory=list)
    trades: int = 0
    total_fees: float = 0.0
    total_taxes: float = 0.0
    months: int = 0
    deferred_contributions: int = 0


def _index_bars(frame: pd.DataFrame, end: str | None) -> dict[str, tuple[float, float, float, float]]:
    if end is not None:
        frame = frame[frame["date"] <= end]
    bars: dict[str, tuple[float, float, float, float]] = {}
    for d, o, h, l, c in frame[["date", "open", "high", "low", "close"]].itertuples(index=False):
        bars[str(d)] = (float(o), float(h), float(l), float(c))
    return bars


def _last_close_before(frame: pd.DataFrame, start: str) -> float:
    prior = frame[(frame["date"] < start) & frame["close"].notna() & (frame["close"] > 0)]
    if prior.empty:
        return math.nan
    return float(prior["close"].iloc[-1])


def _apply_actions(
    day: str,
    last_bar: str | None,
    action_days: list[str],
    cash_dividends: dict[str, float],
    split_ratios: dict[str, float],
    shares: float,
    last_close: float,
) -> tuple[float, float, float]:
    after = 0 if last_bar is None else bisect_right(action_days, last_bar)
    dividend, ratio = 0.0, 1.0
    for a in action_days[after:bisect_right(action_days, day)]:
        dividend += ratio * cash_dividends.get(a, 0.0)
        ratio *= split_ratios.get(a, 1.0)
    div_received = shares * dividend
    new_shares = shares * ratio
    prev_adj = (last_close - dividend) / ratio if np.isfinite(last_close) else math.nan
    return new_shares, div_received, prev_adj


def _execute_sell(
    pending_sell: float,
    shares: float,
    bar: tuple[float, float, float, float] | None,
    prev_adj: float,
    day: str,
    leveraged: bool,
    check_limits: bool,
    fill_price: str,
    sim: PortfolioSimulation,
) -> tuple[float, float, float]:
    if pending_sell <= 0 or shares <= 0:
        return 0.0, shares, 0.0
    if (
        bar is None
        or not (np.isfinite(prev_adj) and prev_adj > 0)
        or not fillable_bar(*bar, prev_adj, day, "sell", leveraged, check_limits, fill_price)
    ):
        return pending_sell, shares, 0.0
    sell_shares = min(shares, pending_sell / prev_adj)
    exec_px = bar[0] if fill_price == "open" else bar[3]
    gross = sell_shares * exec_px
    fee = gross * SELL_FEE
    tax = gross * ETF_SELL_TAX
    sim.total_fees += fee
    sim.total_taxes += tax
    sim.trades += 1
    return 0.0, shares - sell_shares, gross - fee - tax


def _execute_buy(
    pending_buy: float,
    shares: float,
    bar: tuple[float, float, float, float] | None,
    prev_adj: float,
    day: str,
    leveraged: bool,
    check_limits: bool,
    fill_price: str,
    sim: PortfolioSimulation,
) -> tuple[float, float]:
    if pending_buy <= 0 or bar is None:
        return pending_buy, shares
    if not fillable_bar(*bar, prev_adj, day, "buy", leveraged, check_limits, fill_price):
        return pending_buy, shares
    exec_px = bar[0] if fill_price == "open" else bar[3]
    cost = pending_buy / (1.0 + BUY_FEE)
    sim.total_fees += pending_buy - cost
    sim.trades += 1
    return 0.0, shares + cost / exec_px


def _decide_orders(
    variant: str,
    target_exposure: float,
    is_first_month: bool,
    lump_sum: bool,
    n_cash: float,
    v_l: float,
    w_plus: float,
) -> tuple[float, float, float, float]:
    """Return (buy_50, buy_631, sell_50, sell_631) in currency units from t-1 closes."""
    if is_first_month:
        if variant == "B0":
            return n_cash, 0.0, 0.0, 0.0
        buy_631 = (target_exposure - 1.0) * n_cash
        return (2.0 - target_exposure) * n_cash, buy_631, 0.0, 0.0

    if variant == "B0":
        return n_cash, 0.0, 0.0, 0.0
    if variant == "B1":
        buy_631 = (target_exposure - 1.0) * n_cash
        return n_cash - buy_631, buy_631, 0.0, 0.0

    l_star = (target_exposure - 1.0) * w_plus
    upper = l_star + BAND * w_plus
    lower = l_star - BAND * w_plus

    if variant in ("V1", "V2"):
        buy_631 = min(n_cash, max(0.0, l_star - v_l))
        buy_50 = n_cash - buy_631
        v_l_after = v_l + buy_631
        sell_631 = (v_l_after - l_star) if v_l_after > upper else 0.0
        sell_50 = (l_star - v_l_after) if (variant == "V2" and v_l_after < lower) else 0.0
        return buy_50, buy_631, sell_50, sell_631

    # V3: no averaging down; in lump-sum appendix, only reduce above the upper band.
    if lump_sum:
        buy_631 = 0.0
    else:
        buy_631 = min((target_exposure - 1.0) * n_cash, max(0.0, l_star - v_l))
    buy_50 = n_cash - buy_631
    v_l_after = v_l + buy_631
    sell_631 = (v_l_after - l_star) if v_l_after > upper else 0.0
    return buy_50, buy_631, 0.0, sell_631


def simulate_portfolio(
    etf_0050: pd.DataFrame,
    cash_50: dict[str, float],
    splits_50: dict[str, float],
    etf_631: pd.DataFrame,
    cash_631: dict[str, float],
    splits_631: dict[str, float],
    variant: str,
    target_exposure: float,
    contribution: float = CONTRIBUTION,
    start: str = MAIN_START,
    end: str | None = None,
    lump_sum: bool = False,
    fill_price: str = "open",
    check_limits: bool = True,
    calendar: list[str] | None = None,
) -> PortfolioSimulation:
    """Simulate 0050 + 00631L portfolio over [start, end] using t-1 close order sizing."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant}")
    if fill_price not in ("open", "close"):
        raise ValueError(f"unknown fill_price {fill_price}")

    bars_50 = _index_bars(etf_0050, end)
    bars_631 = _index_bars(etf_631, end)
    if calendar is not None:
        end_bound = end or max(calendar)
        dates = [d for d in calendar if start <= d <= end_bound]
    else:
        all_days = sorted(set(bars_50) | set(bars_631))
        end_bound = end or (all_days[-1] if all_days else start)
        dates = [d for d in all_days if start <= d <= end_bound]

    action_days_50 = sorted(d for d in (set(cash_50) | set(splits_50)) if d >= start)
    action_days_631 = sorted(d for d in (set(cash_631) | set(splits_631)) if d >= start)
    last_close_50 = _last_close_before(etf_0050, start)
    last_close_631 = _last_close_before(etf_631, start)
    last_bar_50: str | None = None
    last_bar_631: str | None = None

    sim = PortfolioSimulation()
    shares_50 = shares_631 = 0.0
    div_cash = 0.0
    pending_buy_50 = pending_buy_631 = 0.0
    pending_sell_50 = pending_sell_631 = 0.0
    current_month: str | None = None

    for day in dates:
        bar_50 = bars_50.get(day)
        bar_631 = bars_631.get(day)

        if bar_50 is not None:
            shares_50, div_50, prev_adj_50 = _apply_actions(
                day, last_bar_50, action_days_50, cash_50, splits_50, shares_50, last_close_50
            )
            div_cash += div_50
            last_bar_50 = day
            if np.isfinite(prev_adj_50) and prev_adj_50 > 0:
                last_close_50 = prev_adj_50
        else:
            prev_adj_50 = last_close_50

        if bar_631 is not None:
            shares_631, div_631, prev_adj_631 = _apply_actions(
                day, last_bar_631, action_days_631, cash_631, splits_631, shares_631, last_close_631
            )
            div_cash += div_631
            last_bar_631 = day
            if np.isfinite(prev_adj_631) and prev_adj_631 > 0:
                last_close_631 = prev_adj_631
        else:
            prev_adj_631 = last_close_631

        flow = 0.0
        is_contribution_day = False
        planned_exposure = math.nan
        if day[:7] != current_month:
            current_month = day[:7]
            is_first_month = sim.months == 0
            sim.months += 1
            if not lump_sum or is_first_month:
                flow = contribution
                sim.flows.append((day, contribution))

            # #234: a buy still unfilled from last month keeps its order and is cash in W+, not new
            # money N; an unfilled 00631L order also counts toward V_L.
            carried_50, carried_631 = pending_buy_50, pending_buy_631
            new_money = div_cash + flow
            div_cash = 0.0
            pending_sell_50 = pending_sell_631 = 0.0

            v_50 = shares_50 * prev_adj_50 if (shares_50 > 0 and np.isfinite(prev_adj_50)) else 0.0
            held_l = shares_631 * prev_adj_631 if (shares_631 > 0 and np.isfinite(prev_adj_631)) else 0.0
            v_l = held_l + carried_631
            w_plus = v_50 + held_l + carried_50 + carried_631 + new_money

            b50, b631, s50, s631 = _decide_orders(
                variant, target_exposure, is_first_month, lump_sum, new_money, v_l, w_plus
            )
            pending_buy_50, pending_buy_631 = carried_50 + b50, carried_631 + b631
            pending_sell_50, pending_sell_631 = s50, s631
            if w_plus > 0:
                planned_exposure = 1.0 + (v_l + b631 - s631 + s50) / w_plus
            is_contribution_day = True

        # Sells execute before buys on the same session so proceeds fund the paired buy.
        pending_sell_631, shares_631, net_from_631 = _execute_sell(
            pending_sell_631, shares_631, bar_631, prev_adj_631, day, True, check_limits, fill_price, sim
        )
        pending_buy_50 += net_from_631

        pending_sell_50, shares_50, net_from_50 = _execute_sell(
            pending_sell_50, shares_50, bar_50, prev_adj_50, day, False, check_limits, fill_price, sim
        )
        pending_buy_631 += net_from_50

        pending_buy_50, shares_50 = _execute_buy(
            pending_buy_50, shares_50, bar_50, prev_adj_50, day, False, check_limits, fill_price, sim
        )
        pending_buy_631, shares_631 = _execute_buy(
            pending_buy_631, shares_631, bar_631, prev_adj_631, day, True, check_limits, fill_price, sim
        )

        if is_contribution_day and np.isfinite(planned_exposure):
            if pending_sell_50 == pending_sell_631 == pending_buy_50 == pending_buy_631 == 0.0:
                sim.planned_exposures_non_deferred.append(planned_exposure)
            else:
                sim.deferred_contributions += 1

        if bar_50 is not None and np.isfinite(bar_50[3]) and bar_50[3] > 0:
            last_close_50 = bar_50[3]
        if bar_631 is not None and np.isfinite(bar_631[3]) and bar_631[3] > 0:
            last_close_631 = bar_631[3]

        held_50 = shares_50 * last_close_50 if (shares_50 > 0 and np.isfinite(last_close_50)) else 0.0
        held_631 = shares_631 * last_close_631 if (shares_631 > 0 and np.isfinite(last_close_631)) else 0.0
        cash = div_cash + pending_buy_50 + pending_buy_631
        if cash < -1e-9:
            raise AssertionError(f"negative cash {cash} on {day}")
        val = held_50 + held_631 + cash
        exp = (held_50 + 2.0 * held_631) / val if val > 0 else 0.0

        sim.dates.append(day)
        sim.value.append(val)
        sim.exposures.append(exp)
        sim.session_flows.append(flow)

    return sim


# ---------------------------------------------------------------- stress test & metrics

def compute_stress_drifts(
    taiex: pd.DataFrame, etf_631: pd.DataFrame, split_ratios_631: dict[str, float]
) -> dict[str, float]:
    """Compute daily mean excess drift d = r_L - 2 * r_TAIEX_TR for stress calibration."""
    merged = pd.merge(
        taiex[["date", "return_index"]],
        etf_631[["date", "close"]],
        on="date",
        how="inner",
    ).sort_values("date")
    merged = merged[
        merged["return_index"].notna()
        & (merged["return_index"] > 0)
        & merged["close"].notna()
        & (merged["close"] > 0)
    ].reset_index(drop=True)

    sorted_splits = sorted(split_ratios_631.items())
    adj_closes = []
    for d, c in zip(merged["date"], merged["close"]):
        factor = 1.0
        for sd, ratio in sorted_splits:
            if d >= sd:
                factor *= ratio
        adj_closes.append(float(c) * factor)

    merged["adj_close"] = adj_closes
    merged["r_tri"] = merged["return_index"].pct_change()
    merged["r_l"] = merged["adj_close"].pct_change()
    merged["diff"] = merged["r_l"] - 2.0 * merged["r_tri"]

    valid = merged[merged["diff"].notna() & ~merged["date"].isin(DRIFT_EXCLUDED_DATES)]
    d_15_23 = float(valid[(valid["date"] >= "2015-01-01") & (valid["date"] <= "2023-12-31")]["diff"].mean())
    d_24_26 = float(valid[(valid["date"] >= "2024-01-01") & (valid["date"] <= "2026-12-31")]["diff"].mean())
    return {"zero": 0.0, "2015_2023": d_15_23, "2024_2026": d_24_26}


def build_synthetic_631(
    taiex: pd.DataFrame, d: float, start: str = STRESS_START, end: str = STRESS_END
) -> pd.DataFrame:
    """Synthetic 00631L series in [start, end] with r_t = 2 * r_TAIEX_TR + d and close-only fill."""
    sub = taiex[(taiex["date"] >= start) & (taiex["date"] <= end) & taiex["return_index"].notna()].copy()
    sub = sub.sort_values("date").reset_index(drop=True)
    if sub.empty:
        raise ValueError(f"no TAIEX return_index rows in [{start}, {end}]")

    tri = sub["return_index"].to_numpy(dtype=float)
    prices = np.empty(len(tri), dtype=float)
    prices[0] = 100.0
    for t in range(1, len(tri)):
        r_tri = tri[t] / tri[t - 1] - 1.0
        step = 1.0 + 2.0 * r_tri + d
        if step <= 0:
            raise ValueError(f"synthetic price hit zero/negative on {sub['date'].iloc[t]}: step={step}")
        prices[t] = prices[t - 1] * step

    return pd.DataFrame({
        "date": sub["date"],
        "open": np.nan,
        "high": np.nan,
        "low": np.nan,
        "close": prices,
    })


def _one_year_earlier(day_iso: str) -> str:
    d = date.fromisoformat(day_iso)
    try:
        return d.replace(year=d.year - 1).isoformat()
    except ValueError:
        return d.replace(year=d.year - 1, day=28).isoformat()


def worst_12m_return(dates: list[str], index: np.ndarray) -> float:
    worst = math.inf
    for t, day in enumerate(dates):
        s = bisect_right(dates, _one_year_earlier(day)) - 1
        if s >= 0 and index[s] > 0:
            worst = min(worst, float(index[t] / index[s] - 1.0))
    return worst if math.isfinite(worst) else math.nan


def mdd_recovery_days(index) -> int | None:
    """Trading days from the MDD peak to first recovery >= peak, or None if unrecovered."""
    arr = np.asarray(index, dtype=float)
    if len(arr) == 0:
        return 0
    peaks = np.maximum.accumulate(arr)
    dd = arr / peaks - 1.0
    if dd.min() >= 0:
        return 0
    trough = int(np.argmin(dd))
    peak_val = peaks[trough]
    peak_idx = max(i for i in range(trough + 1) if arr[i] == peak_val)
    for i in range(trough + 1, len(arr)):
        if arr[i] >= peak_val:
            return i - peak_idx
    return None


def longest_recovery_days(index) -> tuple[int, bool]:
    """Longest drawdown recovery in trading days and whether that episode has recovered."""
    arr = np.asarray(index, dtype=float)
    if len(arr) == 0:
        return 0, True
    peak_val = arr[0]
    peak_idx = 0
    in_drawdown = False
    max_closed = 0
    for i in range(1, len(arr)):
        if arr[i] >= peak_val:
            if in_drawdown:
                max_closed = max(max_closed, i - peak_idx)
                in_drawdown = False
            peak_val = arr[i]
            peak_idx = i
        else:
            in_drawdown = True
    if in_drawdown:
        ongoing = (len(arr) - 1) - peak_idx
        if ongoing >= max_closed:
            return ongoing, False
    return max_closed, True


@dataclass(frozen=True)
class ExposureMetrics:
    twr_cagr: float
    mdd: float
    reward_to_drawdown: float
    xirr: float
    worst_12m: float
    max_recovery_days: int
    max_recovery_recovered: bool
    mdd_recovery_days: int | None
    exposure_mean: float
    exposure_max: float
    exposure_min: float
    max_planned_exposure: float
    trades: int
    total_fees: float
    total_taxes: float
    total_costs: float


def compute_metrics(sim: PortfolioSimulation) -> ExposureMetrics:
    index = twr_index(sim)
    days = (date.fromisoformat(sim.dates[-1]) - date.fromisoformat(sim.dates[0])).days
    cagr = float(index[-1] ** (365.0 / days) - 1.0)
    mdd = max_drawdown(index)
    r_to_dd = cagr / abs(mdd) if mdd else math.inf
    exp_arr = np.asarray(sim.exposures, dtype=float)
    max_rec_days, max_rec_ok = longest_recovery_days(index)
    planned_max = max(sim.planned_exposures_non_deferred) if sim.planned_exposures_non_deferred else math.nan
    return ExposureMetrics(
        twr_cagr=cagr,
        mdd=mdd,
        reward_to_drawdown=r_to_dd,
        xirr=xirr([(d, -a) for d, a in sim.flows] + [(sim.dates[-1], sim.value[-1])]),
        worst_12m=worst_12m_return(sim.dates, index),
        max_recovery_days=max_rec_days,
        max_recovery_recovered=max_rec_ok,
        mdd_recovery_days=mdd_recovery_days(index),
        exposure_mean=float(exp_arr.mean()),
        exposure_max=float(exp_arr.max()),
        exposure_min=float(exp_arr.min()),
        max_planned_exposure=planned_max,
        trades=sim.trades,
        total_fees=sim.total_fees,
        total_taxes=sim.total_taxes,
        total_costs=sim.total_fees + sim.total_taxes,
    )


# ---------------------------------------------------------------- pre-registered verdicts

@dataclass(frozen=True)
class D1CellVerdict:
    target: float
    c1_ratio: bool
    c2_mdd: bool
    c3_cap: bool
    passed: bool


@dataclass(frozen=True)
class D1Verdict:
    cells: dict[float, D1CellVerdict]
    passed: bool
    label: str


@dataclass(frozen=True)
class StressGroupVerdict:
    target: float
    drift_key: str
    drift: float
    mdd_adverse: bool
    recovery_adverse: bool
    adverse: bool


@dataclass(frozen=True)
class D2Verdict:
    groups: list[StressGroupVerdict]
    main_no_avg: bool
    main_avg: bool
    stress_all_adverse: bool
    stress_any_adverse: bool
    supports_no_averaging: bool
    supports_averaging: bool
    outcome: str
    label: str


def d1_cell_passes(v1: ExposureMetrics, b1: ExposureMetrics, target: float) -> D1CellVerdict:
    c1 = v1.reward_to_drawdown >= b1.reward_to_drawdown - 1e-12
    c2 = v1.mdd - b1.mdd >= MIN_D1_MDD_GAIN - 1e-12
    c3 = (v1.max_planned_exposure <= target + BAND + 1e-9) and (v1.exposure_max < b1.exposure_max)
    return D1CellVerdict(target=target, c1_ratio=c1, c2_mdd=c2, c3_cap=c3, passed=c1 and c2 and c3)


def evaluate_d1(main_results: dict[tuple[float, str], ExposureMetrics]) -> D1Verdict:
    cells = {t: d1_cell_passes(main_results[(t, "V1")], main_results[(t, "B1")], t) for t in TARGETS}
    passed = all(c.passed for c in cells.values())
    label = "2014–2026 實盤通過，深空頭只有合成壓力測試" if passed else "不通過"
    return D1Verdict(cells=cells, passed=passed, label=label)


def stress_group_adverse(
    v3: ExposureMetrics, v2: ExposureMetrics, target: float, drift_key: str, drift: float
) -> StressGroupVerdict:
    mdd_adv = (v3.mdd - v2.mdd) >= D2_MDD_DIFF - 1e-12
    if v2.mdd_recovery_days is None and v3.mdd_recovery_days is not None:
        rec_adv = True
    elif v2.mdd_recovery_days is None or v3.mdd_recovery_days is None:
        rec_adv = False
    else:
        rec_adv = (v2.mdd_recovery_days - v3.mdd_recovery_days) >= D2_RECOVERY_DIFF_DAYS
    return StressGroupVerdict(
        target=target,
        drift_key=drift_key,
        drift=drift,
        mdd_adverse=mdd_adv,
        recovery_adverse=rec_adv,
        adverse=mdd_adv or rec_adv,
    )


def evaluate_d2(
    main_results: dict[tuple[float, str], ExposureMetrics],
    stress_results: dict[tuple[float, str, str], ExposureMetrics],
    drifts: dict[str, float],
) -> D2Verdict:
    groups = [
        stress_group_adverse(
            stress_results[(t, dk, "V3")], stress_results[(t, dk, "V2")], t, dk, drifts[dk]
        )
        for t in TARGETS
        for dk in ("zero", "2015_2023", "2024_2026")
    ]
    stress_all_adverse = all(g.adverse for g in groups)
    stress_any_adverse = any(g.adverse for g in groups)

    main_no_avg = all(
        (main_results[(t, "V3")].mdd - main_results[(t, "V2")].mdd >= D2_MDD_DIFF - 1e-12)
        and (main_results[(t, "V3")].twr_cagr >= main_results[(t, "V2")].twr_cagr - D2_CAGR_DIFF - 1e-12)
        for t in TARGETS
    )
    main_avg = all(
        (main_results[(t, "V2")].twr_cagr - main_results[(t, "V3")].twr_cagr >= D2_CAGR_DIFF - 1e-12)
        and (main_results[(t, "V3")].mdd - main_results[(t, "V2")].mdd <= D2_MDD_DIFF + 1e-12)
        for t in TARGETS
    )
    supports_no_averaging = main_no_avg or stress_all_adverse
    supports_averaging = main_avg and not stress_any_adverse

    if supports_no_averaging and not supports_averaging:
        outcome, label = "support_no_averaging", "支持「不攤平」"
    elif supports_averaging and not supports_no_averaging:
        outcome, label = "support_averaging", "支持「攤平」"
    else:
        outcome, label = "inconclusive", "不確定（取捨由使用者決定）"

    return D2Verdict(
        groups=groups,
        main_no_avg=main_no_avg,
        main_avg=main_avg,
        stress_all_adverse=stress_all_adverse,
        stress_any_adverse=stress_any_adverse,
        supports_no_averaging=supports_no_averaging,
        supports_averaging=supports_averaging,
        outcome=outcome,
        label=label,
    )


# ---------------------------------------------------------------- knowledge/data runner

@dataclass(frozen=True)
class ExposureInputs:
    taiex: pd.DataFrame
    etf_0050: pd.DataFrame
    cash_50: dict[str, float]
    splits_50: dict[str, float]
    etf_631: pd.DataFrame
    cash_631: dict[str, float]
    splits_631: dict[str, float]
    drifts: dict[str, float]


def _load_actions(path: Path) -> tuple[dict[str, float], dict[str, float]]:
    df = pd.read_csv(path, dtype={"date": str})
    cash = {d: float(v) for d, v in zip(df["date"], df["cash_dividend"]) if pd.notna(v)}
    splits = {d: float(v) for d, v in zip(df["date"], df["split_ratio"]) if pd.notna(v)}
    return cash, splits


def load_inputs(data_dir: Path) -> ExposureInputs:
    taiex = pd.read_csv(data_dir / "market" / "taiex_daily.csv", dtype={"date": str})
    etf_0050 = pd.read_csv(data_dir / "etfs" / "0050_daily.csv", dtype={"date": str})
    cash_50, splits_50 = _load_actions(data_dir / "etfs" / "0050_actions.csv")
    etf_631 = pd.read_csv(data_dir / "etfs" / "00631L_daily.csv", dtype={"date": str})
    cash_631, splits_631 = _load_actions(data_dir / "etfs" / "00631L_actions.csv")
    drifts = compute_stress_drifts(taiex, etf_631, splits_631)
    return ExposureInputs(taiex, etf_0050, cash_50, splits_50, etf_631, cash_631, splits_631, drifts)


def run_all(inputs: ExposureInputs) -> dict:
    end = str(inputs.etf_631["date"].max())
    main_cal = list(inputs.taiex[(inputs.taiex["date"] >= MAIN_START) & (inputs.taiex["date"] <= end)]["date"])
    stress_cal = list(
        inputs.taiex[(inputs.taiex["date"] >= STRESS_START) & (inputs.taiex["date"] <= STRESS_END)]["date"]
    )

    main_sims: dict[tuple[float, str], PortfolioSimulation] = {}
    main_results: dict[tuple[float, str], ExposureMetrics] = {}
    main_lump: dict[tuple[float, str], ExposureMetrics] = {}
    for target in TARGETS:
        for variant in VARIANTS:
            sim = simulate_portfolio(
                inputs.etf_0050, inputs.cash_50, inputs.splits_50,
                inputs.etf_631, inputs.cash_631, inputs.splits_631,
                variant, target, start=MAIN_START, end=end, calendar=main_cal,
            )
            main_sims[(target, variant)] = sim
            main_results[(target, variant)] = compute_metrics(sim)
        for variant in ("B1", "V2", "V3"):
            sim = simulate_portfolio(
                inputs.etf_0050, inputs.cash_50, inputs.splits_50,
                inputs.etf_631, inputs.cash_631, inputs.splits_631,
                variant, target, start=MAIN_START, end=end, lump_sum=True, calendar=main_cal,
            )
            main_lump[(target, variant)] = compute_metrics(sim)

    stress_results: dict[tuple[float, str, str], ExposureMetrics] = {}
    stress_lump: dict[tuple[float, str, str], ExposureMetrics] = {}
    for drift_key, d in inputs.drifts.items():
        syn_631 = build_synthetic_631(inputs.taiex, d, STRESS_START, STRESS_END)
        for target in TARGETS:
            for variant in VARIANTS:
                sim = simulate_portfolio(
                    inputs.etf_0050, inputs.cash_50, inputs.splits_50,
                    syn_631, {}, {},
                    variant, target, start=STRESS_START, end=STRESS_END,
                    fill_price="close", check_limits=False, calendar=stress_cal,
                )
                stress_results[(target, drift_key, variant)] = compute_metrics(sim)
            for variant in ("B1", "V2", "V3"):
                sim = simulate_portfolio(
                    inputs.etf_0050, inputs.cash_50, inputs.splits_50,
                    syn_631, {}, {},
                    variant, target, start=STRESS_START, end=STRESS_END,
                    lump_sum=True, fill_price="close", check_limits=False, calendar=stress_cal,
                )
                stress_lump[(target, drift_key, variant)] = compute_metrics(sim)

    d1 = evaluate_d1(main_results)
    d2 = evaluate_d2(main_results, stress_results, inputs.drifts)
    return {
        "end": end,
        "main_sims": main_sims,
        "main_results": main_results,
        "main_lump": main_lump,
        "stress_results": stress_results,
        "stress_lump": stress_lump,
        "d1": d1,
        "d2": d2,
    }


# ---------------------------------------------------------------- report

def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def _rec_str(days: int | None, recovered: bool = True) -> str:
    if days is None:
        return "未回本"
    return f"{days:,}" if recovered else f"未回本（已 {days:,}）"


def _row(label: str, mt: ExposureMetrics) -> str:
    exp_range = f"{mt.exposure_mean:.2f}（{mt.exposure_min:.2f}–{mt.exposure_max:.2f}）"
    return (
        f"| {label} | {_pct(mt.twr_cagr)} | {_pct(mt.mdd)} | {mt.reward_to_drawdown:.3f} | "
        f"{_pct(mt.xirr)} | {_pct(mt.worst_12m)} | {_rec_str(mt.max_recovery_days, mt.max_recovery_recovered)} | "
        f"{exp_range} | {mt.trades} | {mt.total_costs:,.0f} |"
    )


HEADER = (
    "| 版本 | TWR 年化 | TWR MDD | 年化 ÷ |MDD| | XIRR | 最差 12 個月 | 最長回本天數 | 實際曝險（均／低–高） | 交易次數 | 手續費＋稅（元） |\n"
    "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |"
)

DRIFT_LABELS = {
    "zero": "d = 0",
    "2015_2023": "2015–2023 平均",
    "2024_2026": "2024–2026 平均",
}


def render_report(inputs: ExposureInputs) -> str:
    """Generated block of knowledge/backtest-rules.md for #228; tests verify exact match."""
    res = run_all(inputs)
    end = res["end"]
    main = res["main_results"]
    main_sims = res["main_sims"]
    stress = res["stress_results"]
    d1: D1Verdict = res["d1"]
    d2: D2Verdict = res["d2"]

    lines = [
        f"主樣本期間：{MAIN_START[:7]} 第一個交易日起每月定期定額（每次 {CONTRIBUTION:,.0f} 元），到 {end} 收盤。"
        f"合成壓力測試期間：{STRESS_START[:7]} 到 {STRESS_END} 收盤。",
        "",
        f"**D1 總曝險上限判定：{d1.label}**",
        "",
        "| 目標曝險 E* | V1 年化÷|MDD| ≥ B1 | V1 MDD 改善 ≥ 2pp | V1 投入日 ≤ E*+0.1 且最高曝險 < B1 | 結論 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for t in TARGETS:
        c = d1.cells[t]
        v1, b1 = main[(t, "V1")], main[(t, "B1")]
        c1_txt = f"{'成立' if c.c1_ratio else '不成立'}（{v1.reward_to_drawdown:.3f} vs {b1.reward_to_drawdown:.3f}）"
        c2_txt = f"{'成立' if c.c2_mdd else '不成立'}（{(v1.mdd - b1.mdd) * 100:+.2f}pp）"
        c3_txt = (
            f"{'成立' if c.c3_cap else '不成立'}"
            f"（投入日最高 {v1.max_planned_exposure:.3f}；逐日最高 {v1.exposure_max:.3f} vs {b1.exposure_max:.3f}）"
        )
        lines.append(f"| E* = {t:g} | {c1_txt} | {c2_txt} | {c3_txt} | {'過關' if c.passed else '不過'} |")

    lines += [
        "",
        f"**D2 攤不攤平判定：{d2.label}**",
        "",
        f"- 主樣本支持不攤平：{'成立' if d2.main_no_avg else '不成立'}；主樣本支持攤平：{'成立' if d2.main_avg else '不成立'}",
        f"- 壓力測試 6 組全部不利攤平：{'成立' if d2.stress_all_adverse else '不成立'}"
        f"（任一組不利攤平：{'是' if d2.stress_any_adverse else '否'}）",
    ]

    for t in TARGETS:
        lines += ["", f"### 主樣本（{MAIN_START[:7]}–{end[:7]}，E* = {t:g}）", "", HEADER]
        for v in VARIANTS:
            lines.append(_row(VARIANT_LABELS[v], main[(t, v)]))

    lines += [
        "",
        "### 壓力測試明細（2005–2014，D2 判定：V3 不攤平 vs V2 完全攤平）",
        "",
        f"日超額報酬 d = r_00631L − 2 × r_TAIEX_TR（排除 2025-06-18、2026-03-31）："
        f"d = 0；2015–2023 平均 {inputs.drifts['2015_2023'] * 10000:+.3f} bps/日；"
        f"2024–2026 平均 {inputs.drifts['2024_2026'] * 10000:+.3f} bps/日。",
        "",
        "| E* | d 假設 | V2 2008 MDD | V3 2008 MDD | V2 回本天數 | V3 回本天數 | V2 年化 | V3 年化 | 不利攤平 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for g in d2.groups:
        v2 = stress[(g.target, g.drift_key, "V2")]
        v3 = stress[(g.target, g.drift_key, "V3")]
        lines.append(
            f"| {g.target:g} | {DRIFT_LABELS[g.drift_key]} | {_pct(v2.mdd)} | {_pct(v3.mdd)} | "
            f"{_rec_str(v2.mdd_recovery_days)} | {_rec_str(v3.mdd_recovery_days)} | "
            f"{_pct(v2.twr_cagr)} | {_pct(v3.twr_cagr)} | {'是' if g.adverse else '否'} |"
        )

    lines += ["", "### 壓力測試五版本參照（2005–2014，d = 0）", ""]
    for t in TARGETS:
        lines += [f"#### E* = {t:g}（d = 0）", "", HEADER]
        for v in VARIANTS:
            lines.append(_row(VARIANT_LABELS[v], stress[(t, "zero", v)]))
        lines.append("")

    lines += ["### 附錄：V1 月內實際曝險漂移（主樣本）", "",
              "| E* | 逐日平均 | 逐日最低 | 逐日最高 | 超過 E* + 0.1 天數 | 順延投入月數 |",
              "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for t in TARGETS:
        sim = main_sims[(t, "V1")]
        mt = main[(t, "V1")]
        over = sum(1 for e in sim.exposures if e > t + BAND + 1e-9)
        lines.append(
            f"| {t:g} | {mt.exposure_mean:.3f} | {mt.exposure_min:.3f} | {mt.exposure_max:.3f} | "
            f"{over} / {len(sim.exposures)} | {sim.deferred_contributions} |"
        )

    lines += ["", "### 附錄：期初一次投入（不判定）", "", HEADER]
    for t in TARGETS:
        for v in ("B1", "V2", "V3"):
            lines.append(_row(f"主樣本 E*={t:g} {v}", res["main_lump"][(t, v)]))
    for t in TARGETS:
        for v in ("B1", "V2", "V3"):
            lines.append(_row(f"壓力 d=0 E*={t:g} {v}", res["stress_lump"][(t, "zero", v)]))

    return "\n".join(lines)
