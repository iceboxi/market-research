"""Backtest of the base rate a TAIEX level prediction starts from: ATR units vs fixed percent (#265). Not advice.

Invariant: the rate for session t only uses windows that ended by t, and every definition here was
registered in #265 before the first run; changing one needs a new Issue.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from market_research.prediction_review import base_rate_since
from market_research.rule_backtest import LIMIT_10PCT_FROM, atr

SNAPSHOT_END = "2026-11-26"
EVAL_FROM = date(2004, 1, 5)
HORIZONS = (1, 5, 10, 21)
PCT_DISTANCES = (0.01, 0.02, 0.03, 0.05, 0.08)
ATR_DISTANCES = (0.5, 1.0, 1.5, 2.0, 3.0)
CONTROL, MAIN, PCT_ALL, ATR_ALL, SIMILAR = "pct_5y", "atr_5y", "pct_all", "atr_all", "atr_similar"
SIMILAR_VOL = (0.75, 1.33)
HIGH_VOL = 1.5
EXTREME_VOL = 2.5
DEGENERATE = (0.02, 0.98)
MAX_WORSE = 0.002
SEED = 20261218
RESAMPLES = 2000
KIND_LABELS = {"held_intraday": "`held` 盤中", "held_close": "`held` 收盤", "close_at_check": "`close_at_check`"}


@dataclass(frozen=True)
class Group:
    """Cells that share a judging method, a side and a horizon, so they share one sorted history."""
    kind: str
    op: str
    horizon: int

    @property
    def sign(self) -> int:
        return 1 if self.op == ">" else -1


@dataclass(frozen=True)
class Cell:
    group: Group
    grid: str  # pct | atr
    distance: float


GROUPS = tuple(Group(kind, op, n) for kind in KIND_LABELS for op in (">", "<") for n in HORIZONS
               if not (kind == "held_close" and n == 1))  # the same event as close_at_check
CELLS = tuple(Cell(g, grid, d) for g in GROUPS
              for grid, distances in (("pct", PCT_DISTANCES), ("atr", ATR_DISTANCES)) for d in distances)


@dataclass(frozen=True)
class Bars:
    dates: tuple[date, ...]
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    atr: np.ndarray


def bars_from(frame: pd.DataFrame) -> Bars:
    high, low, close = (frame[c].to_numpy(dtype=float) for c in ("high", "low", "close"))
    if not np.isfinite(np.stack((high, low, close))).all():
        raise ValueError("加權指數日線有缺值")
    return Bars(tuple(pd.Timestamp(d).date() for d in frame["date"]), high, low, close, atr(high, low, close))


def load_bars(data_dir: Path) -> Bars:
    frame = pd.read_csv(data_dir / "market" / "taiex_daily.csv", dtype={"date": str})
    return bars_from(frame[frame["date"] <= SNAPSHOT_END])


def decisive_price(bars: Bars, group: Group) -> np.ndarray:
    """The price that decides each session's window (its worst one for `held`); NaN when the window is unfinished."""
    n, out = group.horizon, np.full(len(bars.close), np.nan)
    if len(out) <= n:
        return out
    if group.kind == "close_at_check":
        out[:-n] = bars.close[n:]
        return out
    column = bars.close if group.kind == "held_close" else bars.low if group.op == ">" else bars.high
    windows = np.lib.stride_tricks.sliding_window_view(column[1:], n)
    out[:-n] = windows.min(axis=1) if group.op == ">" else windows.max(axis=1)
    return out


def signed_moves(bars: Bars, group: Group) -> dict[str, np.ndarray]:
    """Each window's decisive move by unit, signed so that `move > threshold` means the condition held."""
    price = decisive_price(bars, group)
    return {"pct": group.sign * (price / bars.close - 1), "atr": group.sign * ((price - bars.close) / bars.atr)}


