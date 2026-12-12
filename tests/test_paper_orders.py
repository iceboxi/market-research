"""#250: the paper order book's format, knowledge references, history and PR guard."""
import copy
from datetime import date, datetime
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from market_research import paper_orders
from market_research.paper_orders import (
    STRESS_CLASSES, STRESS_LOSS, PaperBook, PaperOrderError, guard_changes, load_orders, order_history,
    parse_book, start_session, stress_loss,
)
from scripts.paper_orders_guard import run_guard

ROOT = Path(__file__).resolve().parents[1]
TOPIC = """---
dashboard:
  as_of: 2026-12-12
  summary: 測試
  rules:
    - name: 生效規則
      state: active
    - name: 停用規則
      state: inactive
---
# 主題

## 理由（2026-12-15）

說明。
"""
POLICY = "# 風險政策\n\n## 風險預算\n\n說明。\n"
SINGLE = {
    "id": "O-20261215-taiex-touch", "ledger": "experimental", "template": "single_leg",
    "source": "topic.md#理由2026-12-15", "rule": {"file": "topic.md", "name": "生效規則"},
    "signal_symbol": "TAIEX", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf", "units": 1,
    "entry": {"kind": "touch", "op": "<=", "level": 39385, "valid_sessions": 10},
    "exit": {"stop": 35442, "target": 45000, "max_horizon_sessions": 60}, "benchmark": "0050.TW",
}
DCA = {
    "id": "O-20261215-0050-dca", "ledger": "verified", "template": "dca", "source": "topic.md#主題",
    "signal_symbol": "0050.TW", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf", "units": 1,
    "benchmark": "0050.TW",
}
US = {
    "id": "O-20261215-net", "ledger": "experimental", "template": "single_leg", "source": "topic.md#理由2026-12-15",
    "signal_symbol": "NET", "trade_symbol": "NET", "stress_class": "us_stock", "units": 1,
    "entry": {"kind": "next_open"}, "exit": {"stop": 150, "max_horizon_sessions": 60}, "benchmark": "CIBR",
}
RESUME = {"id": "R-20270301-experimental", "ledger": "experimental", "reason": "壓力損失表已重新檢查",
          "policy": "risk-policy.md#風險預算"}


@pytest.fixture
def knowledge(tmp_path):
    folder = tmp_path / "knowledge"
    folder.mkdir()
    (folder / "topic.md").write_text(TOPIC, encoding="utf-8")
    (folder / "risk-policy.md").write_text(POLICY, encoding="utf-8")
    return folder


def write_book(folder, orders=(), exclusions=(), resumes=()):
    path = folder / "paper_orders.yaml"
    path.write_text(yaml.safe_dump({"orders": list(orders), "exclusions": list(exclusions),
                                    "resumes": list(resumes)}, allow_unicode=True), encoding="utf-8")
    return path


def load(folder, *args, **kwargs):
    return load_orders(write_book(folder, *args, **kwargs), folder)


def changed(base, path, value):
    """A copy of `base` with the dotted `path` set to `value` (None removes it)."""
    order = copy.deepcopy(base)
    *parents, last = path.split(".")
    target = order
    for key in parents:
        target = target[key]
    if value is None:
        target.pop(last)
    else:
        target[last] = value
    return order


# ---------------------------------------------------------------- format

def test_real_book_follows_the_format():
    book = load_orders(ROOT / "knowledge" / "paper_orders.yaml", ROOT / "knowledge")
    assert {item["rule"]["name"] for item in book.exclusions} == {"高波動事件後首日不追開盤", "00631L 不攤平"}
    assert all(item["reason"].strip() for item in book.exclusions)


def test_valid_orders_and_resume_load(knowledge):
    book = load(knowledge, [SINGLE, DCA], resumes=[RESUME])
    assert [order["id"] for order in book.orders] == [SINGLE["id"], DCA["id"]]
    assert book.resumes == (RESUME,)


