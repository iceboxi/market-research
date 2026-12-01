"""#211: the `dashboard:` frontmatter of knowledge topic files."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from market_research.knowledge_dashboard import (
    DashboardError, dashboard_symbols, load_dashboards, parse_dashboard, split_frontmatter,
)
from market_research.knowledge_site import build_knowledge_site
from market_research.prediction_ledger import supported_symbols

ROOT = Path(__file__).resolve().parents[1]
KB = ROOT / "knowledge"
SYMBOLS = supported_symbols(ROOT / "config")


def doc(block: str) -> str:
    return f"---\n{block}\n---\n# 標題\n"


def test_topic_files_carry_a_valid_dashboard():
    dashboards = load_dashboards(KB, SYMBOLS)
    assert {"market-tw.md", "memory.md"} <= set(dashboards)
    stop = next(r for r in dashboards["market-tw.md"]["rules"] if r["name"] == "0050 停止加碼")
    # The state follows each market follow-up (12/02: released, watching the line); the 7/29 line stays.
    assert stop["symbol"] == "TAIEX" and stop["line"] == pytest.approx(39384.85)
    assert stop["line"] < stop.get("release", float("inf"))
    assert {w["symbol"] for w in dashboards["memory.md"]["watch"]} == {"2408.TW", "2344.TW", "8299.TWO"}
    assert {"TAIEX", "8299.TWO"} <= dashboard_symbols(dashboards)


@pytest.mark.parametrize("block, message", [
    ("dashboard:\n  as_of: 2026-11-29", "要有 as_of 和 summary"),
    ("dashboard:\n  as_of: 2026-11-29\n  summary: s\n  watch:\n    - {symbol: '8299', name: 群聯, stance: 觀望}",
     "8299.TWO"),
    ("dashboard:\n  as_of: 2026-11-29\n  summary: s\n  rules:\n    - {name: r, state: active, line: 100}",
     "要同時寫 symbol"),
    ("dashboard:\n  as_of: 2026-11-29\n  summary: s\n  rules:\n    - {name: r, state: on}", "active"),
    ("dashboard:\n  as_of: 11/29\n  summary: s", "要是日期"),
    ("other: 1", "只能有一個頂層鍵 dashboard"),
])
def test_invalid_blocks_name_the_fix(block, message):
    with pytest.raises(DashboardError, match=message):
        parse_dashboard(doc(block), SYMBOLS)


def test_a_file_without_frontmatter_has_no_dashboard():
    assert parse_dashboard("# 方法\n內容\n", SYMBOLS) is None


def test_split_never_raises_on_malformed_yaml():
    raw, body = split_frontmatter("---\n: : [\n---\n# 標題\n")
    assert raw == ": : [" and body == "# 標題\n"
    with pytest.raises(DashboardError, match="不是有效的 YAML"):
        parse_dashboard("---\n: : [\n---\n# 標題\n", SYMBOLS)


def test_rendered_pages_hide_the_frontmatter(tmp_path):
    build_knowledge_site(KB, tmp_path, generated=datetime(2026, 11, 29, 8, tzinfo=timezone.utc))
    html = (tmp_path / "market-tw.html").read_text(encoding="utf-8")
    assert "dashboard:" not in html and "release_label" not in html
    assert '<h1 id="台股大盤">台股大盤</h1>' in html
    assert "<title>台股大盤 — 知識庫</title>" in html