def signed_thresholds(bars: Bars, group: Group, t: int, level: float) -> dict[str, float]:
    return {"pct": group.sign * (level / bars.close[t] - 1),
            "atr": group.sign * ((level - bars.close[t]) / bars.atr[t])}


def claim_rates(bars: Bars, group: Group, level: float, start: date) -> dict[str, tuple[float, int]]:
    """{variant: (rate, windows)} for one real prediction, from windows that ended by `start`."""
    t = bisect_right(bars.dates, start) - 1
    moves, thresholds = signed_moves(bars, group), signed_thresholds(bars, group, t, level)
    first = _first_in_lookback(bars, t)
    out = {}
    for variant, unit, begin in ((CONTROL, "pct", first), (MAIN, "atr", first), (PCT_ALL, "pct", 0), (ATR_ALL, "atr", 0)):
        sample = moves[unit][begin:t - group.horizon + 1]
        sample = sample[np.isfinite(sample)]
        out[variant] = (float((sample > thresholds[unit]).mean()) if len(sample) else np.nan, len(sample))
    return out


def _first_in_lookback(bars: Bars, t: int) -> int:
    return bisect_left(bars.dates, base_rate_since(bars.dates[t]))


def evaluation_days(bars: Bars) -> np.ndarray:
    """Sessions from EVAL_FROM with a full lookback and an ATR."""
    return np.array([t for t, day in enumerate(bars.dates)
                     if day >= EVAL_FROM and base_rate_since(day) >= bars.dates[0] and np.isfinite(bars.atr[t])], dtype=int)


@dataclass(frozen=True)
class Forecasts:
    days: np.ndarray  # session indices, one per row below
    rates: dict[str, np.ndarray]  # variant -> rows × CELLS
    outcomes: np.ndarray  # rows × CELLS; NaN when the window has not finished
    vol_ratio: np.ndarray  # ATR ÷ close over its 5-year median


def forecast(bars: Bars) -> Forecasts:
    days = evaluation_days(bars)
    firsts = np.array([_first_in_lookback(bars, t) for t in days], dtype=int)
    shape = (len(days), len(CELLS))
    rates = {v: np.full(shape, np.nan) for v in (CONTROL, MAIN, PCT_ALL, ATR_ALL, SIMILAR)}
    outcomes = np.full(shape, np.nan)
    volatility = bars.atr / bars.close
    for group in GROUPS:
        columns = [i for i, cell in enumerate(CELLS) if cell.group == group]
        steps = np.stack([CELLS[i].distance * (bars.close[days] if CELLS[i].grid == "pct" else bars.atr[days])
                          for i in columns], axis=1)
        levels = bars.close[days, None] - group.sign * steps
        moves = signed_moves(bars, group)
        thresholds = {"pct": group.sign * (levels / bars.close[days, None] - 1),
                      "atr": group.sign * ((levels - bars.close[days, None]) / bars.atr[days, None])}
        for unit, recent, expanding in (("pct", CONTROL, PCT_ALL), ("atr", MAIN, ATR_ALL)):
            ends = days - group.horizon
            rates[recent][:, columns] = _rolling_rates(moves[unit], thresholds[unit], firsts, ends)
            rates[expanding][:, columns] = _rolling_rates(moves[unit], thresholds[unit], np.zeros_like(firsts), ends)
        rates[SIMILAR][:, columns] = _similar_rates(moves["atr"], thresholds["atr"], volatility, days, group.horizon)
        finished = np.isfinite(moves["pct"][days])
        outcomes[np.ix_(finished, columns)] = moves["pct"][days][finished, None] > thresholds["pct"][finished]
    medians = np.array([np.nanmedian(volatility[first:t + 1]) for first, t in zip(firsts, days)])
    return Forecasts(days, rates, outcomes, volatility[days] / medians)


