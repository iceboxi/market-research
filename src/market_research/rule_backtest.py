"""Paper-trade backtest of the knowledge/ 0050 stop-adding rule on monthly DCA (#214). Not advice.

Invariant: the state at session t uses bars up to t only (a swing low on day i is usable from
day i + window), orders decided on a close fill at a later session's open, and a missing or
locked price defers an order instead of filling it at zero.
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

BUY_FEE = 0.001425
ATR_PERIOD = 14
LIMIT_10PCT_FROM = "2015-06-01"
VARIANTS = ("plain", "lump_on_release", "staged", "no_rebuy", "lump_sum")
VARIANT_LABELS = {"plain": "單純定期定額", "lump_on_release": "V1 解除後一次補買",
                  "staged": "V2 分批補買", "no_rebuy": "V3 不補買", "lump_sum": "期初一次買進持有"}

# Pre-registered in #214 before any run; changing them needs a new Issue.
MAIN_WINDOW = 10
MAIN_K = 1.0
GRID_WINDOWS = (5, 10, 20)
GRID_K = (0.0, 0.5, 1.0)
PASS_MIN_CELLS = 6
MAX_XIRR_LAG = 0.0025
MIN_MDD_GAIN = 0.02
START = "2005-01-01"


def atr(high, low, close, period: int = ATR_PERIOD) -> np.ndarray:
    """Mean of the last `period` true ranges including day t, as price_context.py computes it."""
    high, low, close = (np.asarray(x, dtype=float) for x in (high, low, close))
    out = np.full(len(close), np.nan)
    if len(close) <= period:
        return out
    prev = close[:-1]
    tr = np.maximum.reduce((high[1:] - low[1:], np.abs(high[1:] - prev), np.abs(low[1:] - prev)))
    for t in range(period, len(close)):
        out[t] = tr[t - period:t].mean()
    return out


def swing_low_support(low, close, window: int) -> np.ndarray:
    """Highest swing low confirmed by day t that sits below the close of day t-1."""
    low, close = np.asarray(low, dtype=float), np.asarray(close, dtype=float)
    support = np.full(len(low), np.nan)
    confirmed: list[float] = []
    for t in range(len(low)):
        i = t - window
        if i - window >= 0:
            span = low[i - window:t + 1]
            if np.isfinite(span).all() and low[i] == span.min():
                insort(confirmed, float(low[i]))
        if t and confirmed and np.isfinite(close[t - 1]):
            below = bisect_left(confirmed, close[t - 1])
            if below:
                support[t] = confirmed[below - 1]
    return support


def rolling_low_support(low, window: int) -> np.ndarray:
    """Lowest low of the `window` sessions before day t."""
    lows = pd.Series(np.asarray(low, dtype=float))
    return lows.shift(1).rolling(window, min_periods=window).min().to_numpy()


def stop_states(close, support, atr_values, k: float, first: int = 0):
    """Stopped after each close from session `first` on, and the line frozen when the stop began.

    Before `first` nothing is stopped: the rule is adopted on that session, so a stop from
    earlier history does not carry in.
    """
    close = np.asarray(close, dtype=float)
    stopped = np.zeros(len(close), dtype=bool)
    frozen = np.full(len(close), np.nan)
    active, line = False, math.nan
    for t, price in enumerate(close):
        if t >= first and np.isfinite(price):
            if not active and np.isfinite(support[t]) and price < support[t]:
                active, line = True, float(support[t])
            elif active and np.isfinite(atr_values[t]) and price > line + k * atr_values[t]:
                active, line = False, math.nan
        stopped[t], frozen[t] = active, line
    return stopped, frozen


def limit_pct(day: str) -> float:
    return 10.0 if day >= LIMIT_10PCT_FROM else 7.0


def fillable(open_, high, low, close, prev_close_adjusted, day: str, side: str = "buy") -> bool:
    """False without an open price, or on a one-price lock against the order (limit-up for a buy)."""
    if not (np.isfinite(open_) and open_ > 0):
        return False
    one_price = open_ == high == low == close
    if one_price and np.isfinite(prev_close_adjusted) and prev_close_adjusted > 0:
        change = close / prev_close_adjusted - 1
        threshold = (limit_pct(day) - 0.5) / 100
        return change < threshold if side == "buy" else change > -threshold
    return True


@dataclass
class Simulation:
    dates: list[str] = field(default_factory=list)
    value: list[float] = field(default_factory=list)
    shares_value: list[float] = field(default_factory=list)
    flows: list[tuple[str, float]] = field(default_factory=list)
    session_flows: list[float] = field(default_factory=list)
    buys: int = 0
    months: int = 0
    skipped_months: int = 0


def simulate(etf: pd.DataFrame, cash_dividends: dict, split_ratios: dict, variant: str,
             signal_dates=None, stopped=None, contribution: float = 10_000.0,
             start: str = START, end: str | None = None) -> Simulation:
    """Run one variant over the ETF sessions in [start, end]; the signal is a TAIEX stop state."""
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant}")
    uses_signal = variant in ("lump_on_release", "staged", "no_rebuy")
    if uses_signal and (signal_dates is None or stopped is None):
        raise ValueError(f"{variant} needs a stop signal")
    signal_dates = list(signal_dates) if signal_dates is not None else []

    def prior_stopped(day: str) -> bool:
        before = bisect_left(signal_dates, day)
        return bool(stopped[before - 1]) if before else False

    sim = Simulation()
    shares = free = parked = order = 0.0
    month, was_stopped, prev_close, last_bar = None, False, math.nan, None
    action_days = sorted(set(cash_dividends) | set(split_ratios))
    in_period = (etf["date"] >= start) & (etf["date"] <= (end or etf["date"].max()))
    rows = etf[in_period]
    for day, o, h, l, c in rows[["date", "open", "high", "low", "close"]].itertuples(index=False):
        # An action dated on a day without a bar takes effect on the next bar.
        after = bisect_left(action_days, day) if last_bar is None else bisect_right(action_days, last_bar)
        dividend, ratio = 0.0, 1.0
        for a in action_days[after:bisect_right(action_days, day)]:
            dividend += ratio * cash_dividends.get(a, 0.0)
            ratio *= split_ratios.get(a, 1.0)
        free += shares * dividend
        shares *= ratio
        last_bar = day
        is_stopped = prior_stopped(day) if uses_signal else False

        flow = 0.0
        if day[:7] != month:
            month = day[:7]
            if variant != "lump_sum" or not sim.flows:
                flow = contribution
                sim.flows.append((day, contribution))
                sim.months += 1
            if is_stopped:
                parked += flow
                sim.skipped_months += 1
            else:
                free += flow
                order += free
                free = 0.0
                if variant == "lump_on_release":
                    order, parked = order + parked, 0.0
                elif variant == "staged":
                    catch_up = min(parked, contribution)
                    order, parked = order + catch_up, parked - catch_up
        if variant == "lump_on_release" and was_stopped and not is_stopped:
            order, free, parked = order + free + parked, 0.0, 0.0
        was_stopped = is_stopped

        if order > 0 and fillable(o, h, l, c, (prev_close - dividend) / ratio, day):
            shares += order / (o * (1 + BUY_FEE))
            order = 0.0
            sim.buys += 1
        prev_close = c
        held = shares * c
        sim.dates.append(day)
        sim.shares_value.append(held)
        sim.value.append(held + free + parked + order)
        sim.session_flows.append(flow)
    return sim


def twr_index(sim: Simulation) -> np.ndarray:
    """Time-weighted unit value; contributions arrive at the start of their session."""
    value = np.asarray(sim.value)
    flows = np.asarray(sim.session_flows)
    index = np.empty(len(value))
    level, prev = 1.0, 0.0
    for t in range(len(value)):
        base = prev + flows[t]
        if base > 0:
            level *= value[t] / base
        index[t] = level
        prev = value[t]
    return index


def max_drawdown(index) -> float:
    index = np.asarray(index, dtype=float)
    return float((index / np.maximum.accumulate(index) - 1).min())


def xirr(flows: list[tuple[str, float]]) -> float:
    """Annual rate r with sum(amount / (1 + r) ** years) == 0; outflows are negative."""
    t0 = date.fromisoformat(flows[0][0])
    years = [(date.fromisoformat(d) - t0).days / 365.0 for d, _ in flows]
    amounts = [a for _, a in flows]

    def npv(rate):
        return sum(a / (1 + rate) ** y for a, y in zip(amounts, years))

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        raise ValueError("XIRR has no root in [-99%, 1000%]")
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


@dataclass(frozen=True)
class Metrics:
    xirr: float
    twr_cagr: float
    mdd: float
    multiple: float
    exposure: float
    skipped: float
    buys: int


def metrics(sim: Simulation) -> Metrics:
    index = twr_index(sim)
    days = (date.fromisoformat(sim.dates[-1]) - date.fromisoformat(sim.dates[0])).days
    invested = sum(a for _, a in sim.flows)
    value = np.asarray(sim.value)
    exposure = np.divide(sim.shares_value, value, out=np.zeros(len(value)), where=value > 0)
    return Metrics(
        xirr=xirr([(d, -a) for d, a in sim.flows] + [(sim.dates[-1], sim.value[-1])]),
        twr_cagr=float(index[-1] ** (365.0 / days) - 1),
        mdd=max_drawdown(index),
        multiple=sim.value[-1] / invested,
        exposure=float(exposure.mean()),
        skipped=sim.skipped_months / sim.months if sim.months else 0.0,
        buys=sim.buys,
    )


def cell_passes(rule: Metrics, plain: Metrics) -> bool:
    """The #214 pre-registered test of one grid cell against plain DCA."""
    def reward_to_drawdown(m: Metrics) -> float:
        return m.xirr / abs(m.mdd) if m.mdd else math.inf

    return (reward_to_drawdown(rule) > reward_to_drawdown(plain)
            and rule.xirr >= plain.xirr - MAX_XIRR_LAG
            and (rule.mdd - plain.mdd >= MIN_MDD_GAIN or (rule.xirr > plain.xirr and rule.mdd >= plain.mdd)))