@pytest.mark.parametrize("order, message", [
    (changed(SINGLE, "exit.stop", None), "exit 要有 stop"),
    (changed(SINGLE, "exit.max_horizon_sessions", None), "max_horizon_sessions"),
    (changed(SINGLE, "entry.valid_sessions", None), "touch 的 entry 欄位"),
    (changed(SINGLE, "entry.kind", "limit"), "entry.kind"),
    (changed(SINGLE, "entry.op", "<"), "entry.op"),
    (changed(SINGLE, "entry.valid_sessions", 0), "valid_sessions 要是 1–252"),
    (changed(SINGLE, "exit.stop", float("nan")), "exit.stop 要是大於 0 的有限數字"),
    (changed(SINGLE, "exit.target", float("inf")), "exit.target 要是大於 0 的有限數字"),
    (changed(SINGLE, "entry.level", float("nan")), "entry.level 要是大於 0 的有限數字"),
    (changed(SINGLE, "id", "O-20261215-x\n"), "id 格式是 O-YYYYMMDD-slug"),
    (changed(SINGLE, "trade_symbol", "0050.TW\n"), "trade_symbol 要是台股代號"),
    (changed(SINGLE, "exit.target", 30000), "stop 要低於 exit.target"),
    (changed(SINGLE, "entry.level", 35000), "stop < entry.level < target"),
    (changed(SINGLE, "entry", None), "single_leg 要寫 entry"),
    (changed(SINGLE, "units", 2), "units 固定是 1"),
    (changed(SINGLE, "units", True), "units 固定是 1"),
    (changed(SINGLE, "ledger", "verified"), "verified 帳本只收 template: dca"),
    (changed(SINGLE, "trade_symbol", "TAIEX"), "加權指數不能成交"),
    (changed(SINGLE, "signal_symbol", "NVDA"), "signal_symbol 和 trade_symbol 要在同一個市場"),
    (changed(SINGLE, "signal_symbol", "nvda"), "signal_symbol 要是TAIEX、台股代號或美股代號"),
    (changed(SINGLE, "benchmark", "SPY"), "benchmark 是 0050.TW"),
    (changed(SINGLE, "id", "O-20261341-x"), "不是有效日期"),
    (changed(SINGLE, "id", "P-20261215-x"), "id 格式是 O-YYYYMMDD-slug"),
    (changed(SINGLE, "note", "多的欄位"), "不認得的欄位"),
    (changed(SINGLE, "close_event", {"reason": "x", "date": "2026-12-20"}), "close_event 只寫 reason"),
    (changed(DCA, "entry", {"kind": "next_open"}), "dca 每月第一個交易日開盤投入"),
    (changed(DCA, "signal_symbol", "TAIEX"), "signal_symbol 要和 trade_symbol 相同"),
    (changed(DCA, "ledger", "experimental"), "experimental 帳本只收 template: single_leg"),
    (changed(DCA, "close_event", {"reason": "停止定期定額"}), "dca 沒有提前平倉"),
])
def test_malformed_order_names_the_fix(knowledge, order, message):
    with pytest.raises(PaperOrderError, match=re.escape(message)):
        load(knowledge, [order], exclusions=[{"rule": {"file": "topic.md", "name": "生效規則"}, "reason": "測試"}])


@pytest.mark.parametrize("order, message", [
    (changed(SINGLE, "stress_class", "tw_bond"), "stress_class 要是"),
    (changed(SINGLE, "trade_symbol", "2330.TW"), "2330.TW 是個股，stress_class tw_index_etf 對不上"),
    (changed(changed(SINGLE, "trade_symbol", "00631L.TW"), "stress_class", "tw_stock"), "是ETF"),
    (changed(SINGLE, "trade_symbol", "00631L.TW"), "00631L.TW 是兩倍槓桿 ETF，stress_class tw_index_etf 對不上"),
    (changed(SINGLE, "stress_class", "tw_2x_etf"), "0050.TW 是非槓桿 ETF，stress_class tw_2x_etf 對不上"),
    (changed(SINGLE, "trade_symbol", "00632R.TW"), "反向（R）等於做空"),
])
def test_stress_class_must_be_in_the_table_and_fit_the_symbol(knowledge, order, message):
    with pytest.raises(PaperOrderError, match=re.escape(message)):
        load(knowledge, [order])


def test_us_orders_load_with_us_classes_and_any_us_benchmark(knowledge):
    spy = changed(changed(changed(changed(US, "id", "O-20261215-spy"), "trade_symbol", "SPY"), "signal_symbol", "SPY"),
                  "stress_class", "us_index_etf")
    book = load(knowledge, [US, changed(spy, "benchmark", "SPY"),
                            changed(changed(US, "id", "O-20261215-brk"), "trade_symbol", "BRK-B")],
                exclusions=[{"rule": {"file": "topic.md", "name": "生效規則"}, "reason": "測試"}])
    assert [o["trade_symbol"] for o in book.orders] == ["NET", "SPY", "BRK-B"]


