from pathlib import Path

import pytest

from market_research.rule_backtest import index_metrics, load_inputs, render_report, run
from scripts.rule_backtest import REPORT, generated_block

DATA = Path(__file__).resolve().parents[1] / "knowledge" / "data"


@pytest.fixture(scope="module")
def inputs():
    return load_inputs(DATA)


def test_report_numbers_match_knowledge_data(inputs):
    assert generated_block(REPORT.read_text(encoding="utf-8")) == render_report(inputs), (
        "knowledge/backtest-rules.md is stale: run `uv run python scripts/rule_backtest.py --write`")


def test_share_simulation_tracks_the_total_return_index(inputs):
    lump = run(inputs, "lump_sum")
    end = inputs.etf["date"].max()
    cagr, _ = index_metrics(inputs.etf["date"], inputs.etf["total_return_index"], "2005-01-01", end)
    assert abs(lump.twr_cagr - cagr) < 0.001
