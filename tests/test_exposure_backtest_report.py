from pathlib import Path

import pandas as pd
import pytest

from market_research.exposure_backtest import load_inputs, render_report, run_all
from scripts.rule_backtest import REPORT, generated_block

DATA = Path(__file__).resolve().parents[1] / "knowledge" / "data"


@pytest.fixture(scope="module")
def inputs():
    return load_inputs(DATA)


def test_exposure_report_numbers_match_knowledge_data(inputs):
    block = generated_block(REPORT.read_text(encoding="utf-8"), "exposure-backtest")
    assert block == render_report(inputs), (
        "knowledge/backtest-rules.md is stale: run `uv run python scripts/rule_backtest.py --write`"
    )


def test_00631l_snapshot_and_split_continuity(inputs):
    daily = inputs.etf_631
    assert daily["date"].min() == "2014-10-31"
    assert daily["date"].max() == "2026-11-26"
    assert inputs.splits_631["2026-03-31"] == pytest.approx(443.15 / 20.14, abs=1e-5)

    tri_24 = float(daily.loc[daily["date"] == "2026-03-24", "total_return_index"].iloc[0])
    tri_31 = float(daily.loc[daily["date"] == "2026-03-31", "total_return_index"].iloc[0])
    assert tri_31 / tri_24 == pytest.approx(19.26 / 20.14, abs=1e-5)
    assert not ((daily["date"] >= "2026-03-25") & (daily["date"] <= "2026-03-30")).any()


def test_stress_drifts_and_preregistered_verdict_directions(inputs):
    assert inputs.drifts["zero"] == 0.0
    assert inputs.drifts["2015_2023"] > 0
    assert inputs.drifts["2024_2026"] < 0

    res = run_all(inputs)
    assert res["d1"].cells[1.5].passed is True
    assert res["d1"].cells[1.25].passed is False
    assert res["d1"].passed is False
    assert res["d2"].outcome == "inconclusive"
