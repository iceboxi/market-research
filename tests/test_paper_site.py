"""#255: the paper run over real git history and fake sources, the 模擬單 page, and their degradation."""
from datetime import datetime
import json
import os
import re
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
import pytest
from pytest import approx
import yaml

from market_research import provider as provider_module
from market_research.corporate_actions import CorporateActionsUnavailable
from market_research.knowledge_site import build_knowledge_site
from market_research.paper_page import BANNER, DELETED, EDITED, HOLD_LABEL, LEVELS_LABEL, STALE, _pct
from market_research.paper_us import BARS_SOURCE, FX_SOURCE
from scripts import paper_ledger as script
from scripts.build_knowledge_site import main as build_site

ROOT = Path(__file__).resolve().parents[1]
TPE = ZoneInfo("Asia/Taipei")
NOW = datetime(2027, 1, 15, 20, 0, tzinfo=TPE)
MERGED = "2027-01-04T18:00:00+08:00"  # next TW open: 2027-01-05, after the first stress table (2026-12-10)
SESSIONS = [s.date() for s in xcals.get_calendar("XTAI").sessions_in_range("2026-12-01", "2027-01-15")]
START = SESSIONS.index(datetime(2027, 1, 5).date())
SINCE = SESSIONS[START - 10].isoformat()
DCA = {"id": "O-20261201-0050-dca", "ledger": "verified", "template": "dca", "source": "topic.md#主題",
       "signal_symbol": "0050.TW", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf", "units": 1,
       "benchmark": "0050.TW"}
SINGLE = {"id": "O-20261201-2330", "ledger": "experimental", "template": "single_leg", "source": "topic.md#理由",
          "signal_symbol": "2330.TW", "trade_symbol": "2330.TW", "stress_class": "tw_stock", "units": 1,
          "entry": {"kind": "next_open"}, "exit": {"stop": 900, "target": 1300, "max_horizon_sessions": 60},
          "benchmark": "0050.TW"}


US_SESSIONS = [s.date() for s in xcals.get_calendar("XNYS").sessions_in_range("2026-12-01", "2027-01-15")]
US_START = US_SESSIONS.index(datetime(2027, 1, 4).date())  # MERGED is 05:00 ET on 01-04, before its open
US_SINCE = US_SESSIONS[US_START - 10].isoformat()
NET = {"id": "O-20270104-net", "ledger": "experimental", "template": "single_leg", "source": "topic.md#理由",
       "signal_symbol": "NET", "trade_symbol": "NET", "stress_class": "us_stock", "units": 1,
       "entry": {"kind": "next_open"}, "exit": {"stop": 50, "max_horizon_sessions": 60}, "benchmark": "CIBR"}


class FakeUS:
    """us_fn over US_SESSIONS through 2027-01-14 (the last NYSE close before NOW): one price through the start."""

    def __init__(self, prices, fail=(), until=datetime(2027, 1, 14).date()):
        self.prices, self.fail, self.until, self.calls = prices, set(fail), until, []

    def __call__(self, symbol, since):
        self.calls.append((symbol, since.isoformat()))
        if symbol in self.fail:
            raise ValueError(f"{symbol}: Yahoo 逾時")
        before, after = self.prices[symbol]
        sessions = [s.date() for s in xcals.get_calendar("XNYS").sessions_in_range("2026-12-01", self.until)]
        rows = [(pd.Timestamp(day), *[before if i <= US_START else after] * 4)
                for i, day in enumerate(sessions) if since <= day]
        return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close"]).set_index("date"), []


def fx_30(since):
    return {day.date(): 30.0 for day in pd.bdate_range(since, "2027-01-15")}


