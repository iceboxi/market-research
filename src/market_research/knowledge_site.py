"""Static pages for the `knowledge/` Markdown files, published next to the research site.

Read-only presentation layer (#173, #211). `index.html` is the generated overview,
`predictions.html` the generated predictions page and `paper.html` the paper orders page (#255);
`knowledge/README.md` becomes `guide.html`
and every other `knowledge/<name>.md` becomes `<name>.html`. Rendering covers the Markdown subset
the knowledge base uses (headings, paragraphs, nested lists, pipe tables, fenced code,
links, bold, strikethrough, inline code, `<br>` inside table cells); a line that is only an
HTML comment is dropped, as GitHub hides it. Any other text is escaped and shown as-is, so no input raises: a malformed file degrades its own page
instead of blocking the daily Pages deploy.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
from pathlib import Path
import json
import re
from typing import Callable
from zoneinfo import ZoneInfo

import yaml

from market_research.knowledge_dashboard import DashboardError, parse_dashboard, split_frontmatter
from market_research.knowledge_views import overview_html, predictions_html, status_panel
from market_research.paper_page import paper_html, paper_panel
from market_research.research_site import CSS

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_REPO_URL = "https://github.com/iceboxi/market-research"
INDEX_SOURCE = "README.md"
GUIDE_PAGE = "guide.html"
LEDGER_SOURCE = "predictions.yaml"
PAPER_SOURCE = "paper_orders.yaml"
DISCIPLINE_SOURCE = "trading-discipline.md"
# h2 sections collapsed on topic and method pages: history, not the current state (#211).
COLLAPSED_SECTIONS = ("數字快照", "證據紀錄", "更新紀錄", "應用紀錄")
DATED_BULLET = re.compile(r"^- \*\*\d{4}-\d{2}-\d{2}")
OPEN_DATED_BULLETS = 2

KB_CSS = """
.md{padding:8px 0 0}.md h1{font-size:24px;margin:22px 0 6px;line-height:1.3}
.md h2{margin:34px 0 12px;padding-top:18px;border-top:1px solid var(--line)}
.md h3{margin:26px 0 10px}.md p{margin:8px 0}.md ul,.md ol{padding-left:22px;margin:6px 0}.md li{margin:4px 0}
.md pre{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:10px 12px;overflow-x:auto}
.md pre code{white-space:pre;word-break:normal;font-size:13px}.md del{color:var(--muted)}
.md td{min-width:72px}.md thead th{white-space:normal}
.secnav{overflow:visible;flex-wrap:wrap}
.secnav a[aria-current=page],.secnav summary[aria-current=page]{color:var(--text);border-bottom-color:var(--accent)}
.secnav details,.pred details,details.older,details.fold,details.later{border:0;background:none;padding:0;margin:0;border-radius:0}
.secnav details[open],.pred details[open],details.older[open],details.later[open]{padding-bottom:0}
.secnav details{position:relative}.secnav summary{list-style:none;cursor:pointer;padding:8px 10px;color:var(--muted);
font-size:14px;border-bottom:2px solid transparent;white-space:nowrap}.secnav summary::-webkit-details-marker{display:none}
.secnav summary::after{content:" ▾"}.secnav .menu{position:absolute;right:0;z-index:30;min-width:240px;background:var(--surface);
border:1px solid var(--line);border-radius:8px;padding:6px;box-shadow:0 8px 24px rgba(0,0,0,.18)}
.secnav .menu a{display:block;border:0;padding:7px 10px;border-radius:6px}.secnav .menu a:hover{background:var(--bg)}
.sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.md details.fold{margin:28px 0 0;border-top:1px solid var(--line);padding-top:14px}.md details.older>summary{padding:4px 0;font-weight:400}
.md details.fold>summary{cursor:pointer;font-weight:700;font-size:18px}.md details.fold>summary .sub{font-weight:400}
.md details.older{margin:8px 0}.md details.older>summary{cursor:pointer;color:var(--muted)}
.grid{display:grid;gap:16px;margin:16px 0}.grid.two{grid-template-columns:repeat(auto-fit,minmax(min(340px,100%),1fr))}
.grid.ladder-grid{grid-template-columns:minmax(0,5fr) minmax(0,7fr)}
@media (max-width:760px){.grid.ladder-grid{grid-template-columns:1fr}}
.panel{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:14px 18px;min-width:0}
.md .panel h2,.panel h2{margin:0;padding:0;border:0;font-size:16px}.panel h3{font-size:13px;color:var(--muted);margin:14px 0 4px;
font-weight:600}.panel-head{display:flex;justify-content:space-between;align-items:baseline;gap:12px;margin-bottom:8px}
.panel-head a{text-decoration:none}.asof,.more{font-size:12px;color:var(--muted)}.summary{margin:4px 0 10px}
.statusbar{display:flex;flex-wrap:wrap;gap:12px 36px;align-items:flex-end;padding:18px 20px;margin:18px 0 0;background:var(--surface);
border:1px solid var(--line);border-radius:10px}.stat .lbl{font-size:12px;color:var(--muted)}
.stat .big{font-size:30px;font-weight:700;line-height:1.2;font-variant-numeric:tabular-nums}.stat .val{font-size:17px;font-weight:600}
.dist{font-variant-numeric:tabular-nums;font-size:13px;margin-left:4px}.dist.up{color:var(--up)}.dist.down{color:var(--down)}
.stat>.dist{font-size:15px;margin:0;font-weight:600}.sub{color:var(--muted);font-size:12px}
.todo{margin:12px 0;padding:10px 14px;border:1px solid var(--warn);background:var(--warn-bg);border-radius:8px}
.todo ul{margin:0;padding-left:18px}.todo.warn{color:var(--text)}
.badge{display:inline-block;padding:0 8px;border-radius:999px;font-size:12px;font-weight:600;line-height:20px;
border:1px solid var(--line);color:var(--muted);margin-right:6px;white-space:nowrap}
.badge.active{color:var(--accent);border-color:var(--accent)}.badge.watch{color:var(--warn);border-color:var(--warn)}
.badge.hit{color:var(--ok);border-color:var(--ok)}.badge.miss{color:var(--bad);border-color:var(--bad)}
.badge.awaiting_review{color:var(--warn);border-color:var(--warn)}
ul.rules{list-style:none;padding:0;margin:0}.rule{padding:8px 0;border-top:1px solid var(--line)}
.rule .name{font-weight:600}.lvl{margin:2px 0 0 4px;font-variant-numeric:tabular-nums}
.lvl .role{display:inline-block;min-width:34px;color:var(--muted);font-size:12px}.lvl .sub{margin-left:38px}
.ladder td,.ladder th{padding:6px 10px}.ladder tr.now td{font-weight:700;background:var(--bg);border-top:2px solid var(--accent);
border-bottom:2px solid var(--accent)}.ladder tr.rule .name{font-weight:600}.ladder .name,.ladder .role{white-space:nowrap}
.panel td{min-width:0}
@media (max-width:520px){.ladder .atr,.panel .stance{display:none}.statusbar{gap:10px 24px}.stat .big{font-size:26px}
.panel td,.panel th{padding:6px 6px}.panel td.num .dist{display:block;margin:0}.panel{padding:12px 12px}}
td.num,th.num,.md th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.md code{word-break:normal;overflow-wrap:break-word}td.good{color:var(--ok);font-weight:600}
.pred{padding:10px 0;border-top:1px solid var(--line)}.panel h3+.pred{border-top:0}
.pred-head{display:flex;gap:12px;align-items:center;font-size:12px;color:var(--muted)}.pred-head .prob{margin-left:auto}
.pred .cond{font-weight:600;margin:2px 0}.pred .result{font-variant-numeric:tabular-nums}.pred .review{font-size:13px;color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0}.chip{font-size:12px;padding:1px 8px;border:1px solid var(--line);
border-radius:6px;background:var(--bg);font-variant-numeric:tabular-nums}
.pred details{margin-top:4px}.pred summary,details.later>summary{cursor:pointer;color:var(--muted);font-size:12px;padding:4px 0;font-weight:400}
details.later>summary{font-size:13px;font-weight:600;margin-top:12px}
dl.kv{display:grid;grid-template-columns:max-content 1fr;gap:4px 12px;margin:8px 0;font-size:14px}dl.kv dt{color:var(--muted)}
dl.kv dd{margin:0}.reason{font-size:14px;margin:8px 0}
ul.recent{list-style:none;padding:0;margin:0}ul.recent li{padding:6px 0;border-top:1px solid var(--line)}
ul.recent li:first-child{border-top:0}ul.recent .sub{margin-left:8px}
.refs ul{display:flex;flex-wrap:wrap;gap:6px 22px;list-style:none;padding:0;margin:0}
.md section>h2{margin-top:30px}
"""

_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_LIST_ITEM = re.compile(r"^( *)([-*+]|\d+[.)])\s+(.*)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_COMMENT = re.compile(r"^\s*<!--(?:(?!-->).)*-->\s*$")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def slugify(text: str) -> str:
    """GitHub-style heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    plain = re.sub(r"[`*~]|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", text)
    return re.sub(r"[^\w\- ]", "", plain.lower()).replace(" ", "-")


