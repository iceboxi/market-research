"""#211: the overview, predictions page and topic pages of the knowledge site."""
from datetime import datetime, timezone
from pathlib import Path
import re

from market_research.knowledge_site import LinkMapper, build_knowledge_site, render_topic
from market_research.knowledge_views import ladder_rows, overview_html, predictions_html, sessions_after
from scripts.prediction_review import dashboard_payload
from tests.test_prediction_review import FakeSink
from tests.test_prediction_review_results import RUN_URL, SEEN, at, bars, entry
from scripts.prediction_review import sync

KB = Path(__file__).resolve().parents[1] / "knowledge"
DECISION = {"rule": "規則 A", "if_hit": "照舊", "if_miss": "改看下一條線"}
DATES = [d.date().isoformat() for d in __import__("pandas").bdate_range("2026-10-20", "2026-11-20")]
INDEX_FRAME = bars([40000.0] * (len(DATES) - 1) + [40400.0], lows=[39800.0] * (len(DATES) - 1) + [39500.0],
                   highs=[40200.0] * (len(DATES) - 1) + [40500.0], dates=DATES)
DASHBOARDS = {"market-tw.md": {"as_of": "2026-11-20", "summary": "停止加碼照舊", "watch": [], "rules": [
    {"name": "0050 停止加碼", "state": "active", "symbol": "TAIEX", "line": 39385.0, "release": 41500.0},
    {"name": "舊規則", "state": "inactive", "symbol": "TAIEX", "line": 30000.0},
    {"name": "被迫賣出", "state": "watch", "symbol": "TAIEX", "line": 36000.0}]}}


def payload(entries, now):
    result = sync(FakeSink(), entries, {e["id"]: SEEN for e in entries}, now, run_id="1", run_url=RUN_URL.format(1),
                  bars_fn=lambda symbol, since: INDEX_FRAME)
    return dashboard_payload(result, now, lambda symbol, since: INDEX_FRAME, DASHBOARDS, run_url=RUN_URL.format(1))


HELD = entry("P-20261117-36000", {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 36000.0,
                                  "basis": "intraday"}, 21, decision=DECISION)
NO_RULE = entry("P-20261117-43000", {"kind": "close_at_check", "symbol": "TAIEX", "op": "<", "level": 43000.0}, 21)


def test_overview_shows_the_snapshot_rules_and_a_ladder_around_the_close():
    data = payload([HELD, NO_RULE], at("2026-11-20"))
    page = overview_html(DASHBOARDS, data, {}, {"market-tw.md": ("market-tw.html", "台股大盤")}, [("guide.html", "寫法")])
    assert '<div class="big">40,400</div>' in page and "+1.00%" in page
    assert "（11/20）" in page and "判斷日 2026-11-20" in page and "停止加碼照舊" in page
    ladder = page[page.index('<div class="table-wrap ladder">'):]
    ladder = ladder[:ladder.index("</table>")]
    prices = re.findall(r'<td class="num">([\d,]+(?:\.\d+)?)</td>', ladder)
    # Highest first, the close between the release line and the stop line; inactive rules left out.
    assert prices == ["41,500", "40,400", "39,385", "36,000"]
    assert "舊規則" not in ladder and "P-20261117-43000" not in ladder
    assert '<div><span class="name">被迫賣出</span> <span class="role">觸發</span></div>' in ladder
    # The id links to its card, with its role and due date on the line below (#225).
    assert ('<div><a class="name" href="predictions.html#P-20261117-36000">P-20261117-36000</a>'
            '<span class="sub">守住 · ') in ladder
    assert '<a href="guide.html">寫法</a>' in page


def test_ladder_rows_merge_equal_prices_rule_first():
    data = payload([HELD], at("2026-11-20"))
    rows = ladder_rows(DASHBOARDS, data)
    merged = next(r for r in rows if r["price"] == 36000.0)
    assert merged["name"] == "被迫賣出" and [r["name"] for r in merged["also"]] == ["P-20261117-36000"]
    assert len([r for r in rows if r["price"] == 36000.0]) == 1