def rule_passes(cells: dict) -> bool:
    return sum(cells.values()) >= PASS_MIN_CELLS


# ---------------------------------------------------------------- knowledge/data runner

@dataclass(frozen=True)
class Inputs:
    taiex: pd.DataFrame
    etf: pd.DataFrame
    cash_dividends: dict
    split_ratios: dict
    atr: np.ndarray


def load_inputs(data_dir: Path) -> Inputs:
    taiex = pd.read_csv(data_dir / "market" / "taiex_daily.csv", dtype={"date": str})
    etf = pd.read_csv(data_dir / "etfs" / "0050_daily.csv", dtype={"date": str})
    actions = pd.read_csv(data_dir / "etfs" / "0050_actions.csv", dtype={"date": str})
    cash = {d: float(v) for d, v in zip(actions["date"], actions["cash_dividend"]) if pd.notna(v)}
    splits = {d: float(v) for d, v in zip(actions["date"], actions["split_ratio"]) if pd.notna(v)}
    return Inputs(taiex, etf, cash, splits, atr(taiex["high"], taiex["low"], taiex["close"]))


def signal(inputs: Inputs, support: np.ndarray, k: float, adopted: str | None = START):
    """Stop states with the rule adopted at the last close before `adopted` (None: data start)."""
    dates = list(inputs.taiex["date"])
    first = max(bisect_left(dates, adopted) - 1, 0) if adopted else 0
    stopped, frozen = stop_states(inputs.taiex["close"].to_numpy(), support, inputs.atr, k, first)
    return dates, stopped, frozen


