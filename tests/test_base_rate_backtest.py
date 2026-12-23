from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from market_research import base_rate_backtest as b
from market_research.prediction_review import base_rate
from scripts.base_rate_backtest import BLOCK, REPORT
from scripts.rule_backtest import generated_block

DATA = Path(__file__).resolve().parents[1] / "knowledge" / "data"
REGISTERED = [  # the seven predictions #265 lists: 1999-on rate and windows, then the last 5 years
    ("held_intraday", ">", 10, 37837.05, "2026-11-17", 0.4708, 6880, 0.4725, 1202),
    ("close_at_check", "<", 11, 43307.54, "2026-11-17", 0.6877, 6879, 0.6461, 1201),
    ("held_intraday", ">", 5, 34232, "2026-11-20", 0.4907, 6888, 0.5070, 1207),
    ("held_close", "<", 21, 39384.85, "2026-11-20", 0.3845, 6872, 0.3291, 1191),
    ("held_intraday", ">", 21, 31705.99, "2026-11-20", 0.5045, 6872, 0.5323, 1191),
    ("close_at_check", ">", 10, 35442.41, "2026-11-25", 0.7284, 6886, 0.7446, 1202),
    ("held_close", "<", 21, 41646.74, "2026-11-25", 0.3600, 6875, 0.3115, 1191),
]


@pytest.fixture(scope="module")
def bars():
    return b.load_bars(DATA)


@pytest.fixture(scope="module")
def forecasts(bars):
    return b.forecast(bars)


def level_of(bars, cell, t):
    step = cell.distance * (bars.close[t] if cell.grid == "pct" else bars.atr[t])
    return bars.close[t] - cell.group.sign * step


def cut(bars, end):
    return b.Bars(bars.dates[:end], bars.high[:end], bars.low[:end], bars.close[:end], bars.atr[:end])


def test_report_numbers_match_knowledge_data(bars):
    result = b.evaluate(bars)
    assert result.passed
    assert generated_block(REPORT.read_text(encoding="utf-8"), BLOCK) == b.render_report(result), (
        "knowledge/backtest-base-rate.md is stale: run `uv run python -m scripts.base_rate_backtest --write`")


def test_the_grid_is_the_registered_one():
    assert len(b.CELLS) == 220 and len({(c.group, c.grid, c.distance) for c in b.CELLS}) == 220
    assert sum(c.grid == "pct" for c in b.CELLS) == 110


@pytest.mark.parametrize("kind,op,n,level,start,all_rate,all_windows,rate,windows", REGISTERED)
def test_atr_rates_reproduce_the_registered_predictions(bars, kind, op, n, level, start, all_rate, all_windows, rate, windows):
    got = b.claim_rates(bars, b.Group(kind, op, n), level, date.fromisoformat(start))
    assert got[b.ATR_ALL] == (pytest.approx(all_rate, abs=1e-4), all_windows)
    assert got[b.MAIN] == (pytest.approx(rate, abs=1e-4), windows)


def test_control_matches_the_scorers_base_rate(bars, forecasts):
    frame = pd.DataFrame({"open": bars.close, "high": bars.high, "low": bars.low, "close": bars.close}, index=bars.dates)
    rng = np.random.default_rng(1)
    seen = set()
    for row, column in zip(rng.integers(900, len(forecasts.days), 22), rng.permutation(len(b.CELLS))[:22]):
        t, cell = int(forecasts.days[row]), b.CELLS[column]
        level = level_of(bars, cell, t)
        claim = {"op": cell.group.op, "level": level, "kind": "close_at_check"}
        if cell.group.kind != "close_at_check":
            claim.update(kind="held", basis="close" if cell.group.kind == "held_close" else "intraday")
        expected = base_rate(claim, cell.group.horizon, bars.dates[t], frame)
        rate, windows = b.claim_rates(bars, cell.group, level, bars.dates[t])[b.CONTROL]
        assert (round(rate, 4), windows) == (expected["rate"], expected["windows"])
        assert round(forecasts.rates[b.CONTROL][row, column], 4) == expected["rate"]
        seen.add(expected["rate"])
    assert len(seen) > 10