class LinkMapper:
    """Rewrites Markdown link targets for the published knowledge pages."""

    def __init__(self, pages: set[str], repo_url: str = DEFAULT_REPO_URL, branch: str = "main"):
        self.pages = pages  # source file names, e.g. {"README.md", "memory.md"}
        self.blob = f"{repo_url.rstrip('/')}/blob/{branch}/"

    def __call__(self, target: str) -> str:
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("#"):
            return target
        path, _, frag = target.partition("#")
        suffix = f"#{frag}" if frag else ""
        if path in self.pages:
            return (GUIDE_PAGE if path == INDEX_SOURCE else path[:-3] + ".html") + suffix
        parts: list[str] = ["knowledge"]
        for part in path.split("/"):
            if part == "..":
                if parts:
                    parts.pop()
            elif part not in ("", "."):
                parts.append(part)
        return self.blob + "/".join(parts) + suffix


def render_inline(text: str, link: Callable[[str], str]) -> str:
    codes: list[str] = []

    def stash(m: re.Match[str]) -> str:
        codes.append(f"<code>{_e(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    out = _e(re.sub(r"`([^`]+)`", stash, text))
    out = out.replace("&lt;br&gt;", "<br>")
    out = re.sub(r"&lt;(https?://\S+?)&gt;", r'<a href="\1">\1</a>', out)  # autolink; already escaped
    out = _LINK.sub(lambda m: f'<a href="{_e(link(html.unescape(m.group(2))))}">{m.group(1)}</a>', out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"~~(.+?)~~", r"<del>\1</del>", out)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], out)


def _cells(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", body)]


def _table(lines: list[str], link: Callable[[str], str]) -> str:
    head = _cells(lines[0])
    aligns = ["num" if c.strip().endswith(":") and not c.strip().startswith(":") else ""
              for c in _cells(lines[1])]
    aligns += [""] * (len(head) - len(aligns))

    def cell(tag: str, value: str, i: int) -> str:
        cls = f' class="{aligns[i]}"' if i < len(aligns) and aligns[i] else ""
        return f"<{tag}{cls}>{render_inline(value, link)}</{tag}>"

    thead = "".join(cell("th", c, i) for i, c in enumerate(head))
    rows = []
    for line in lines[2:]:
        values = _cells(line)
        values += [""] * (len(head) - len(values))
        rows.append("<tr>" + "".join(cell("td", c, i) for i, c in enumerate(values)) + "</tr>")
    return (f'<div class="table-wrap"><table><thead><tr>{thead}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def _list(lines: list[str], link: Callable[[str], str]) -> str:
    """Nested lists by indentation; non-item lines continue the previous item."""
    out: list[str] = []
    stack: list[tuple[int, str]] = []  # (indent, tag)
    open_item = False
    for line in lines:
        m = _LIST_ITEM.match(line)
        if not m:
            out.append(" " + render_inline(line.strip(), link))
            continue
        indent, marker, text = len(m.group(1)), m.group(2), m.group(3)
        tag = "ol" if marker[0].isdigit() else "ul"
        while stack and indent < stack[-1][0]:
            out.append(f"</li></{stack.pop()[1]}>")
        if not stack or indent > stack[-1][0]:
            stack.append((indent, tag))
            out.append(f"<{tag}>")
        elif open_item:
            out.append("</li>")
        out.append(f"<li>{render_inline(text, link)}")
        open_item = True
    while stack:
        out.append(f"</li></{stack.pop()[1]}>")
    return "".join(out)


def render_markdown(text: str, link: Callable[[str], str] = lambda t: t,
                    used: dict[str, int] | None = None) -> tuple[str, str]:
    """Return (html body, first H1 text). Never raises on malformed input.

    `used` shares heading anchors across calls that render parts of one page.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    title = ""
    used = {} if used is None else used
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or _COMMENT.match(line):
            i += 1
            continue
        if line.lstrip().startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].lstrip().startswith("```"):
                j += 1
            out.append(f"<pre><code>{_e(chr(10).join(lines[i + 1:j]))}</code></pre>")
            i = j + 1
            continue
        h = _HEADING.match(line)
        if h:
            level, raw = len(h.group(1)), h.group(2)
            slug = slugify(raw)
            n = used.get(slug, 0)
            used[slug] = n + 1
            anchor = slug if n == 0 else f"{slug}-{n}"
            if level == 1 and not title:
                title = re.sub(r"[`*~]", "", raw)
            out.append(f'<h{level} id="{_e(anchor)}">{render_inline(raw, link)}</h{level}>')
            i += 1
            continue
        if line.lstrip().startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            j = i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                j += 1
            out.append(_table(lines[i:j], link))
            i = j
            continue
        if _LIST_ITEM.match(line):
            j = i + 1
            while j < len(lines) and lines[j].strip() and (
                    _LIST_ITEM.match(lines[j]) or lines[j].startswith(" ")):
                j += 1
            out.append(_list(lines[i:j], link))
            i = j
            continue
        j = i + 1
        while j < len(lines) and lines[j].strip() and not (
                _HEADING.match(lines[j]) or _LIST_ITEM.match(lines[j]) or _COMMENT.match(lines[j])
                or lines[j].lstrip().startswith(("```", "|"))):
            j += 1
        out.append("<p>" + "\n".join(render_inline(x.strip(), link) for x in lines[i:j]) + "</p>")
        i = j
    return "\n".join(out), title