def git(repo, *args, when=None):
    env = {**os.environ, **({"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when} if when else {})}
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True, env=env)


def commit(repo, orders, when):
    (repo / "knowledge" / "paper_orders.yaml").write_text(
        yaml.safe_dump({"orders": orders, "exclusions": [], "resumes": []}, allow_unicode=True, sort_keys=False),
        encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "orders", when=when)


def make_repo(path, orders):
    (path / "knowledge").mkdir(parents=True)
    git(path, "init", "-b", "main")
    commit(path, orders, MERGED)
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path, [DCA, SINGLE])


class FakeBars:
    """bars_fn over SESSIONS: one price per symbol through 2027-01-05, the start, and another after it."""

    def __init__(self, prices, fail=()):
        self.prices, self.fail, self.sources, self.calls = prices, set(fail), {}, []

    def __call__(self, symbol, since):
        self.calls.append((symbol, since.isoformat()))
        if symbol in self.fail:
            raise ValueError(f"{symbol}: 官方日線逾時")
        self.sources[symbol] = {"source": "fake_official"}
        before, after = self.prices[symbol]
        rows = [(pd.Timestamp(day), *[before if i <= START else after] * 4)
                for i, day in enumerate(SESSIONS) if day >= since]
        return pd.DataFrame(rows, columns=["date", "open", "high", "low", "close"]).set_index("date")


def no_actions(symbol, since):
    return []


def statuses(payload):
    return {o["id"]: (o["status"], o["reason"]) for o in payload["orders"]}


def test_a_run_on_fake_sources_writes_paper_json_and_the_page(repo, tmp_path):
    bars = FakeBars({"0050.TW": (60.0, 60.0), "2330.TW": (1000.0, 1000.0)})
    payload = script.run(repo, NOW, bars, no_actions)
    assert json.loads(json.dumps(payload, allow_nan=False))["as_of"] == "2027-01-15"
    assert statuses(payload) == {DCA["id"]: ("holding", ""), SINGLE["id"]: ("holding", "")}
    assert sorted(bars.calls) == [("0050.TW", SINCE), ("2330.TW", SINCE)]
    assert payload["sources"]["2330.TW"] == {"since": SINCE, "bars": {"source": "fake_official", "first": SINCE,
                                                                      "last": "2027-01-15"}, "actions": {"count": 0}}
    out = tmp_path / "site"
    build_knowledge_site(repo / "knowledge", out, paper=payload)
    page = (out / "paper.html").read_text(encoding="utf-8")
    for text in (BANNER, LEVELS_LABEL, SINGLE["id"], "持有", "失效：收盤 ≤ 900；目標：收盤 ≥ 1300；最長 60 個交易日",
                 "fake_official", "TaiwanStockDividend", "評估日 2027-01-15，產生於 2027-01-15 20:00（台北）",
                 "買進 0.1425%；賣出 0.1425% ＋ 證交稅（ETF 0.1%、股票 0.3%）", "零股照比例計",
                 "實驗帳本（未驗證）", "滿 180 天才算", "上櫃股票用 FinMind TaiwanStockPrice", "現金減資退還的錢",
                 "10 筆已結算才下結論（目前 0 筆）"):
        assert text in page, text
    overview = (out / "index.html").read_text(encoding="utf-8")
    assert '<a href="paper.html" aria-current="false">模擬單</a>' in overview and BANNER in overview


def test_a_failed_symbol_marks_its_orders_not_evaluated_and_the_page_still_builds(repo, tmp_path):
    def actions(symbol, since):
        if symbol == "0050.TW":
            raise CorporateActionsUnavailable("FinMind TaiwanStockDividend：HTTPStatusError：402")
        return []
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0)}, fail={"2330.TW"}), actions)
    status = statuses(payload)
    assert status[SINGLE["id"]] == ("not_evaluated", "2330.TW 沒有日線")
    assert status[DCA["id"]][0] == "not_evaluated" and "公司行動查不到" in status[DCA["id"]][1]
    assert script.summary_lines(payload) == [
        f"- 0050.TW：行情 fake_official {SINCE}～2027-01-15；公司行動 失敗（CorporateActionsUnavailable："
        "FinMind TaiwanStockDividend：HTTPStatusError：402）",
        "- 2330.TW：行情 失敗（ValueError：2330.TW: 官方日線逾時）；公司行動 0 筆"]
    build_knowledge_site(repo / "knowledge", tmp_path / "site", paper=payload)
    page = (tmp_path / "site" / "paper.html").read_text(encoding="utf-8")
    assert "無法評估" in page and "失敗：ValueError：2330.TW: 官方日線逾時" in page
    assert script.summary_lines({"sources": {}, "history_warnings": ["abc1234：YAMLError"]}) == [
        "- 略過讀不到 paper_orders.yaml 的 commit：abc1234：YAMLError"]


