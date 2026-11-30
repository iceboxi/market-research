from datetime import date, timedelta
from pathlib import Path

import pytest

from market_research.fixed_standard_backtest import load_inputs, quarterly_roe, render_report, valuation
from scripts.rule_backtest import REPORT, generated_block

DATA = Path(__file__).resolve().parents[1] / "knowledge" / "data"


@pytest.fixture(scope="module")
def inputs():
    return load_inputs(DATA)


def test_report_numbers_match_knowledge_data(inputs):
    block = generated_block(REPORT.read_text(encoding="utf-8"), "fixed-standard-backtest")
    assert block == render_report(inputs), (
        "knowledge/backtest-rules.md is stale: run `uv run python scripts/rule_backtest.py --write`")


@pytest.mark.parametrize("symbol,base,bear", [("2408", 164.2, 100.0), ("2344", 63.1, 41.4), ("8299", 1637.5, 1095.7)])
def test_per_share_valuation_matches_memory_md_on_2026_11_12(inputs, symbol, base, bear):
    # memory.md used Q3 2026 results published before the 11/14 deadline, so the quarters are given here.
    stock, t = inputs.stocks[symbol], date(2026, 11, 12)
    roe = quarterly_roe(stock, "per_share")
    quarters = sorted(q for q in roe if q <= date(2026, 9, 30))[-20:]
    pbr = stock.daily["pbr"][stock.daily["pbr"] > 0]
    window = pbr[(pbr.index >= t - timedelta(days=5 * 365 + 1)) & (pbr.index <= t)]
    got = valuation(stock.daily.at[t, "close"], stock.daily.at[t, "pbr"], window.to_numpy(),
                    [roe[q] for q in quarters])
    assert (round(got[0], 1), round(got[1], 1)) == (base, bear)


def test_total_roe_avoids_the_2014_reduction_break(inputs):
    stock, q = inputs.stocks["2408"], date(2014, 6, 30)
    assert quarterly_roe(stock, "total")[q] == pytest.approx(0.250, abs=0.001)
    assert quarterly_roe(stock, "per_share")[q] == pytest.approx(3.79, abs=0.01)
