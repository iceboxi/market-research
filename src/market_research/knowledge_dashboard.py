"""The `dashboard:` frontmatter of knowledge topic files: the one owner of each topic's current state (#211).

A topic file opens with a YAML block between `---` lines. It is overwritten on every follow-up;
the dated 決策摘要 entries below it keep the history. Symbols must be ones the pipeline already
prices, so the site's snapshot can fetch them through the routed provider.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
import re

import yaml

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---\n?", re.S)
RULE_STATES = {"active", "inactive", "watch"}  # not on/off: YAML 1.1 reads those as booleans
STATE_LABELS = {"active": "生效", "inactive": "未生效", "watch": "觀察"}
DASHBOARD_KEYS = {"as_of", "summary", "rules", "watch"}
RULE_KEYS = {"name", "state", "symbol", "line", "line_label", "release", "release_label", "note"}
WATCH_KEYS = {"symbol", "name", "stance", "level", "level_label", "note"}


class DashboardError(ValueError):
    pass


def split_frontmatter(text: str) -> tuple[str | None, str]:
    """(raw YAML or None, body). Never raises, so a malformed block still leaves the page."""
    text = text.replace("\r\n", "\n")
    match = FRONTMATTER.match(text)
    if not match:
        return None, text
    return match.group(1), text[match.end():]


def _number(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise DashboardError(f"{where} 要是大於 0 的數字")
    return float(value)


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise DashboardError(f"{where} 要是非空字串")
    return value.strip()


def _symbol(value, symbols, where):
    symbol = _text(value, where)
    if symbols is not None and symbol not in symbols:
        raise DashboardError(f"{where} {symbol} 不在 pipeline 抓價的標的內；用 config/watchlist.yaml 的寫法，"
                             "例如 TAIEX、2408.TW、8299.TWO")
    return symbol


def _rule(item, symbols, where):
    if not isinstance(item, dict) or not {"name", "state"} <= set(item) or set(item) - RULE_KEYS:
        raise DashboardError(f"{where} 要有 name 和 state，其他欄位只能是 {sorted(RULE_KEYS - {'name', 'state'})}")
    rule = {"name": _text(item["name"], f"{where}.name")}
    if item["state"] not in RULE_STATES:
        raise DashboardError(f"{where}.state 要是 {sorted(RULE_STATES)} 之一")
    rule["state"] = item["state"]
    if "symbol" in item:
        rule["symbol"] = _symbol(item["symbol"], symbols, f"{where}.symbol")
    for key in ("line", "release"):
        if key in item:
            if "symbol" not in rule:
                raise DashboardError(f"{where}.{key} 是價位，要同時寫 symbol")
            rule[key] = _number(item[key], f"{where}.{key}")
    for key in ("line_label", "release_label", "note"):
        if key in item:
            rule[key] = _text(item[key], f"{where}.{key}")
    return rule


def _watch(item, symbols, where):
    required = {"symbol", "name", "stance"}
    if not isinstance(item, dict) or not required <= set(item) or set(item) - WATCH_KEYS:
        raise DashboardError(f"{where} 要有 symbol、name、stance，其他欄位只能是 {sorted(WATCH_KEYS - required)}")
    watch = {"symbol": _symbol(item["symbol"], symbols, f"{where}.symbol"),
             "name": _text(item["name"], f"{where}.name"), "stance": _text(item["stance"], f"{where}.stance")}
    if "level" in item:
        watch["level"] = _number(item["level"], f"{where}.level")
    for key in ("level_label", "note"):
        if key in item:
            watch[key] = _text(item[key], f"{where}.{key}")
    return watch


def parse_dashboard(text: str, symbols: set[str] | None, where: str = "frontmatter") -> dict | None:
    """The checked `dashboard:` block, or None when the file has no frontmatter.

    `symbols=None` skips the priced-symbol check (rendering); CI passes the real set.
    """
    raw, _ = split_frontmatter(text)
    if raw is None:
        return None
    try:
        meta = yaml.safe_load(raw)
    except yaml.YAMLError as error:
        raise DashboardError(f"{where} 不是有效的 YAML：{error}") from None
    if not isinstance(meta, dict) or set(meta) != {"dashboard"} or not isinstance(meta["dashboard"], dict):
        raise DashboardError(f"{where} 只能有一個頂層鍵 dashboard")
    block = meta["dashboard"]
    if not {"as_of", "summary"} <= set(block) or set(block) - DASHBOARD_KEYS:
        raise DashboardError(f"{where}.dashboard 要有 as_of 和 summary，其他欄位只能是 rules、watch")
    if not isinstance(block["as_of"], date):
        raise DashboardError(f"{where}.dashboard.as_of 要是日期，例如 2026-11-29（判斷日，不是行情日）")
    result = {"as_of": block["as_of"].isoformat(), "summary": _text(block["summary"], f"{where}.dashboard.summary")}
    for key, check in (("rules", _rule), ("watch", _watch)):
        items = block.get(key) or []
        if not isinstance(items, list):
            raise DashboardError(f"{where}.dashboard.{key} 要是清單")
        result[key] = [check(item, symbols, f"{where}.dashboard.{key}[{i}]") for i, item in enumerate(items)]
    return result


def load_dashboards(knowledge_dir: Path, symbols: set[str] | None) -> dict[str, dict]:
    """{file name: dashboard} for every topic file that has frontmatter."""
    found = {}
    for path in sorted(knowledge_dir.glob("*.md")):
        dashboard = parse_dashboard(path.read_text(encoding="utf-8"), symbols, f"knowledge/{path.name}")
        if dashboard is not None:
            found[path.name] = dashboard
    return found


def dashboard_symbols(dashboards: dict[str, dict]) -> set[str]:
    return {item["symbol"] for dashboard in dashboards.values()
            for item in [*dashboard["rules"], *dashboard["watch"]] if "symbol" in item}


def rules_named_in(text: str, dashboards: dict[str, dict]) -> list[tuple[str, dict, dict]]:
    """(file name, dashboard, rule) for every frontmatter rule whose name appears in `text`."""
    return [(name, dashboard, rule) for name, dashboard in dashboards.items()
            for rule in dashboard.get("rules") or [] if rule["name"] in text]