def _blocks(lines: list[str]) -> list[list[str]]:
    """Split a section into top-level blocks: a column-0 list item keeps its indented and blank lines;
    other lines (paragraphs, tables) stay together until the next item."""
    blocks: list[list[str]] = []
    for line in lines:
        if re.match(r"^[-*+] ", line) or not blocks:
            blocks.append([line])
        elif re.match(r"^[-*+] ", blocks[-1][0]) and line.strip() and not line.startswith((" ", "\t")):
            blocks.append([line])
        else:
            blocks[-1].append(line)
    return blocks


def _decision_summary(lines: list[str], link, used) -> str:
    """Keep the newest dated follow-ups open and fold the older ones (#211)."""
    blocks = _blocks(lines)
    dated = [i for i, block in enumerate(blocks) if DATED_BULLET.match(block[0])]
    older = set(dated[OPEN_DATED_BULLETS:])
    out, folded = [], []
    for i, block in enumerate(blocks):
        if i in older:
            folded.append("\n".join(block))
            continue
        if folded:
            body, _ = render_markdown("\n".join(folded), link, used)
            out.append(f'<details class="older"><summary>之前的追蹤（{len(folded)} 則）</summary>{body}</details>')
            folded = []
        out.append(render_markdown("\n".join(block), link, used)[0])
    if folded:
        body, _ = render_markdown("\n".join(folded), link, used)
        out.append(f'<details class="older"><summary>之前的追蹤（{len(folded)} 則）</summary>{body}</details>')
    return "\n".join(out)