def test_an_empty_frame_is_a_failed_symbol_not_an_empty_series():
    bars, _, sources = script.fetch({"2330.TW": datetime(2027, 1, 5).date()}, lambda symbol, since: pd.DataFrame(),
                                    no_actions)
    assert bars == {} and sources["2330.TW"]["bars"] == {"error": f"ValueError：2330.TW 沒有 {SINCE} 以後的日線"}


def row_cells(page, order_id):
    row = re.search(rf'<tr id="{order_id}">(.*?)</tr>', page).group(1)
    return [re.sub(r"<[^>]+>", "", cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row)]


def test_a_closed_stock_order_shows_its_exit_and_the_same_stock_hold_benchmark(tmp_path):
    repo = make_repo(tmp_path, [DCA, {**SINGLE, "exit": {**SINGLE["exit"], "target": 1040}}])
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0), "2330.TW": (1000.0, 1050.0)}), no_actions)
    entry = next(o for o in payload["orders"] if o["id"] == SINGLE["id"])
    hold = next(b["ret"] for b in entry["result"]["benchmarks"] if b["name"] == "hold:2330.TW")
    page = build_and_read(repo, payload)
    assert f'<th class="num">{HOLD_LABEL}</th>' in page and "（目前 1 筆）" in page
    cells = row_cells(page, SINGLE["id"])
    exit_day = SESSIONS[START + 1].isoformat()
    assert (cells[3], cells[8], cells[9], cells[10]) == ("已平倉", "—", _pct(hold), f"{exit_day} 達到目標")
    assert hold > 0.04 and cells[7] != cells[9]  # the 0050 leg stayed flat; a TW order has no sector ETF
    assert row_cells(page, DCA["id"])[9] == "—"  # dca has no same-stock leg


def test_an_order_edited_after_merge_is_replayed_as_first_registered(repo):
    commit(repo, [DCA, {**SINGLE, "exit": {**SINGLE["exit"], "stop": 990}}], "2027-01-06T18:00:00+08:00")
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0), "2330.TW": (1000.0, 950.0)}), no_actions)
    entry = next(o for o in payload["orders"] if o["id"] == SINGLE["id"])
    assert (entry["edited"], entry["status"], entry["order"]["exit"]["stop"]) == (True, "holding", 900)
    page = build_and_read(repo, payload)
    assert EDITED in page and "失效：收盤 ≤ 900" in page


def test_a_run_during_the_session_stops_at_the_previous_close(repo):
    bars = FakeBars({"0050.TW": (60.0, 60.0), "2330.TW": (1000.0, 1000.0)})
    payload = script.run(repo, datetime(2027, 1, 15, 13, 45, tzinfo=TPE), bars, no_actions)
    assert payload["as_of"] == SESSIONS[-2].isoformat()
    assert {p["date"] for ledger in payload["ledgers"] for p in ledger["nav"]} <= set(day.isoformat()
                                                                                      for day in SESSIONS[:-1])


def test_a_us_order_runs_on_yahoo_bars_and_twd_x_and_shows_its_us_benchmarks(tmp_path):
    repo = make_repo(tmp_path, [DCA, NET])
    us = FakeUS({"NET": (100.0, 120.0), "SPY": (100.0, 101.0), "CIBR": (100.0, 95.0)})
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0)}), no_actions, (), us, fx_30)
    assert statuses(payload)[NET["id"]] == ("holding", "")
    assert sorted(us.calls) == [("CIBR", US_SINCE), ("NET", US_SINCE), ("SPY", US_SINCE)]
    assert payload["fx"] == {"since": US_SINCE, "source": FX_SOURCE, "first": US_SINCE, "last": "2027-01-14"}
    assert payload["sources"]["NET"]["bars"] == {"source": BARS_SOURCE, "first": US_SINCE, "last": "2027-01-14"}
    experimental = payload["ledgers"][1]
    assert experimental["start"] == "2027-01-05"  # bought on the evening of 01-04, after its TW close
    assert experimental["nav"][-1]["nav"] == approx(1_000_000 - 100_000 + 120_000)  # TWD=X flat at 30
    assert f"- TWD=X：{FX_SOURCE} {US_SINCE}～2027-01-14" in script.summary_lines(payload)
    page = build_and_read(repo, payload)
    cells = row_cells(page, NET["id"])
    assert (cells[6], cells[7], cells[8], cells[9]) == ("+20.00%", "+1.00%", "CIBR -5.00%", "+20.00%")
    assert BARS_SOURCE in page and "<td>TWD=X</td>" in page and "美股：手續費 0%" in page