def _rolling_rates(moves, thresholds, firsts, ends) -> np.ndarray:
    """Share of moves in [first, end] above each threshold; both bounds only move forward."""
    out = np.full(thresholds.shape, np.nan)
    window: list[float] = []
    begin = stop = 0
    for row, (first, end) in enumerate(zip(firsts, ends)):
        while stop <= end:
            if np.isfinite(moves[stop]):
                insort(window, moves[stop])
            stop += 1
        while begin < first:
            if np.isfinite(moves[begin]):
                window.pop(bisect_right(window, moves[begin]) - 1)
            begin += 1
        if window:
            out[row] = [1 - bisect_right(window, limit) / len(window) for limit in thresholds[row]]
    return out


def _similar_rates(moves, thresholds, volatility, days, horizon) -> np.ndarray:
    out = np.full(thresholds.shape, np.nan)
    for row, t in enumerate(days):
        past = volatility[:t - horizon + 1]
        alike = (past >= SIMILAR_VOL[0] * volatility[t]) & (past <= SIMILAR_VOL[1] * volatility[t])
        sample = np.sort(moves[:t - horizon + 1][alike])
        if len(sample):
            out[row] = 1 - np.searchsorted(sample, thresholds[row], side="right") / len(sample)
    return out


# ---------------------------------------------------------------- scores

def cell_means(values: np.ndarray, rows=slice(None)) -> np.ndarray:
    """Each cell's mean over its valid rows; NaN for a cell without one."""
    picked = values[rows]
    count = np.isfinite(picked).sum(axis=0)
    return np.divide(np.nansum(picked, axis=0), count, out=np.full(picked.shape[1], np.nan), where=count > 0)


def equal_cell_mean(values: np.ndarray, rows=slice(None), columns=slice(None)) -> float:
    means = cell_means(values[:, columns], rows)
    return float(np.nanmean(means)) if np.isfinite(means).any() else np.nan


def bootstrap_interval(diff: np.ndarray, quarters: np.ndarray) -> tuple[float, float]:
    """95% interval of the equal-cell mean when whole calendar quarters are redrawn."""
    valid = np.isfinite(diff)
    has_day = valid.any(axis=1)
    names, block = np.unique(quarters[has_day], return_inverse=True)
    sums, counts = np.zeros((len(names), diff.shape[1])), np.zeros((len(names), diff.shape[1]))
    np.add.at(sums, block, np.where(valid, diff, 0.0)[has_day])
    np.add.at(counts, block, valid[has_day].astype(float))
    draws = np.random.default_rng(SEED).integers(0, len(names), size=(RESAMPLES, len(names)))
    weights = np.stack([np.bincount(draw, minlength=len(names)) for draw in draws]).astype(float)
    totals, sizes = weights @ sums, weights @ counts
    means = np.divide(totals, sizes, out=np.full(totals.shape, np.nan), where=sizes > 0)
    low, high = np.quantile(np.nanmean(means, axis=1), (0.025, 0.975))
    return float(low), float(high)


@dataclass(frozen=True)
class Comparison:
    label: str
    days: int
    d: float
    low: float
    high: float


@dataclass(frozen=True)
class GridCount:
    live: int
    wins: int

    @property
    def passed(self) -> bool:
        return self.live > 0 and 3 * self.wins >= 2 * self.live


@dataclass(frozen=True)
class Result:
    bars: Bars
    forecasts: Forecasts
    scores: dict[str, np.ndarray]  # variant -> Brier per row and cell
    comparisons: dict[str, Comparison]
    grids: dict[str, GridCount]
    conditions: tuple[tuple[str, str, bool], ...]

    @property
    def passed(self) -> bool:
        return all(ok for _, _, ok in self.conditions)