def render_topic(text: str, link: Callable[[str], str], panel: str = "") -> tuple[str, str]:
    """A topic or method page: the status panel after the title, history sections folded.

    Folded: the h2 sections in COLLAPSED_SECTIONS, every 參考價位 section but the newest, and the
    older dated follow-ups inside 決策摘要. Never raises; anchors stay unique across the parts.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    starts = [i for i, line in enumerate(lines) if line.startswith("## ")] + [len(lines)]
    used: dict[str, int] = {}
    head, title = render_markdown("\n".join(lines[:starts[0]]), link, used)
    parts, seen_levels = [], False
    for start, end in zip(starts, starts[1:]):
        heading = lines[start][3:].strip()
        rest = lines[start + 1:end]
        if heading.startswith("決策摘要"):
            hbody, _ = render_markdown(lines[start], link, used)
            parts.append(hbody + _decision_summary(rest, link, used))
            continue
        old_levels = heading.startswith("參考價位") and seen_levels
        seen_levels = seen_levels or heading.startswith("參考價位")
        if heading.startswith(COLLAPSED_SECTIONS) or old_levels:
            hbody, _ = render_markdown(lines[start], link, used)
            anchor = re.search(r'id="([^"]*)"', hbody)
            body, _ = render_markdown("\n".join(rest), link, used)
            parts.append(f'<details class="fold" id="{anchor.group(1) if anchor else ""}"><summary>'
                         f'{render_inline(heading, link)}</summary>{body}</details>')
            continue
        parts.append(render_markdown("\n".join(lines[start:end]), link, used)[0])
    if panel:
        close = head.find("</h1>")
        head = head[:close + 5] + panel + head[close + 5:] if close >= 0 else panel + head
    return head + "\n" + "\n".join(parts), title


def render_source(name: str, text: str, link: Callable[[str], str], panel: str = "") -> tuple[str, str]:
    """(body HTML, title) of the page for `knowledge/<name>`: the guide or a topic page."""
    _, body_text = split_frontmatter(text)
    if name == INDEX_SOURCE:
        body, _ = render_markdown(body_text, link)
        return body, "寫法"
    return render_topic(body_text, link, panel)


def page_anchors(name: str, text: str) -> set[str]:
    """The ids a link can target on the published page for `knowledge/<name>`, folded sections included."""
    body, _ = render_source(name, text, lambda target: target)
    return {html.unescape(anchor) for anchor in re.findall(r' id="([^"]+)"', body)}


def _nav(main: list[tuple[str, str]], reference: list[tuple[str, str]], current: str) -> str:
    def a(href, title):
        return f'<a href="{_e(href)}" aria-current="{"page" if href == current else "false"}">{_e(title)}</a>'
    in_reference = any(href == current for href, _ in reference)
    menu = "".join(a(href, title) for href, title in reference)
    return ("".join(a(href, title) for href, title in main)
            + f'<details><summary aria-current="{"page" if in_reference else "false"}">參考</summary>'
            f'<div class="menu">{menu}</div></details>')


def _page(title: str, body: str, nav: str, source_html: str, sha: str, generated: datetime) -> str:
    stamp = generated.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")
    commit = f"（commit <code>{_e(sha[:7])}</code>）" if sha else ""
    return f"""<!DOCTYPE html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(title)} — 知識庫</title>