@pytest.mark.parametrize("order, message", [
    (changed(US, "stress_class", "tw_stock"), "NET 是美股，stress_class 要用 ['us_index_etf', 'us_sector_etf', 'us_stock']"),
    (changed(SINGLE, "stress_class", "us_index_etf"), "0050.TW 是台股，stress_class 要用"),
    (changed(US, "signal_symbol", "TAIEX"), "要在同一個市場"),
    (changed(US, "benchmark", "0050.TW"), "美股單的 benchmark 寫 SPY，或同類 ETF"),
    (changed(US, "benchmark", "TAIEX"), "美股單的 benchmark 寫 SPY，或同類 ETF"),
    (changed(changed(changed(DCA, "trade_symbol", "SPY"), "signal_symbol", "SPY"), "stress_class", "us_index_etf"),
     "美股只收實驗帳本的 single_leg"),
    (changed(US, "trade_symbol", "TAIEX"), "加權指數不能成交"),
])
def test_us_orders_name_the_fix(knowledge, order, message):
    with pytest.raises(PaperOrderError, match=re.escape(message)):
        load(knowledge, [order])


def test_duplicate_ids_fail(knowledge):
    with pytest.raises(PaperOrderError, match="id 重複"):
        load(knowledge, [SINGLE, SINGLE])
    with pytest.raises(PaperOrderError, match="id 重複"):
        load(knowledge, [SINGLE], resumes=[RESUME, RESUME])


def test_two_times_etf_and_preferred_stock_fit_their_classes(knowledge):
    leveraged = changed(changed(SINGLE, "trade_symbol", "00631L.TW"), "stress_class", "tw_2x_etf")
    preferred = changed(changed(SINGLE, "trade_symbol", "2881A.TW"), "stress_class", "tw_stock")
    assert load(knowledge, [leveraged, changed(preferred, "id", "O-20261215-pref")]).orders[1]["trade_symbol"] == "2881A.TW"


def test_missing_book_names_the_fix(knowledge):
    with pytest.raises(PaperOrderError, match="已登記的單不能刪，這個檔案要保留"):
        load_orders(knowledge / "paper_orders.yaml", knowledge)


def test_top_level_must_be_the_three_lists(knowledge):
    path = knowledge / "paper_orders.yaml"
    path.write_text("orders: []\nexclusions: []\n", encoding="utf-8")
    with pytest.raises(PaperOrderError, match="頂層要剛好是"):
        load_orders(path, knowledge)
    path.write_text("", encoding="utf-8")
    with pytest.raises(PaperOrderError, match="是空的"):
        load_orders(path, knowledge)


# ---------------------------------------------------------------- references

def test_active_rule_needs_an_order_or_an_exclusion(knowledge):
    with pytest.raises(PaperOrderError, match="topic.md「生效規則」 是生效中的 dashboard 規則"):
        load(knowledge, [DCA])
    excluded = load(knowledge, [DCA], [{"rule": {"file": "topic.md", "name": "生效規則"}, "reason": "盤中規則"}])
    assert len(excluded.exclusions) == 1
    assert load(knowledge, [SINGLE]).orders == (SINGLE,)


@pytest.mark.parametrize("name", ["停用規則", "已刪除的規則"])
def test_order_on_a_rule_no_longer_active_needs_a_close_event(knowledge, name):
    order = changed(SINGLE, "rule", {"file": "topic.md", "name": name})
    exclusion = {"rule": {"file": "topic.md", "name": "生效規則"}, "reason": "測試"}
    with pytest.raises(PaperOrderError, match="在改 dashboard 的同一個 PR 追加 close_event"):
        load(knowledge, [order], [exclusion])
    closed = changed(order, "close_event", {"reason": "規則停用"})
    assert load(knowledge, [closed], [exclusion]).orders == (closed,)


@pytest.mark.parametrize("source, message", [
    ("topic.md#沒有這段", "沒有標題錨點 #沒有這段"),
    ("missing.md#理由2026-12-15", "knowledge/missing.md 不存在"),
    ("topic.md", "要寫成 <knowledge 裡的檔名>#<標題錨點>"),
    ("../topic.md#主題", "要寫成 <knowledge 裡的檔名>#<標題錨點>"),
])
def test_source_must_resolve_to_a_heading(knowledge, source, message):
    with pytest.raises(PaperOrderError, match=re.escape(message)):
        load(knowledge, [changed(SINGLE, "source", source)])


