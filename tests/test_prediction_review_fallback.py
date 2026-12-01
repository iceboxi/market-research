"""#221: the review's TAIEX bars fall back to FinMind as a whole frame, load once per run, and say so."""
from datetime import date, datetime

import exchange_calendars as xcals
import httpx
import pandas as pd
import pytest

from market_research.knowledge_views import overview_html, predictions_html
from market_research.prediction_review import base_rate_since
from market_research.provider import RoutedDailyProvider
from market_research.tpex import FinMindTaiexDailyProvider
from market_research.twse import COLUMNS, TAIEX, TWSE_INDEX_URL, TwseIndexProvider
from scripts.prediction_review import ReviewBars, attach_base_rates, dashboard_payload, sync
from tests.test_prediction_review import FakeSink
from tests.test_prediction_review_results import RUN_URL, SEEN, WEEKLY, entry

# 12/02 is still trading at 10:00, so 12/01 is the latest completed session.
NOW = datetime.fromisoformat("2026-12-02T10:00:00+08:00")
SESSIONS = [s.date() for s in xcals.get_calendar("XTAI").sessions_in_range("2026-09-01", "2026-12-02")]
CLOSES = [40000.0 + 10 * i for i in range(len(SESSIONS))]  # rising: the weekly return claim hits
TWSE_SOURCE = "twse_mi_5mins_hist_index_with_fmtqik_volume"
FINMIND_SOURCE = "finmind_taiwan_stock_price_taiex"
HELD = entry("P-20261117-30000", {"kind": "held", "symbol": TAIEX, "op": ">", "level": 30000.0,
                                  "basis": "intraday"}, 21)
DUE_1201 = entry("P-20261117-1201", {"kind": "close_at_check", "symbol": TAIEX, "op": ">", "level": 1.0}, 10)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr("market_research.twse.time.sleep", lambda seconds: None)


def frame(closes=CLOSES, days=SESSIONS):
    n = len(closes)
    return pd.DataFrame({"open": closes, "high": [c + 50 for c in closes], "low": [c - 50 for c in closes],
                         "close": closes, "volume": [1] * n, "adj_close": [float("nan")] * n,
                         "execution_open": closes, "reference_price": [closes[0], *closes[:-1]]},
                        index=pd.Index(days[:n], name="date"))[COLUMNS]


class Recorded:
    """A TWSE index provider double that returns one frame and records each load."""

    def __init__(self, bars):
        self.bars, self.source, self.calls = bars, TWSE_SOURCE, []

    def load(self, symbol, period="1y"):
        self.calls.append((symbol, period))
        return self.bars


def twse_timing_out(calls):
    def get(url, **kwargs):
        calls.append((url, kwargs["params"]["date"]))
        raise httpx.ReadTimeout("The read operation timed out", request=httpx.Request("GET", url))
    return TwseIndexProvider(get=get, today=NOW.date(), request_pause_seconds=0)


def finmind(calls, closes=CLOSES, days=SESSIONS, lows=None, status=200):
    lows = lows or [c - 50 for c in closes]

    def get(url):
        calls.append(url)
        if status != 200:
            return {"status": status, "msg": "Requests reach the upper limit."}
        return {"status": 200, "msg": "success", "data": [
            {"date": d.isoformat(), "stock_id": TAIEX, "Trading_Volume": 12_000_000_000, "Trading_money": 1,
             "open": c, "max": c + 50, "min": low, "close": c, "spread": 0.0, "Trading_turnover": 1}
            for d, c, low in zip(days, closes, lows)]}
    return FinMindTaiexDailyProvider(get=get, today=NOW.date())


def review(entries, index, fallback):
    bars_fn = ReviewBars(RoutedDailyProvider(taiwan_index=index), NOW, fallbacks={TAIEX: fallback})
    sink = FakeSink()
    result = sync(sink, entries, {e["id"]: SEEN for e in entries}, NOW, run_id="1",
                  run_url=RUN_URL.format(1), bars_fn=bars_fn)
    payload = dashboard_payload(result, NOW, bars_fn, {}, run_url=RUN_URL.format(1))
    body = next(iter(sink.issues.values()))["body"]
    return {r["id"]: r for r in result["records"]}, payload, body, result


def overview(payload):
    return overview_html({}, payload, {}, {}, [])


def test_twse_bars_are_judged_once_per_run_and_finmind_is_never_asked():
    twse, asked = Recorded(frame()), []
    records, payload, body, result = review([WEEKLY, HELD], twse, finmind(asked))
    assert records["W-20261117-taiex"]["status"] == "hit"
    assert records["P-20261117-30000"]["status"] == "pending"
    assert twse.calls == [(TAIEX, "3mo")]  # the judgments and the snapshot share one load
    assert asked == []
    assert payload["snapshot"][TAIEX]["source"] == TWSE_SOURCE
    assert "fallback_reason" not in payload["snapshot"][TAIEX]
    assert result["sources"] == {TAIEX: {"source": TWSE_SOURCE}}
    assert "行情取得失敗" not in body and "備援" not in body
    page = overview(payload)
    assert "沒有取得" not in page and "FinMind 備援" not in page