<style>{CSS}{KB_CSS}</style>
</head>
<body>
<a class="skip" href="#content">跳到內容</a>
<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">Market Research<span>知識庫</span></div>
  </div>
  <nav class="secnav" aria-label="知識庫">{nav}</nav>
</header>
<div class="wrap">
  <main id="content" class="md" tabindex="-1">
{body}
  </main>
  <footer>來源：{source_html}{commit}；頁面產生於 {stamp}（台北）。研究整理，不是投資建議。</footer>
</div>
</body>
</html>
"""


def _ledger(src_dir: Path) -> dict[str, dict]:
    """Ledger entries by id, unchecked: CI checks the ledger, the site only shows it."""
    try:
        data = yaml.safe_load((src_dir / LEDGER_SOURCE).read_text(encoding="utf-8")) or {}
        return {e["id"]: e for e in data.get("predictions") or [] if isinstance(e, dict) and "id" in e}
    except (OSError, yaml.YAMLError, AttributeError, TypeError):
        return {}


def load_dashboard_data(path: Path | None) -> dict | None:
    """The review run's dashboard.json, or None when it is missing or unreadable (degraded pages)."""
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None


def build_knowledge_site(src_dir: Path, out_dir: Path, *, repo_url: str = DEFAULT_REPO_URL,
                         sha: str = "", generated: datetime | None = None,
                         data: dict | None = None, paper: dict | None = None) -> list[Path]:
    """Write the overview, the predictions and paper pages and every `src_dir/*.md`; return the paths (index first).

    `data` is the review run's dashboard.json; without it the overview and predictions page show
    only what the frontmatter and the ledger hold. `paper` is the paper run's paper.json; without
    it the paper page says the data is not updated. Topic pages are the files with frontmatter.
    """
    generated = generated or datetime.now(timezone.utc)
    sources = sorted(src_dir.glob("*.md"), key=lambda p: p.name)
    link = LinkMapper({p.name for p in sources}, repo_url=repo_url)
    texts = {p.name: p.read_text(encoding="utf-8") for p in sources}
    dashboards = {}
    for name, text in texts.items():
        try:
            dashboard = parse_dashboard(text, None, f"knowledge/{name}")
        except DashboardError:  # CI rejects it; the page still renders without a panel
            dashboard = None
        if dashboard is not None:
            dashboards[name] = dashboard
    blob = f"{repo_url.rstrip('/')}/blob/main/knowledge/"
    rendered = {}
    for name, text in texts.items():
        panel = status_panel(dashboards[name], data) if name in dashboards else ""
        body, title = render_source(name, text, link, panel)
        rendered[name] = (link(name), body, title or Path(name).stem)
    topics = [(rendered[n][0], rendered[n][2]) for n in sorted(dashboards)]
    reference = [(rendered[n][0], rendered[n][2]) for n in sorted(rendered)
                 if n not in dashboards and n not in (INDEX_SOURCE, DISCIPLINE_SOURCE)]
    if INDEX_SOURCE in rendered:
        reference.append((GUIDE_PAGE, "寫法"))
    main = [("index.html", "總覽"), *topics, ("predictions.html", "預測"), ("paper.html", "模擬單")]
    if DISCIPLINE_SOURCE in rendered:
        main.append((rendered[DISCIPLINE_SOURCE][0], "紀律清單"))
    ledger = _ledger(src_dir)
    run_url = (data or {}).get("run_url")
    run_link = f'<a href="{_e(run_url)}">排程執行紀錄</a>' if run_url else "排程沒有產生判定資料"
    generated_pages = [
        ("index.html", "總覽", overview_html(dashboards, data, ledger,
                                            {n: (rendered[n][0], rendered[n][2]) for n in dashboards}, reference,
                                            paper_panel(paper)),
         f'主題檔的 frontmatter、<a href="{_e(blob + LEDGER_SOURCE)}">預測紀錄</a>、{run_link}'),
        ("predictions.html", "預測", predictions_html(data, ledger, run_url),
         f'<a href="{_e(blob + LEDGER_SOURCE)}">預測紀錄</a>、{run_link}'),
        ("paper.html", "模擬單", paper_html(paper),
         f'<a href="{_e(blob + PAPER_SOURCE)}">模擬單登記</a>、'
         + (f'模擬單回放（評估日 {_e(paper.get("as_of", "—"))}）' if paper else "這次沒有產生模擬單資料")),
    ]
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for href, title, body, source_html in generated_pages:
        target = out_dir / href
        target.write_text(_page(title, body, _nav(main, reference, href), source_html, sha, generated),
                          encoding="utf-8")
        written.append(target)
    for name in sorted(rendered):
        href, body, title = rendered[name]
        source_html = f'<a href="{_e(blob + name)}">knowledge/{_e(name)}</a>'
        target = out_dir / href
        target.write_text(_page(title, body, _nav(main, reference, href), source_html, sha, generated),
                          encoding="utf-8")
        written.append(target)
    return written