def test_the_page_names_the_days_a_symbol_has_no_bar(tmp_path):
    repo = make_repo(tmp_path, [DCA, NET])
    full = FakeUS({"NET": (100.0, 120.0), "SPY": (100.0, 101.0), "CIBR": (100.0, 95.0)})
    gone = {"NET": US_SESSIONS[US_START + 2:US_START + 4], "SPY": US_SESSIONS[US_START + 3:US_START + 4]}

    def us(symbol, since):
        bars, actions = full(symbol, since)
        return bars.drop([pd.Timestamp(day) for day in gone.get(symbol, [])]), actions

    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0)}), no_actions, (), us, fx_30)
    assert json.loads(json.dumps(payload))["orders"][1]["missing_bars"][0] == {
        "symbol": "NET", "dates": [day.isoformat() for day in gone["NET"]]}
    page = build_and_read(repo, payload)
    a, b = gone["NET"]
    assert row_cells(page, NET["id"])[10] == f"NET 缺 {a}、{b} 日線；SPY 缺 {b} 日線"
    assert row_cells(page, DCA["id"])[10] == ""


def test_a_missing_rate_skips_one_ledger_day_and_the_page_shows_the_last_evaluated_one(tmp_path):
    repo = make_repo(tmp_path, [NET])
    us = FakeUS({"NET": (100.0, 120.0), "SPY": (100.0, 100.0), "CIBR": (100.0, 100.0)})

    def gap(since):
        return {day: rate for day, rate in fx_30(since).items() if day != datetime(2027, 1, 6).date()}
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0)}), no_actions, (), us, gap)
    ledger = payload["ledgers"][1]
    assert [p["date"] for p in ledger["nav"] if p["nav"] is None] == ["2027-01-07"]  # stands on NYSE 01-06
    assert ledger["metrics"]["as_of"] == "2027-01-15"
    page = build_and_read(repo, payload)
    assert "1,020,000</div><div class=\"sub\">2027-01-15 收盤" in page
    assert f"1 天無法評估，最近 2027-01-07：{NET['id']}：TWD=X 2027-01-06 沒有匯率" in page


def test_a_weekend_run_holds_us_orders_at_the_last_nyse_close_before_the_tw_evaluation_day(tmp_path):
    repo = make_repo(tmp_path, [NET])
    saturday = datetime(2027, 1, 16, 12, 0, tzinfo=TPE)  # NYSE 01-15 closed at 05:00 today; TW stands on 01-15
    us = FakeUS({"NET": (100.0, 120.0), "SPY": (100.0, 100.0), "CIBR": (100.0, 100.0)},
                until=datetime(2027, 1, 15).date())
    payload = script.run(repo, saturday, FakeBars({"0050.TW": (60.0, 60.0)}), no_actions, (), us, fx_30)
    net = next(o for o in payload["orders"] if o["id"] == NET["id"])
    assert payload["as_of"] == "2027-01-15" and net["result"]["positions"][-1]["date"] == "2027-01-14"
    assert payload["sources"]["NET"]["bars"]["last"] == "2027-01-14"


def test_a_failed_twd_x_leaves_the_us_order_priced_in_dollars_and_the_ledger_not_evaluated(tmp_path):
    repo = make_repo(tmp_path, [NET])

    def no_fx(since):
        raise ValueError("TWD=X: Yahoo 逾時")
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0)}), no_actions, (),
                         FakeUS({"NET": (100.0, 120.0), "SPY": (100.0, 100.0), "CIBR": (100.0, 100.0)}), no_fx)
    assert statuses(payload)[NET["id"]] == ("holding", "")
    assert {p["not_evaluated"] for p in payload["ledgers"][1]["nav"]} == {f"{NET['id']}：TWD=X 查不到：TWD=X: Yahoo 逾時"}
    assert payload["fx"] == {"since": US_SINCE, "error": "ValueError：TWD=X: Yahoo 逾時"}
    assert "失敗：ValueError：TWD=X: Yahoo 逾時" in build_and_read(repo, payload)