def evaluate(bars: Bars) -> Result:
    f = forecast(bars)
    scores = {variant: (rate - f.outcomes) ** 2 for variant, rate in f.rates.items()}
    diff = scores[MAIN] - scores[CONTROL]
    quarters = np.array([f"{bars.dates[t].year}Q{(bars.dates[t].month - 1) // 3 + 1}" for t in f.days])
    check = _columns(lambda c: c.group.kind == "close_at_check")
    every = np.arange(len(CELLS))

    def compare(label, rows, columns):
        part = diff[np.ix_(rows, columns)]
        return Comparison(label, int(np.isfinite(part).any(axis=1).sum()), equal_cell_mean(part),
                          *bootstrap_interval(part, quarters[rows]))

    everyday = np.ones(len(f.days), dtype=bool)
    comparisons = {
        "all": compare("全部", everyday, every),
        "high": compare(f"高波動（r ≥ {HIGH_VOL}）", f.vol_ratio >= HIGH_VOL, every),
        "normal": compare(f"一般（r < {HIGH_VOL}）", f.vol_ratio < HIGH_VOL, every),
        "check": compare("`close_at_check`", everyday, check),
        "extreme": compare(f"附錄：r ≥ {EXTREME_VOL}", f.vol_ratio >= EXTREME_VOL, every)}
    hit = cell_means(f.outcomes)
    live = (hit >= DEGENERATE[0]) & (hit <= DEGENERATE[1])
    wins = cell_means(scores[MAIN]) < cell_means(scores[CONTROL])
    grids = {}
    for grid in ("pct", "atr"):
        columns = _columns(lambda c: c.grid == grid)
        grids[grid] = GridCount(int(live[columns].sum()), int((live & wins)[columns].sum()))
    return Result(bars, f, scores, comparisons, grids, _conditions(comparisons, grids))


def _columns(keep) -> np.ndarray:
    return np.array([i for i, cell in enumerate(CELLS) if keep(cell)], dtype=int)


def _conditions(c: dict[str, Comparison], grids: dict[str, GridCount]) -> tuple[tuple[str, str, bool], ...]:
    def better(item):
        return item.d < 0 and item.high < 0

    return (
        ("1. 全部：D < 0，95% 區間上界 < 0", _span(c["all"]), better(c["all"])),
        ("2. 高波動：D < 0，95% 區間上界 < 0", _span(c["high"]), better(c["high"])),
        (f"3. 一般：D ≤ +{MAX_WORSE}", f"{c['normal'].d:+.4f}", c["normal"].d <= MAX_WORSE),
        ("4. 兩組格子各自至少 2/3 的非退化格勝出",
         f"百分比格 {grids['pct'].wins}/{grids['pct'].live}，ATR 格 {grids['atr'].wins}/{grids['atr'].live}",
         grids["pct"].passed and grids["atr"].passed),
        (f"5. `close_at_check`：D ≤ +{MAX_WORSE}", f"{c['check'].d:+.4f}", c["check"].d <= MAX_WORSE))


# ---------------------------------------------------------------- report

def _span(c: Comparison) -> str:
    return f"{c.d:+.4f}（{c.low:+.4f}～{c.high:+.4f}）"


def _table(header, aligns, rows) -> list[str]:
    return ["| " + " | ".join(header) + " |", "| " + " | ".join(aligns) + " |",
            *("| " + " | ".join(row) + " |" for row in rows)]


