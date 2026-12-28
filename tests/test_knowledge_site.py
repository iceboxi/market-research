from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re

import pytest

from market_research.knowledge_dashboard import split_frontmatter
from market_research.knowledge_site import LinkMapper, build_knowledge_site, page_anchors, render_markdown, slugify

KB = Path(__file__).resolve().parents[1] / "knowledge"
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")


def _markdown_tables(text: str) -> int:
    lines, fenced, count = text.split("\n"), False, 0
    for i, line in enumerate(lines[:-1]):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.lstrip().startswith("|") and TABLE_SEP.match(lines[i + 1]):
            count += 1
    return count


@pytest.mark.parametrize("path", sorted(KB.glob("*.md")), ids=lambda p: p.name)
def test_every_knowledge_file_renders_all_tables_and_headings(path: Path):
    text = path.read_text(encoding="utf-8")
    body, title = render_markdown(text, LinkMapper({p.name for p in KB.glob("*.md")}))
    assert title, "each knowledge file starts with an H1"
    assert body.count("<table>") == _markdown_tables(text) > 0
    headings = sum(1 for line in text.split("\n") if re.match(r"^#{1,6}\s", line))
    assert len(re.findall(r"<h[1-6] id=", body)) == headings
    assert "|---" not in body and "| ---" not in body, "table syntax leaked into the page"
    for row in re.findall(r"<tr>(.*?)</tr>", body):
        assert row.count("<td") + row.count("<th") >= 1


def test_link_rewrite_targets():
    link = LinkMapper({"README.md", "memory.md"}, repo_url="https://github.com/o/r")
    assert link("memory.md") == "memory.html"
    assert link("README.md#固定標準") == "guide.html#固定標準"
    assert link("../docs/TECHNICAL_PRICE_CONTEXT.md") == "https://github.com/o/r/blob/main/docs/TECHNICAL_PRICE_CONTEXT.md"
    assert link("https://example.com/a?b=1&c=2") == "https://example.com/a?b=1&c=2"
    assert link("#local") == "#local"


def test_inline_markup_and_escaping():
    md = ("# T\n\n| a | b |\n| --- | ---: |\n| **x**<br>y | `<i>` ~~old~~ [m](memory.md) |\n\n"
          "<script>alert(1)</script> [q](https://e.com/?a=1&b=2) <https://e.com/x?a=1&b=2>")
    body, _ = render_markdown(md, LinkMapper({"memory.md"}))
    assert '<a href="https://e.com/x?a=1&amp;b=2">https://e.com/x?a=1&amp;b=2</a>' in body
    assert "<strong>x</strong><br>y" in body
    assert '<td class="num"><code>&lt;i&gt;</code> <del>old</del> <a href="memory.html">m</a></td>' in body
    assert "<script>" not in body and "&lt;script&gt;" in body
    assert 'href="https://e.com/?a=1&amp;b=2"' in body


def test_nested_lists_close_in_order():
    md = "- a\n  - b\n    1. c\n- d\n\n1. **e**\n   - f\n2. g"
    body, _ = render_markdown(md)
    assert body == ("<ul><li>a<ul><li>b<ol><li>c</li></ol></li></ul></li><li>d</li></ul>\n"
                    "<ol><li><strong>e</strong><ul><li>f</li></ul></li><li>g</li></ol>")


def test_heading_anchors_match_github_and_dedupe():
    assert slugify("固定標準") == "固定標準"
    assert slugify("2026-11-05　P×Q 篩選：美股") == "2026-11-05pq-篩選美股"
    body, _ = render_markdown("## 推論\n\n## 推論")
    assert 'id="推論"' in body and 'id="推論-1"' in body


def _heading_slugs(text: str) -> set[str]:
    """Every Markdown heading's GitHub-style anchor, numbered when repeated."""
    used, slugs = {}, set()
    for raw in re.findall(r"^#{1,6}\s+(.*?)\s*#*\s*$", split_frontmatter(text)[1], re.M):
        slug = slugify(raw)
        slugs.add(slug if slug not in used else f"{slug}-{used[slug]}")
        used[slug] = used.get(slug, 0) + 1
    return slugs