def test_a_deleted_order_is_shown_and_still_counted(repo):
    commit(repo, [DCA], "2027-01-06T18:00:00+08:00")
    payload = script.run(repo, NOW, FakeBars({"0050.TW": (60.0, 60.0), "2330.TW": (1000.0, 950.0)}), no_actions)
    entry = next(o for o in payload["orders"] if o["id"] == SINGLE["id"])
    assert (entry["deleted"], entry["status"]) == (True, "holding")
    experimental = payload["ledgers"][1]
    assert experimental["nav"][-1]["nav"] < 1_000_000 - 4_000  # the deleted order's −5% stays in the ledger
    page = build_and_read(repo, payload)
    assert DELETED in page


def test_a_resume_merged_before_any_order_starts_does_not_fail_the_run(tmp_path):
    (tmp_path / "knowledge").mkdir()
    git(tmp_path, "init", "-b", "main")
    (tmp_path / "knowledge" / "paper_orders.yaml").write_text(yaml.safe_dump(
        {"orders": [], "exclusions": [], "resumes": [{"id": "R-20270104-experimental", "ledger": "experimental",
                                                      "reason": "測試", "policy": "risk-policy.md#風險預算"}]},
        allow_unicode=True), encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-m", "resume", when=MERGED)
    payload = script.run(tmp_path, NOW, FakeBars({}), no_actions)
    assert payload["as_of"] == "2027-01-15" and payload["orders"] == []


def build_and_read(repo, payload):
    out = repo / "_site"
    build_knowledge_site(repo / "knowledge", out, paper=payload)
    return (out / "paper.html").read_text(encoding="utf-8")


def test_a_failed_run_writes_a_failed_receipt_and_the_site_degrades(tmp_path, monkeypatch):
    class Unreachable:
        def unscheduled_closures(self, market, now):
            raise RuntimeError("證交所休市公告逾時")
    monkeypatch.setattr(provider_module, "RoutedDailyProvider", Unreachable)
    out = tmp_path / "output"
    out.mkdir()
    (out / "paper.json").write_text('{"schema": 1}', encoding="utf-8")  # an earlier run's file
    assert script.main(["--out", str(out)]) == 1
    receipt = json.loads((out / "paper_receipt.json").read_text(encoding="utf-8"))
    assert receipt == {"status": "failed", "error_type": "RuntimeError", "reason": "證交所休市公告逾時"}
    assert not (out / "paper.json").exists()
    site = tmp_path / "site"
    assert build_site(["--src", str(ROOT / "knowledge"), "--out", str(site), "--paper", str(out / "paper.json")]) == 0
    page = (site / "paper.html").read_text(encoding="utf-8")
    assert BANNER in page and STALE in page
    assert (site / "index.html").exists() and (site / "predictions.html").exists() and (site / "risk-policy.html").exists()


def test_the_workflow_runs_the_paper_step_without_new_writes_and_never_blocks_the_site():
    workflow = yaml.safe_load((ROOT / ".github/workflows/knowledge-site.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read", "issues": "write"}
    assert workflow[True]["schedule"] == [{"cron": "40 7 * * 1-5"}]  # YAML 1.1 reads `on:` as True
    steps = workflow["jobs"]["build"]["steps"]
    checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0  # a shallow clone would give every order today's First seen
    names = [step.get("name") for step in steps]
    paper = steps[names.index("Replay paper orders")]
    assert "scripts.paper_ledger --out output" in paper["run"] and paper["if"] == "always()"
    assert "env" not in paper  # no token: the run reads public sources only
    sync, build = steps[names.index("Sync prediction review Issue and scorecard page")], steps[names.index("Build knowledge site")]
    assert names.index(sync["name"]) < names.index("Replay paper orders") < names.index("Build knowledge site")
    assert "--paper output/paper.json" in build["run"] and build["if"] == "always()"
    assert steps[names.index("Upload knowledge site for Pages")]["if"].startswith("always()")
    assert workflow["jobs"]["pages"]["if"].startswith("always()")
    assert set(workflow["jobs"]) == {"build", "pages"}