def run(inputs: Inputs, variant: str, sig=None, start: str = START, end: str | None = None) -> Metrics:
    dates, stopped = (sig[0], sig[1]) if sig else (None, None)
    return metrics(simulate(inputs.etf, inputs.cash_dividends, inputs.split_ratios, variant,
                            dates, stopped, start=start, end=end))


# ---------------------------------------------------------------- report

def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def _row(label: str, mt: Metrics) -> str:
    return (f"| {label} | {_pct(mt.xirr)} | {_pct(mt.twr_cagr)} | {_pct(mt.mdd)} | {mt.multiple:.2f} | "
            f"{mt.exposure * 100:.1f}% | {mt.skipped * 100:.1f}% | {mt.buys} |")


METRIC_HEADER = ("| 版本 | XIRR | TWR 年化 | 最大回撤 | 期末 ÷ 投入 | 平均曝險 | 停扣月數 | 買進次數 |\n"
                 "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")


def index_metrics(dates, values, start: str, end: str):
    frame = pd.DataFrame({"date": dates, "v": values}).dropna()
    frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]
    days = (date.fromisoformat(frame["date"].iloc[-1]) - date.fromisoformat(frame["date"].iloc[0])).days
    v = frame["v"].to_numpy(dtype=float)
    return float((v[-1] / v[0]) ** (365.0 / days) - 1), max_drawdown(v)