def test_page_anchors_cover_every_heading_including_folded_sections(tmp_path: Path):
    written = build_knowledge_site(KB, tmp_path / "out", generated=datetime(2026, 12, 12, tzinfo=timezone.utc))
    pages = {path.name: path.read_text(encoding="utf-8") for path in written}
    for path in sorted(KB.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        anchors = page_anchors(path.name, text)
        page = "guide.html" if path.name == "README.md" else path.stem + ".html"
        assert anchors == _heading_slugs(text), path.name
        assert anchors <= set(re.findall(r' id="([^"]+)"', pages[page])), path.name
    market = page_anchors("market-tw.md", (KB / "market-tw.md").read_text(encoding="utf-8"))
    assert {"決策摘要2026-11-05", "參考價位2026-11-05-收盤後", "證據紀錄"} <= market  # the last two are folded
    assert "更新紀錄" in page_anchors("risk-policy.md", (KB / "risk-policy.md").read_text(encoding="utf-8"))


@pytest.mark.parametrize("md", ["```text\nunclosed", "| a |\n| --- |", "**open", "[x](", "\t- tab\n      - deep",
                                "|", "#", "- \n-", "\x00", "~~"])
def test_malformed_input_never_raises(md: str):
    body, _ = render_markdown(md)
    assert isinstance(body, str)


def test_build_writes_the_overview_first_and_moves_readme_to_the_guide(tmp_path: Path):
    src = tmp_path / "kb"
    src.mkdir()
    (src / "README.md").write_text("# 知識庫\n\n| 檔案 |\n| --- |\n| [memory.md](memory.md) |\n", encoding="utf-8")
    (src / "memory.md").write_text("---\ndashboard:\n  as_of: 2026-11-13\n  summary: 三檔觀望\n---\n"
                                   "# 記憶體\n\n見 [README](README.md#知識庫)。\n", encoding="utf-8")
    (src / "method-x.md").write_text("# 方法：X\n\n內容\n", encoding="utf-8")
    written = build_knowledge_site(src, tmp_path / "out", sha="abcdef1234",
                                   generated=datetime(2026, 11, 6, 1, 0, tzinfo=timezone.utc))
    assert [p.name for p in written] == ["index.html", "predictions.html", "paper.html", "guide.html", "memory.html",
                                         "method-x.html"]
    guide = (tmp_path / "out" / "guide.html").read_text(encoding="utf-8")
    page = (tmp_path / "out" / "memory.html").read_text(encoding="utf-8")
    method = (tmp_path / "out" / "method-x.html").read_text(encoding="utf-8")
    assert '<a href="memory.html">memory.md</a>' in guide and "<title>寫法 — 知識庫</title>" in guide
    assert '<a href="guide.html#知識庫">README</a>' in page
    assert '<a href="memory.html" aria-current="page">記憶體</a>' in page
    assert '<a href="index.html" aria-current="false">總覽</a>' in page
    assert '<summary aria-current="false">參考</summary>' in page
    assert '<summary aria-current="page">參考</summary>' in method
    assert '<a href="method-x.html" aria-current="page">方法：X</a>' in method
    assert '<a href="guide.html" aria-current="false">寫法</a>' in method
    assert 'href="../"' not in page  # #206: the report home is retired; Pages root redirects here
    assert "commit <code>abcdef1</code>" in page and "2026-11-06 09:00（台北）" in page
    assert "<title>記憶體 — 知識庫</title>" in page and "三檔觀望" in page


def test_whole_line_html_comments_are_hidden():
    body, _ = render_markdown("before\n<!-- block:begin -->\n| a |\n| --- |\n| 1 |\n<!-- block:end -->\nafter <!-- kept -->")
    assert "block:begin" not in body and "block:end" not in body
    assert "<table>" in body and "<p>before</p>" in body
    assert "&lt;!-- kept --&gt;" in body
    two, _ = render_markdown("<!-- a --> visible <!-- b -->")
    assert "visible" in two


def test_trading_discipline_page_is_promoted_to_main_nav(tmp_path: Path):
    src = tmp_path / "kb"
    src.mkdir()
    (src / "README.md").write_text("# 知識庫\n\n| 檔案 |\n| --- |\n| [trading-discipline.md](trading-discipline.md) |\n",
                                    encoding="utf-8")
    (src / "trading-discipline.md").write_text(
        "# 交易紀律清單\n\n| 代號 | 項目 |\n| --- | --- |\n| D1 | 寫下理由 |\n\n## 更新紀錄\n\n- **2026-12-28**：建檔。\n",
        encoding="utf-8",
    )
    written = build_knowledge_site(src, tmp_path / "out", generated=datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc))
    assert (tmp_path / "out" / "trading-discipline.html") in written
    page = (tmp_path / "out" / "trading-discipline.html").read_text(encoding="utf-8")
    nav = re.search(r"<nav[^>]*>(.*?)</nav>", page, re.S).group(1)
    main_nav, ref_menu = nav.split("<details>", 1)
    discipline_link = '<a href="trading-discipline.html" aria-current="page">紀律清單</a>'
    assert discipline_link in main_nav
    assert main_nav.index('href="paper.html"') < main_nav.index(discipline_link)
    assert '<summary aria-current="false">參考</summary>' in ref_menu
    menu = ref_menu.split('<div class="menu">', 1)[1]
    assert "trading-discipline.html" not in menu
    assert '<details class="fold" id="更新紀錄">' in page
    assert "<title>交易紀律清單 — 知識庫</title>" in page