def render_report(result: Result) -> str:
    """The generated block of knowledge/backtest-base-rate.md; a test recomputes it from knowledge/data."""
    f, scores, dates = result.forecasts, result.scores, result.bars.dates
    diff = scores[MAIN] - scores[CONTROL]
    scored = np.isfinite(f.outcomes).any(axis=1)
    days = f.days[scored]
    lines = [f"評估日 {dates[days[0]]}～{dates[days[-1]]}，{len(days):,} 天，{len(CELLS)} 格。"
             "D = 主版 Brier − 對照 Brier，負的代表 ATR 單位比較準。", "",
             f"**回測{'通過' if result.passed else '不通過'}**：5 個條件中 {sum(ok for *_, ok in result.conditions)} 個成立。", ""]
    lines += _table(("過關條件（#265）", "結果", "成立"), ("---", "---", "---"),
                    [(name, value, "是" if ok else "否") for name, value, ok in result.conditions])
    lines += ["", "### 總表", ""]
    lines += _table(("比較", "評估日", "D", "95% 區間"), ("---", "---:", "---:", "---:"),
                    [(c.label, f"{c.days:,}", f"{c.d:+.4f}", f"{c.low:+.4f}～{c.high:+.4f}")
                     for c in result.comparisons.values()])
    lines += ["", "### 四個組合的平均 Brier", ""]
    lines += _table(("距離的單位", "過去 5 年", "1999 年起"), ("---", "---:", "---:"),
                    [(label, *(f"{equal_cell_mean(scores[v]):.4f}" for v in variants)) for label, variants in
                     (("固定百分比", (CONTROL, PCT_ALL)), ("ATR 單位", (MAIN, ATR_ALL)))])
    lines += ["", "### 兩組格子", ""]
    lines += _table(("格子", "格數", "非退化格", "主版勝出", "D"), ("---", "---:", "---:", "---:", "---:"),
                    [(label, str(len(_columns(lambda c: c.grid == grid))), str(result.grids[grid].live),
                      str(result.grids[grid].wins), f"{equal_cell_mean(diff, columns=_columns(lambda c: c.grid == grid)):+.4f}")
                     for grid, label in (("pct", "百分比格"), ("atr", "ATR 格"))])
    lines += ["", "### 按天數和判定方式（校準）", ""]
    splits = [(f"{n} 天", _columns(lambda c: c.group.horizon == n)) for n in HORIZONS]
    splits += [(label, _columns(lambda c: c.group.kind == kind)) for kind, label in KIND_LABELS.items()]
    lines += _table(("分組", "D", "主版平均機率", "對照平均機率", "實際命中率"), ("---", *["---:"] * 4),
                    [(label, f"{equal_cell_mean(diff, columns=cols):+.4f}",
                      *(f"{equal_cell_mean(np.where(np.isfinite(f.outcomes), f.rates[v], np.nan), columns=cols):.3f}"
                        for v in (MAIN, CONTROL)), f"{equal_cell_mean(f.outcomes, columns=cols):.3f}")
                     for label, cols in splits])
    lines += ["", "### 每年", "", f"{LIMIT_10PCT_FROM} 起漲跌幅從 7% 放寬到 10%。", ""]
    years = np.array([dates[t].year for t in f.days])
    lines += _table(("年", "評估日", "高波動天數", "D"), ("---", "---:", "---:", "---:"),
                    [(f"{year}{'（6/1 起放寬）' if str(year) == LIMIT_10PCT_FROM[:4] else ''}", str(int((scored & (years == year)).sum())),
                      str(int((scored & (years == year) & (f.vol_ratio >= HIGH_VOL)).sum())), f"{equal_cell_mean(diff, years == year):+.4f}")
                     for year in np.unique(years)])
    lines += ["", "### 附錄：波動相近樣本版", "",
              f"ATR 單位、1999 年起，只取 ATR 占收盤的比例在當天 {SIMILAR_VOL[0]}–{SIMILAR_VOL[1]} 倍之間的日子。只報告，不列入判定。", ""]
    similar = np.isfinite(scores[SIMILAR])
    lines += _table(("比較", "沒有相近樣本的天數", "波動相近版 − 對照", "波動相近版 − 主版"), ("---", "---:", "---:", "---:"),
                    [(label, str(int((~np.isfinite(f.rates[SIMILAR][rows])).any(axis=1).sum())),
                      *(f"{equal_cell_mean(np.where(similar, scores[SIMILAR] - scores[v], np.nan), rows):+.4f}" for v in (CONTROL, MAIN)))
                     for label, rows in (("全部", f.vol_ratio > 0), ("高波動", f.vol_ratio >= HIGH_VOL),
                                         ("一般", f.vol_ratio < HIGH_VOL))])
    return "\n".join(lines)