def state_changes(dates, stopped, frozen, close, since: str) -> list[str]:
    rows = []
    for t in range(1, len(dates)):
        if dates[t] >= since and stopped[t] != stopped[t - 1]:
            event = "停止加碼" if stopped[t] else "解除"
            line = frozen[t] if stopped[t] else frozen[t - 1]
            rows.append(f"| {dates[t]} | {event} | {close[t]:,.2f} | {line:,.2f} |")
    return rows


def stop_episodes(dates, stopped, since: str) -> list[tuple[str, str | None, int]]:
    """(start, end or None while still stopped, calendar days) for each stop beginning on or after since."""
    episodes, begun = [], None
    for t in range(1, len(dates)):
        if stopped[t] and not stopped[t - 1] and dates[t] >= since:
            begun = dates[t]
        elif begun and not stopped[t] and stopped[t - 1]:
            episodes.append((begun, dates[t], (date.fromisoformat(dates[t]) - date.fromisoformat(begun)).days))
            begun = None
    if begun:
        episodes.append((begun, None, (date.fromisoformat(dates[-1]) - date.fromisoformat(begun)).days))
    return episodes


def grid(inputs: Inputs, supports: dict, plain: Metrics, adopted: str | None = START):
    """Pass mark per (N, k) cell for V1, and the table rows showing XIRR／MDD."""
    cells, rows = {}, []
    for n in GRID_WINDOWS:
        marks = []
        for k in GRID_K:
            rule = run(inputs, "lump_on_release", signal(inputs, supports[n], k, adopted))
            cells[(n, k)] = cell_passes(rule, plain)
            marks.append(f"{_pct(rule.xirr)}／{_pct(rule.mdd)} {'過' if cells[(n, k)] else '不過'}")
        rows.append(f"| N = {n} | " + " | ".join(marks) + " |")
    return cells, rows