def test_predictions_group_by_sessions_left_and_fold_the_far_ones_on_the_overview():
    # Start 11/17: the 4th session after it is 11/23, the next session after the 11/20 snapshot.
    near = entry("E-20261120-near", {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 39000.0,
                                     "basis": "intraday"}, 4, decision=DECISION)
    data = payload([near, HELD], at("2026-11-20"))
    assert sessions_after("2026-11-20", "2026-11-23") == 1
    page = overview_html(DASHBOARDS, data, {}, {}, [])
    assert page.index("<h3>下個交易日</h3>") < page.index('id="E-20261120-near"')
    assert '<details class="later"><summary>更遠（1 筆）</summary>' in page
    assert page.index('<details class="later">') < page.index('id="P-20261117-36000"')
    full = predictions_html(data, {e["id"]: e for e in (near, HELD)}, RUN_URL.format(1))
    assert "<h2>進行中（2）</h2>" in full and "<h3>更遠</h3>" in full and '<p class="reason">r</p>' in full


def test_todo_banner_lists_review_work_and_new_results():
    manual = entry("E-20261117-manual", {"kind": "manual", "text": "人工條件"}, 1)
    # Lows stay at 39,800 until the 11/20 snapshot day dips to 39,500: a breach decided today.
    breach = entry("P-20261117-40000", {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 39600.0,
                                        "basis": "intraday"}, 21, decision=DECISION)
    data = payload([manual, breach], at("2026-11-20"))
    page = overview_html(DASHBOARDS, data, {}, {}, [])
    todo = page[page.index('<div class="todo">'):]
    todo = todo[:todo.index("</div>")]
    assert "E-20261117-manual</a> 已到期" in todo
    assert '<span class="badge miss">未命中</span>' in todo and "P-20261117-40000" in todo


def test_pages_degrade_without_dashboard_data():
    page = overview_html(DASHBOARDS, None, {}, {}, [])
    assert '<div class="todo warn">' in page and "statusbar" not in page and "停止加碼照舊" in page
    full = predictions_html(None, {HELD["id"]: HELD}, None)
    assert "加權指數 21 個交易日內每天最低價 &gt; 36,000.0" in full and "P-20261117-36000" in full


def test_topic_page_folds_history_and_keeps_the_newest_followups():
    text = "\n".join([
        "# 台股大盤", "", "最後更新", "",
        "## 決策摘要（2026-11-05）", "",
        "- **2026-11-29 追蹤**：最新", "  - 子項", "",
        "  | a | b |", "  | --- | --- |", "  | 1 | 2 |", "",
        "- **2026-11-26 追蹤**：第二", "- **2026-11-25 追蹤**：第三", "- **2026-11-20 追蹤**：第四",
        "- **盤勢**：常駐", "",
        "## 參考價位（2026-11-25 收盤後）", "", "新", "",
        "## 參考價位（2026-11-05 收盤後）", "", "舊", "",
        "## 證據紀錄", "", "### 2026-11-26　事件", "", "- 證據", "",
        "## 推論", "", "內容",
    ])
    body, title = render_topic(text, LinkMapper(set()), '<section class="panel status">P</section>')
    assert title == "台股大盤"
    assert body.index("</h1>") < body.index('<section class="panel status">') < body.index("最後更新")
    older = body[body.index('<details class="older">'):]
    older = older[:older.index("</details>")]
    assert "之前的追蹤（2 則）" in older and "第三" in older and "第四" in older and "第二" not in older
    assert body.index("第二") < body.index('<details class="older">') < body.index("常駐")
    assert body.count("<table>") == 1 and "最新" in body.split('<details class="older">')[0]
    assert re.search(r'<details class="fold" id="參考價位2026-11-05-收盤後"><summary>', body)
    assert '<h2 id="參考價位2026-11-25-收盤後">' in body
    assert '<details class="fold" id="證據紀錄">' in body and '<h3 id="2026-11-26事件">' in body
    assert '<h2 id="推論">' in body
    anchors = re.findall(r' id="([^"]+)"', body)
    assert len(anchors) == len(set(anchors))