def test_resume_must_link_an_existing_risk_policy_heading(knowledge):
    with pytest.raises(PaperOrderError, match="policy 要連到更新後的 risk-policy.md"):
        load(knowledge, [SINGLE], resumes=[changed(RESUME, "policy", "topic.md#主題")])
    with pytest.raises(PaperOrderError, match="沒有標題錨點 #舊段落"):
        load(knowledge, [SINGLE], resumes=[changed(RESUME, "policy", "risk-policy.md#舊段落")])


# ---------------------------------------------------------------- stress loss

def _policy_losses():
    text = (ROOT / "knowledge" / "risk-policy.md").read_text(encoding="utf-8")
    section = text.split("## 壓力損失表", 1)[1].split("\n## ", 1)[0]
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")]
            for line in section.splitlines() if line.startswith("|")]
    return {row[0]: int(row[1].rstrip("%")) / 100 for row in rows[2:]}


def test_latest_stress_losses_match_the_risk_policy_table():
    policy = _policy_losses()
    latest = STRESS_LOSS[-1][1]
    assert set(latest) == set(STRESS_CLASSES) == {"tw_index_etf", "tw_2x_etf", "tw_stock", "us_index_etf",
                                                  "us_sector_etf", "us_stock"}
    assert {name: policy[cls.policy_row] for name, cls in STRESS_CLASSES.items()} == latest


def test_stress_loss_uses_the_version_in_effect(monkeypatch):
    assert stress_loss("tw_2x_etf", date(2026, 12, 10)) == 0.84
    with pytest.raises(ValueError, match="早於第一版壓力損失表"):
        stress_loss("tw_2x_etf", date(2026, 12, 9))
    monkeypatch.setattr(paper_orders, "STRESS_LOSS", (*STRESS_LOSS, (date(2027, 3, 1), {"tw_2x_etf": 0.9})))
    assert stress_loss("tw_2x_etf", date(2027, 2, 26)) == 0.84
    assert stress_loss("tw_2x_etf", date(2027, 3, 1)) == 0.9


# ---------------------------------------------------------------- First seen

@pytest.mark.parametrize("moment, session", [
    ("2026-12-11T15:45:00+08:00", date(2026, 12, 14)),   # Friday after the close → Monday
    ("2026-12-14T08:59:59+08:00", date(2026, 12, 14)),   # before Monday's open → that open
    ("2026-12-14T09:00:00+08:00", date(2026, 12, 15)),   # at the open → it already happened
    ("2026-12-14T01:30:00+00:00", date(2026, 12, 15)),   # 09:30 Taipei, during the session
])
def test_start_session_is_the_first_open_after_first_seen(moment, session):
    assert start_session(datetime.fromisoformat(moment)) == session


@pytest.mark.parametrize("moment, session", [
    ("2026-12-14T22:00:00+08:00", date(2026, 12, 14)),  # before the NYSE open (09:30 ET = 22:30 Taipei)
    ("2026-12-14T22:31:00+08:00", date(2026, 12, 15)),
    ("2026-12-24T22:00:00+08:00", date(2026, 12, 24)),  # 24 Dec 09:00 ET, before its (early-close) session opens
    ("2026-12-24T22:31:00+08:00", date(2026, 12, 28)),  # after the open; 25 Dec is a holiday, 26–27 a weekend
])
def test_a_us_order_starts_at_the_next_nyse_open(moment, session):
    assert start_session(datetime.fromisoformat(moment), market="us") == session


def test_start_session_skips_an_unscheduled_closure():
    seen = datetime.fromisoformat("2026-12-11T15:45:00+08:00")
    assert start_session(seen, closed_sessions=[date(2026, 12, 14)]) == date(2026, 12, 15)