def test_a_twse_timeout_switches_the_whole_frame_to_finmind_and_says_so():
    twse_calls, asked = [], []
    records, payload, body, result = review([WEEKLY, HELD], twse_timing_out(twse_calls), finmind(asked))
    assert twse_calls == [(TWSE_INDEX_URL, "20260901")] * 3  # stops at the first failed month
    assert asked == ["https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockPrice"
                     "&data_id=TAIEX&start_date=2026-09-01"]
    weekly = records["W-20261117-taiex"]
    assert (weekly["status"], weekly["start_close"]) == ("hit", CLOSES[SESSIONS.index(date(2026, 11, 17))])
    reason = "ValueError：TWSE TAIEX: failed months: 2026-09-01: MI_5MINS_HIST The read operation timed out"
    assert payload["snapshot"][TAIEX]["source"] == FINMIND_SOURCE
    assert payload["snapshot"][TAIEX]["fallback_reason"] == reason
    assert result["sources"][TAIEX] == {"source": FINMIND_SOURCE, "fallback_reason": reason}
    assert f"TAIEX 行情改用備援 `{FINMIND_SOURCE}`（證交所失敗：{reason}）。" in body
    page = overview(payload)
    assert "FinMind 備援" in page and "沒有取得" not in page


def test_finmind_bars_of_the_unfinished_session_are_never_used():
    # A 12/02 low of 20,000 would break the held 30,000 line if the open session counted.
    lows = [c - 50 for c in CLOSES[:-1]] + [20000.0]
    records, payload, _, _ = review([HELD], twse_timing_out([]), finmind([], lows=lows))
    assert records["P-20261117-30000"]["status"] == "pending"
    assert payload["snapshot"][TAIEX]["date"] == "2026-12-01"


def test_finmind_missing_the_check_session_leaves_that_prediction_not_evaluated():
    through_1130 = SESSIONS[:SESSIONS.index(date(2026, 12, 1))]
    records, _, _, _ = review([WEEKLY, DUE_1201], twse_timing_out([]),
                              finmind([], closes=CLOSES[:len(through_1130)], days=through_1130))
    assert records["W-20261117-taiex"]["status"] == "hit"
    due = records["P-20261117-1201"]
    assert due["status"] == "not_evaluated" and due["reason"] == "缺 2026-12-01 以前的行情（最新 2026-11-30）"


def test_both_sources_failing_are_tried_once_and_no_prediction_counts_as_a_miss():
    twse_calls, asked = [], []
    records, payload, body, _ = review([WEEKLY, HELD], twse_timing_out(twse_calls), finmind(asked, status=402))
    assert len(twse_calls) == 3 and len(asked) == 1  # the snapshot reuses the failure
    weekly, held = records["W-20261117-taiex"], records["P-20261117-30000"]
    assert weekly["status"] == "not_evaluated" and held["status"] == "pending"
    assert weekly["source_error"] == held["source_error"]
    assert weekly["source_error"].startswith("ValueError：TWSE TAIEX: failed months: 2026-09-01")
    assert f"；備援 {FINMIND_SOURCE}：ValueError：FinMind TaiwanStockPrice TAIEX: invalid response shape" \
        in weekly["source_error"]
    assert payload["snapshot"][TAIEX]["status"] == "not_evaluated"
    assert "**TAIEX 行情取得失敗，這次沒有重新判定**" in body
    for page in (overview(payload), predictions_html(payload, {}, None)):
        assert '<div class="todo warn">加權指數行情沒有取得，這次沒有重新判定' in page
        assert "還沒有判定的預測。" not in page


def test_base_rates_load_history_once_per_symbol_from_the_earliest_start():
    asked = []

    def history_fn(symbol, since):
        asked.append((symbol, since))
        return frame()
    claim = {"kind": "held", "symbol": TAIEX, "op": ">", "level": 30000.0, "basis": "intraday"}
    records = [{"id": pid, "status": "hit", "claim": claim, "horizon_sessions": 5, "start_session": start}
               for pid, start in (("A", "2026-12-01"), ("B", "2026-11-17"))]
    rates = attach_base_rates(records, {}, history_fn)
    assert asked == [(TAIEX, base_rate_since(date(2026, 11, 17)))]
    assert set(rates) == {"A", "B"}


def test_the_finmind_taiex_provider_serves_only_the_index():
    with pytest.raises(ValueError, match="supports TAIEX"):
        finmind([]).load("2330.TW", "3mo")


def test_a_failed_wider_load_keeps_the_bars_already_in_use():
    class NarrowOnly(Recorded):
        def load(self, symbol, period="1y"):
            self.calls.append((symbol, period))
            if period != "3mo":
                raise ConnectionError("TWSE 連線中斷")
            return self.bars
    twse = NarrowOnly(frame())
    bars_fn = ReviewBars(RoutedDailyProvider(taiwan_index=twse), NOW)
    narrow = bars_fn(TAIEX, date(2026, 11, 17))
    with pytest.raises(ConnectionError):
        bars_fn(TAIEX, date(2026, 1, 5))
    assert bars_fn(TAIEX, date(2026, 11, 17)) is narrow
    assert twse.calls == [(TAIEX, "3mo"), (TAIEX, "1y")]