def test_every_variant_of_the_vectorised_rates_matches_the_single_claim_path(bars, forecasts):
    rng = np.random.default_rng(2)
    for row, column in zip(rng.integers(0, len(forecasts.days), 40), rng.integers(0, len(b.CELLS), 40)):
        t, cell = int(forecasts.days[row]), b.CELLS[column]
        single = b.claim_rates(bars, cell.group, level_of(bars, cell, t), bars.dates[t])
        for variant, (rate, _) in single.items():
            assert forecasts.rates[variant][row, column] == pytest.approx(rate, abs=1e-12)


def test_rates_use_nothing_after_the_evaluation_day(bars, forecasts):
    row = 1500
    t = int(forecasts.days[row])
    early = b.forecast(cut(bars, t + 1))
    assert early.days[-1] == t and np.isnan(early.outcomes[-1]).all()
    for variant, rates in forecasts.rates.items():
        np.testing.assert_array_equal(early.rates[variant][-1], rates[row])
        assert np.unique(rates[row]).size > 50
    assert early.vol_ratio[-1] == forecasts.vol_ratio[row]


def test_outcomes_follow_the_prices(bars, forecasts):
    row = 2000
    t = int(forecasts.days[row])
    for column in (b.CELLS.index(b.Cell(b.Group("held_intraday", ">", 5), "atr", 1.0)),
                   b.CELLS.index(b.Cell(b.Group("held_intraday", "<", 5), "atr", 1.0))):
        cell = b.CELLS[column]
        level = level_of(bars, cell, t)
        held = (bars.low[t + 1:t + 6].min() > level) if cell.group.op == ">" else (bars.high[t + 1:t + 6].max() < level)
        assert forecasts.outcomes[row, column] == held
    assert set(np.unique(forecasts.outcomes[np.isfinite(forecasts.outcomes)])) == {0.0, 1.0}
    unfinished = np.isnan(forecasts.outcomes).sum(axis=0)
    assert all(unfinished[i] == cell.group.horizon for i, cell in enumerate(b.CELLS))


def test_days_without_an_atr_or_a_full_lookback_are_left_out(bars):
    assert np.isnan(bars.atr[:14]).all() and np.isfinite(bars.atr[14:]).all()
    group = b.Group("held_intraday", ">", 5)
    rates = b.claim_rates(bars, group, 5000.0, bars.dates[400])
    assert rates[b.PCT_ALL][1] - rates[b.ATR_ALL][1] == 14
    days = b.evaluation_days(bars)
    assert bars.dates[days[0]] == b.EVAL_FROM
    late = b.Bars(bars.dates[500:], *(x[500:] for x in (bars.high, bars.low, bars.close, bars.atr)))
    first = late.dates[b.evaluation_days(late)[0]]
    assert first > b.EVAL_FROM and first.replace(year=first.year - 5) >= late.dates[0]
    assert len(b.forecast(cut(bars, 300)).days) == 0


def test_bootstrap_interval_and_equal_cell_weights():
    quarters = np.repeat(["2020Q1", "2020Q2", "2020Q3", "2020Q4"], 5)
    diff = np.full((20, 2), -0.01)
    diff[:, 1] = np.nan
    diff[0, 1] = 0.05
    assert b.equal_cell_mean(diff) == pytest.approx(0.02)
    low, high = b.bootstrap_interval(diff, quarters)
    assert low == pytest.approx(-0.01) and high == pytest.approx(0.02)  # the second cell is absent from some redraws


def comparison(d, high):
    return b.Comparison("x", 1, d, d, high)


@pytest.mark.parametrize("change,failed", [
    ({}, None), ({"all": comparison(-0.01, 0.001)}, 0), ({"high": comparison(-0.01, 0.0)}, 1),
    ({"normal": comparison(0.0021, 0.01)}, 2), ({"check": comparison(0.0021, 0.01)}, 4)])
def test_each_registered_condition_can_fail_alone(change, failed):
    base = {k: comparison(-0.01, -0.001) for k in ("all", "high", "normal", "check")}
    grids = {"pct": b.GridCount(9, 6), "atr": b.GridCount(9, 6)}
    ok = [passed for *_, passed in b._conditions({**base, **change}, grids)]
    assert ok == [i != failed for i in range(5)]
    assert not b._conditions(base, {**grids, "atr": b.GridCount(9, 5)})[3][2]
