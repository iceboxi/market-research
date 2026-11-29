"""#211: the dashboard data the review run publishes for the knowledge site."""
from datetime import date
import json

import pytest

from market_research.prediction_review import attach_distances, snapshot
from scripts.prediction_review import dashboard_payload
from tests.test_prediction_review_results import SESSIONS, WEEKLY, at, bars, entry, run

FLAT = [100.0] * len(SESSIONS)
DASHBOARDS = {"memory.md": {"as_of": "2026-11-13", "summary": "s", "rules": [],
                            "watch": [{"symbol": "8299.TWO", "name": "群聯", "stance": "觀望"}]}}


def flat_bars(n):
    return bars(FLAT[:n], lows=[99.0] * n, highs=[101.0] * n, dates=SESSIONS * 2)


def test_snapshot_isolates_a_failed_symbol_and_keeps_atr_to_the_index():
    long_dates = [f"2026-10-{d:02d}" for d in range(1, 31)][:20]
    index = bars([100.0] * 19 + [102.0], lows=[99.0] * 20, highs=[101.0] * 19 + [103.0], dates=long_dates)

    def bars_fn(symbol, since):
        if symbol == "8299.TWO":
            raise ConnectionError("FinMind 402")
        return index
    public, frames = snapshot({"TAIEX", "8299.TWO", "2408.TW"}, bars_fn, date(2026, 10, 1))
    assert public["8299.TWO"] == {"status": "not_evaluated", "reason": "ConnectionError：FinMind 402"}
    taiex = public["TAIEX"]
    assert (taiex["date"], taiex["close"], taiex["prev_close"]) == ("2026-10-20", 102.0, 100.0)
    assert taiex["change_pct"] == pytest.approx(2.0)
    # 13 bars with TR 2, the last with TR max(103-99, |103-100|, |99-100|) = 4.
    assert taiex["atr14"] == pytest.approx((13 * 2 + 4) / 14, abs=1e-4)
    assert "atr14" not in public["2408.TW"]
    assert set(frames) == {"TAIEX", "2408.TW"}


def test_atr_needs_fifteen_bars():
    public, _ = snapshot({"TAIEX"}, lambda s, since: flat_bars(10), date(2026, 11, 1))
    assert public["TAIEX"]["atr14"] is None and public["TAIEX"]["close"] == 100.0


def test_distances_cover_each_pending_price_kind():
    public = {"TAIEX": {"status": "available", "close": 40000.0}}
    records = [
        {"status": "pending", "claim": {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 36000,
                                         "basis": "intraday"}},
        {"status": "pending", "claim": {"kind": "range", "symbol": "TAIEX", "low": 38000, "high": 42000}},
        {"status": "pending", "claim": {"kind": "close_at_check", "symbol": "TAIEX", "op": ">", "level": 44000}},
        {"status": "pending", "start_session": "2026-11-17",
         "claim": {"kind": "return", "symbol": "TAIEX", "op": ">", "threshold_pct": 5}},
        {"status": "pending", "claim": {"kind": "manual", "text": "t"}},
        {"status": "hit", "claim": {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 1, "basis": "close"}},
    ]
    frame = bars([40000.0, 38000.0, 41000.0])  # 11/16, 11/17 (start), 11/18
    attach_distances(records, public, {"TAIEX": frame})
    assert records[0]["levels"] == [{"role": "level", "price": 36000.0, "distance_pct": -10.0}]
    assert [lv["distance_pct"] for lv in records[1]["levels"]] == [-5.0, 5.0]
    assert records[2]["levels"][0]["distance_pct"] == pytest.approx(10.0)
    assert records[3]["levels"] == [{"role": "threshold", "price": 39900.0, "distance_pct": -0.25}]
    assert "levels" not in records[4] and "levels" not in records[5]


def test_payload_is_json_with_the_snapshot_and_the_review_records():
    held = entry("P-20261117-37837", {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 37000.0,
                                      "basis": "intraday"}, 10)
    frames = {"TAIEX": bars([40000.0, 40092.11, 40500.0, 40300.0])}
    _, result, records, _ = run([held, WEEKLY], at("2026-11-19"), frames)
    asked = []

    def bars_fn(symbol, since):
        asked.append(symbol)
        return frames["TAIEX"] if symbol == "TAIEX" else bars([1400.0, 1420.0])
    payload = json.loads(json.dumps(dashboard_payload(result, at("2026-11-19"), bars_fn, DASHBOARDS,
                                                      run_url="https://example.invalid/run/1")))
    assert sorted(asked) == ["8299.TWO", "TAIEX"]
    assert payload["snapshot"]["TAIEX"]["close"] == 40300.0
    assert payload["snapshot"]["8299.TWO"]["change_pct"] == pytest.approx(1.4286, abs=1e-4)
    pending = {r["id"]: r for r in payload["records"]}["P-20261117-37837"]
    assert pending["status"] == "pending"
    assert pending["levels"][0]["distance_pct"] == pytest.approx((37000 / 40300 - 1) * 100, abs=1e-4)
    assert payload["as_of"] == "2026-11-19" and payload["run_url"] == "https://example.invalid/run/1"
    assert {"scorecard", "range_coverage", "weekly_reminder"} <= set(payload)