def test_history_keeps_the_first_seen_version_and_first_seen_of_each_field():
    versions = {
        "a1": {"orders": [{"id": "O-1", "exit": {"stop": 1}, "close_event": None}, {"id": ["bad"]}],
               "exclusions": [], "resumes": []},
        "b2": "orders: [unclosed\n",
        "c3": {"orders": [{"id": "O-1", "exit": {"stop": 2}, "close_event": {"reason": "第一次"}}, {"id": "O-2"}],
               "exclusions": [], "resumes": [{"id": "R-1", "reason": "原因"}]},
        "d4": {"orders": [{"id": "O-2"}], "exclusions": [],
               "resumes": [{"id": "R-1", "reason": "改過"}]},
    }
    times = {"a1": "2026-12-15T10:00:00+08:00", "b2": "2026-12-16T10:00:00+08:00",
             "c3": "2026-12-17T10:00:00+08:00", "d4": "2026-12-18T10:00:00+08:00"}
    log = "".join(f"{sha}\t{at}\n" for sha, at in times.items())

    def fake_run(args, **_):
        if args[3] == "log":
            return SimpleNamespace(returncode=0, stdout=log, stderr="")
        version = versions[args[4].split(":")[0]]
        return SimpleNamespace(returncode=0, stderr="",
                               stdout=version if isinstance(version, str) else yaml.safe_dump(version))

    history, warnings = order_history(Path("."), run=fake_run)
    seen = {sha: datetime.fromisoformat(at) for sha, at in times.items()}
    order = history["O-1"]  # deleted in d4, still recovered from history
    assert (order["section"], order["first_seen"], order["commit"]) == ("orders", seen["a1"], "a1")
    assert order["entry"]["exit"] == {"stop": 1}
    assert order["field_first_seen"]["close_event"] == {"first_seen": seen["c3"], "commit": "c3",
                                                        "value": {"reason": "第一次"}}
    assert order["field_first_seen"]["exit"]["value"] == {"stop": 1}
    assert history["O-2"]["first_seen"] == seen["c3"]
    resume = history["R-1"]
    assert (resume["section"], resume["first_seen"], resume["entry"]["reason"]) == ("resumes", seen["c3"], "原因")
    assert warnings == ["b2：ParserError"]


# ---------------------------------------------------------------- PR guard

def book(orders=(), resumes=()):
    return parse_book({"orders": list(orders), "exclusions": [], "resumes": list(resumes)})


def test_guard_blocks_deleting_an_order_or_a_resume():
    assert guard_changes(book([SINGLE, DCA], [RESUME]), book([DCA])) == [
        f"{SINGLE['id']}: 已登記的單不能刪除", f"{RESUME['id']}: 已登記的resume不能刪除"]


@pytest.mark.parametrize("path, value, field", [
    ("exit.stop", 30000, "exit"), ("source", "topic.md#主題", "source"),
    ("rule", None, "rule"), ("entry.level", 39000, "entry"),
])
def test_guard_blocks_editing_a_merged_order(path, value, field):
    assert guard_changes(book([SINGLE]), book([changed(SINGLE, path, value)])) == [
        f"{SINGLE['id']}: 已登記的單不能改 ['{field}']；改進出場條件要新開一張單"]


def test_guard_blocks_editing_a_merged_resume():
    assert guard_changes(book(resumes=[RESUME]), book(resumes=[changed(RESUME, "reason", "改寫")])) == [
        f"{RESUME['id']}: 已登記的resume不能改 ['reason']；要再恢復就追加新的 resume"]


def test_close_event_may_be_added_once_and_never_changed():
    closed = changed(SINGLE, "close_event", {"reason": "提前結束"})
    assert guard_changes(book([SINGLE]), book([closed, DCA])) == []
    message = f"{SINGLE['id']}: close_event 合併後不能再改或刪除"
    assert guard_changes(book([closed]), book([changed(closed, "close_event", {"reason": "改寫"})])) == [message]
    assert guard_changes(book([closed]), book([SINGLE])) == [message]


def test_guard_against_an_empty_base_passes_new_orders():
    assert guard_changes(PaperBook(), book([SINGLE])) == []
    assert guard_changes(book([SINGLE]), PaperBook()) == [f"{SINGLE['id']}: 已登記的單不能刪除"]


# ---------------------------------------------------------------- guard script on a real repository

def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True)


def _commit(repo, orders, message):
    write_book(repo / "knowledge", orders, [{"rule": {"file": "topic.md", "name": "生效規則"}, "reason": "測試"}])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)


@pytest.fixture
def repo(tmp_path, knowledge):
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, [SINGLE], "register")
    _git(tmp_path, "switch", "-c", "feat")
    return tmp_path


def test_guard_script_compares_the_branch_with_its_merge_base(repo):
    _commit(repo, [changed(SINGLE, "trade_symbol", "006208.TW")], "edit")
    violations, compared = run_guard(repo, "main")
    assert violations == [f"{SINGLE['id']}: 已登記的單不能改 ['trade_symbol']；改進出場條件要新開一張單"]
    assert compared.startswith("防刪改檢查：merge-base(main, HEAD) ")
    assert "base 1 張單、0 筆 resume，HEAD 1 張單" in compared
    _commit(repo, [changed(SINGLE, "close_event", {"reason": "提前結束"})], "close")
    assert run_guard(repo, "main")[0] == []


def test_guard_script_fails_loudly_without_a_base(repo):
    with pytest.raises(SystemExit, match="找不到 base（origin/main）"):
        run_guard(repo, "origin/main")