def test_real_knowledge_base_builds_with_a_real_shaped_payload(tmp_path):
    data = payload([HELD], at("2026-11-20"))
    build_knowledge_site(KB, tmp_path, data=data, generated=datetime(2026, 11, 20, 8, tzinfo=timezone.utc))
    market = (tmp_path / "market-tw.html").read_text(encoding="utf-8")
    assert '<section class="panel status">' in market and "0050 停止加碼" in market
    assert '<details class="fold" id="證據紀錄">' in market and '<details class="older">' in market
    index = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert "加權指數價位" in index and "記憶體" in index
    assert (tmp_path / "guide.html").exists() and (tmp_path / "predictions.html").exists()


def test_review_fixes_from_the_screenshot_check():
    from market_research.knowledge_views import boundary_lines, key_result, status_panel
    close_miss = {"status": "miss", "decided_early": True, "breach_session": "2026-11-24", "breach_price": 40122.35,
                  "claim": {"kind": "held", "symbol": "TAIEX", "op": "<", "level": 39384.85, "basis": "close"}}
    assert key_result(close_miss) == "11/24 收盤 40,122.35，提前確定"
    intraday = {**close_miss, "claim": {**close_miss["claim"], "basis": "intraday"}}
    assert key_result(intraday).startswith("11/24 盤中")
    # The line that would change a rule's state: an active rule's release, a watched rule's trigger.
    assert {(r["name"], r["price"]) for r in boundary_lines(DASHBOARDS)} == {("0050 停止加碼", 41500.0), ("被迫賣出", 36000.0)}
    data = payload([HELD], at("2026-11-20"))
    assert "判斷日 2026-11-20 · 行情 11/20" in status_panel(DASHBOARDS["market-tw.md"], data)
    assert "行情" not in status_panel(DASHBOARDS["market-tw.md"], None)
    degraded = overview_html(DASHBOARDS, None, {}, {}, [])
    assert "還沒有判定的預測" not in degraded and degraded.count("判定資料沒有更新") >= 2


def test_range_cards_say_whether_the_close_is_inside():
    band = entry("P-20261117-band", {"kind": "range", "symbol": "TAIEX", "low": 39000.0, "high": 41000.0}, 21,
                 decision=DECISION)
    outside = entry("P-20261117-out", {"kind": "range", "symbol": "TAIEX", "low": 41000.0, "high": 42000.0}, 21,
                    decision=DECISION)
    page = predictions_html(payload([band, outside], at("2026-11-20")), {}, None)
    card = lambda pid: page[page.index(f'id="{pid}"'):][:page[page.index(f'id="{pid}"'):].index("</article>")]  # noqa: E731
    assert "現在在區間內" in card("P-20261117-band") and "現在在區間外" in card("P-20261117-out")


def test_predictions_page_shows_each_review_and_the_manual_result():
    # #225: cause, action and note were in the ledger but never on the page.
    review = {"date": "2026-11-21", "cause": "method", "action": "watch", "note": "只用了融資減 5% 那一層"}
    breach = entry("P-20261117-40000", {"kind": "held", "symbol": "TAIEX", "op": ">", "level": 39600.0,
                                        "basis": "intraday"}, 21, decision=DECISION, review=review)
    manual = entry("E-20261117-manual", {"kind": "manual", "text": "人工條件"}, 1,
                   review={**review, "cause": "correct", "action": "keep", "outcome": "hit"})
    ledger = {e["id"]: e for e in (breach, manual)}
    page = predictions_html(payload([breach, manual], at("2026-11-20")), ledger, None)
    card = lambda pid: page[page.index(f'id="{pid}"'):][:page[page.index(f'id="{pid}"'):].index("</article>")]  # noqa: E731
    assert '<div class="review">回顧 11/21：方法錯 · 觀察</div>' in card("P-20261117-40000")
    assert "<summary>P-20261117-40000 · 回顧、理由和規則</summary>" in card("P-20261117-40000")
    assert "<dt>回顧</dt><dd>只用了融資減 5% 那一層</dd>" in card("P-20261117-40000")
    assert '<span class="badge hit">命中</span>' in card("E-20261117-manual")
    assert '<div class="result">人工判定（2026-11-21）</div>' in card("E-20261117-manual")
    assert '<div class="review">回顧 11/21：判斷正確 · 保留</div>' in card("E-20261117-manual")
    assert 'class="review"' not in overview_html(DASHBOARDS, payload([breach], at("2026-11-20")), ledger, {}, [])