def render_report(inputs: Inputs) -> str:
    """The generated block of knowledge/backtest-rules.md; a test recomputes it from knowledge/data."""
    taiex = inputs.taiex
    low, close = taiex["low"].to_numpy(dtype=float), taiex["close"].to_numpy(dtype=float)
    supports = {n: swing_low_support(low, close, n) for n in GRID_WINDOWS}
    end = inputs.etf["date"].max()
    plain = run(inputs, "plain")
    cells, grid_rows = grid(inputs, supports, plain)
    passed = sum(cells.values())

    main_sig = signal(inputs, supports[MAIN_WINDOW], MAIN_K)
    lines = [
        f"回測期間：{START[:7]} 起每月第一個交易日投入，到 {end} 收盤。",
        "",
        f"**判定：{'通過' if rule_passes(cells) else '不通過'}（9 格中 {passed} 格過關，門檻 {PASS_MIN_CELLS} 格）**",
        "",
        f"單純定期定額：XIRR {_pct(plain.xirr)}，最大回撤 {_pct(plain.mdd)}。",
        "",
        "V1 解除後一次補買，每格是 XIRR／最大回撤：",
        "",
        "| 轉折低點 N | k = 0 | k = 0.5 | k = 1 |",
        "| --- | --- | --- | --- |",
        *grid_rows,
        "",
        f"### 主版（N = {MAIN_WINDOW}、k = {MAIN_K:g}）",
        "",
        METRIC_HEADER,
        _row(VARIANT_LABELS["plain"], plain),
    ]
    for variant in ("lump_on_release", "staged", "no_rebuy"):
        lines.append(_row(VARIANT_LABELS[variant], run(inputs, variant, main_sig)))
    lump = run(inputs, "lump_sum")
    lines.append(_row(VARIANT_LABELS["lump_sum"], lump))
    tri_cagr, tri_mdd = index_metrics(taiex["date"], taiex["return_index"], START, end)
    lines += [f"| 加權報酬指數（一次投入，不計成本） | — | {_pct(tri_cagr)} | {_pct(tri_mdd)} | — | — | — | — |", ""]

    etf_cagr, etf_mdd = index_metrics(inputs.etf["date"], inputs.etf["total_return_index"], START, end)
    lines += [
        f"核對：用股數模擬的「期初一次買進持有」TWR 年化 {_pct(lump.twr_cagr)}、最大回撤 {_pct(lump.mdd)}；"
        f"0050 總報酬指數 {_pct(etf_cagr)}、{_pct(etf_mdd)}。差異來自買進手續費和股利延到下個月才再投入。",
        "",
        "### 附錄：滾動低點（V1、k = 1）",
        "",
        METRIC_HEADER,
    ]
    for n in (60, 120):
        sig = signal(inputs, rolling_low_support(low, n), MAIN_K)
        lines.append(_row(f"前 {n} 個交易日最低價", run(inputs, "lump_on_release", sig)))
    lines += ["", "### 附錄：分段（主版 V1，各段重新開始定期定額）", "", METRIC_HEADER]
    for label, start, stop in (("2005–2015", "2005-01-01", "2015-12-31"), ("2016–2026", "2016-01-01", end)):
        lines.append(_row(f"{label} 單純定期定額", run(inputs, "plain", start=start, end=stop)))
        sig = signal(inputs, supports[MAIN_WINDOW], MAIN_K, start)
        lines.append(_row(f"{label} V1", run(inputs, "lump_on_release", sig, start=start, end=stop)))
    carried_cells, carried_rows = grid(inputs, supports, plain, adopted=None)
    carried = run(inputs, "lump_on_release", signal(inputs, supports[MAIN_WINDOW], MAIN_K, None))
    lines += ["", f"### 附錄：狀態從資料起點（{taiex['date'].iloc[0][:4]}）延續", "",
              f"不在 {START[:4]} 年重設狀態時，9 格中 {sum(carried_cells.values())} 格過關。"
              "主版在回測開始時已經停止加碼：", "",
              "| 轉折低點 N | k = 0 | k = 0.5 | k = 1 |", "| --- | --- | --- | --- |", *carried_rows, "",
              METRIC_HEADER, _row("主版 V1（狀態延續）", carried)]
    episodes = stop_episodes(main_sig[0], main_sig[1], START)
    long_ones = [e for e in episodes if e[2] > 180]
    lines += ["", "### 附錄：主版的停止期間", "",
              f"{START[:4]} 年起停止 {len(episodes)} 次，中位數 {int(np.median([e[2] for e in episodes]))} 天。"
              f"超過 180 天的有 {len(long_ones)} 次：", "",
              "| 開始 | 解除 | 天數 |", "| --- | --- | ---: |"]
    lines += [f"| {a} | {b or '尚未解除'} | {days:,} |" for a, b, days in long_ones]
    lines += ["", "### 附錄：2026 年主版的狀態變化", "", "| 日期 | 事件 | 加權指數收盤 | 參考線 |",
              "| --- | --- | ---: | ---: |"]
    lines += state_changes(main_sig[0], main_sig[1], main_sig[2], close, "2026-01-01")
    return "\n".join(lines)
