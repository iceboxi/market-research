"""Dashboard views of the knowledge site (#211): the overview, the predictions page and topic status panels.

Presentation only, over three sources: topic frontmatter (current state), the review run's
dashboard.json (snapshot, records, scorecard) and the prediction ledger (reasoning). When the
review data is missing, each view shows what the frontmatter and the ledger still can.
"""

from __future__ import annotations

from datetime import date
from functools import lru_cache
import html

import exchange_calendars as xcals
import pandas as pd

from .knowledge_dashboard import STATE_LABELS
from .prediction_review import claim_text

INDEX = "TAIEX"
STATUS_BADGES = {"hit": "命中", "miss": "未命中", "pending": "進行中", "awaiting_review": "待回顧",
                 "not_evaluated": "未評估", "void": "作廢", "withdrawn": "撤回"}
TRIGGERS = {"weekly": "週預測", "event": "事件預測", "inference": "推論轉預測"}
CAUSES = {"method": "方法錯", "data": "資料錯", "event": "突發事件", "noise": "雜訊", "correct": "判斷正確"}
ACTIONS = {"keep": "保留", "watch": "觀察", "revise": "修改"}
OPEN = ("pending", "awaiting_review", "not_evaluated")
CLOSED = ("void", "withdrawn")
REFERENCE_SCALE_SESSIONS = 5
MIN_JUDGED_FOR_REVIEW = 10  # knowledge/README.md 升版門檻


def _e(value) -> str:
    return html.escape(str(value), quote=True)


def price(value: float) -> str:
    text = f"{value:,.2f}"
    return text[:-3] if text.endswith(".00") else text


def pct(value: float) -> str:
    return f"{value:+.2f}%".replace("-", "−")


def _direction(value: float) -> str:
    return "up" if value > 0 else "down" if value < 0 else ""


def _short(iso: str | None) -> str:
    if not iso:
        return "—"
    day = date.fromisoformat(iso[:10])
    return f"{day.month}/{day.day}"


@lru_cache(maxsize=1)
def _calendar():
    return xcals.get_calendar("XTAI")


def sessions_after(start_iso: str, end_iso: str) -> int | None:
    """Trading sessions in (start, end]; None when either date is outside the published calendar."""
    try:
        sessions = _calendar().sessions_in_range(pd.Timestamp(start_iso) + pd.Timedelta(days=1),
                                                 pd.Timestamp(end_iso))
    except (ValueError, KeyError):
        return None
    return len(sessions)


def latest(data: dict | None, symbol: str) -> dict | None:
    item = ((data or {}).get("snapshot") or {}).get(symbol) or {}
    return item if item.get("status") == "available" else None


def _badge(text: str, kind: str) -> str:
    return f'<span class="badge {kind}">{_e(text)}</span>'


def _distance(level: float, now: dict | None) -> str:
    if not now:
        return ""
    move = (level / now["close"] - 1) * 100
    return f'<span class="dist {_direction(move)}">{pct(move)}</span>'


# ---------------------------------------------------------------- status panels

def rules_html(dashboard: dict, data: dict | None) -> str:
    items = []
    for rule in dashboard.get("rules") or []:
        now = latest(data, rule["symbol"]) if "symbol" in rule else None
        lines = []
        for key, role in (("line", "觸發"), ("release", "解除")):
            if key in rule:
                label = rule.get(f"{key}_label")
                lines.append(f'<div class="lvl"><span class="role">{role}</span><b>{price(rule[key])}</b>'
                             f'{_distance(rule[key], now)}'
                             + (f'<div class="sub">{_e(label)}</div>' if label else "") + "</div>")
        note = f'<div class="sub">{_e(rule["note"])}</div>' if rule.get("note") else ""
        items.append(f'<li class="rule">{_badge(STATE_LABELS[rule["state"]], rule["state"])}'
                     f'<span class="name">{_e(rule["name"])}</span>{"".join(lines)}{note}</li>')
    return f'<ul class="rules">{"".join(items)}</ul>' if items else ""


def watch_html(dashboard: dict, data: dict | None) -> str:
    rows = []
    for item in dashboard.get("watch") or []:
        now = latest(data, item["symbol"])
        close = (f'{price(now["close"])} <span class="dist {_direction(now["change_pct"])}">'
                 f'{pct(now["change_pct"])}</span>') if now else "—"
        level = price(item["level"]) if "level" in item else "—"
        gap = _distance(item["level"], now) if "level" in item and now else "—"
        rows.append(f'<tr><th scope="row">{_e(item["name"])}<div class="sub">{_e(item["symbol"])}</div></th>'
                    f'<td class="stance">{_badge(item["stance"], "watch")}</td><td class="num">{close}</td>'
                    f'<td class="num">{level}</td><td class="num">{gap}</td></tr>')
    if not rows:
        return ""
    label = next((i["level_label"].split("（")[0] for i in dashboard["watch"] if i.get("level_label")), "價位")
    return ('<div class="table-wrap"><table><thead><tr><th>標的</th><th class="stance">判斷</th><th class="num">收盤</th>'
            f'<th class="num">{_e(label)}</th><th class="num">距離</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def status_panel(dashboard: dict, data: dict | None, title: str = "現況", href: str | None = None) -> str:
    heading = f'<a href="{_e(href)}">{_e(title)}</a>' if href else _e(title)
    symbols = [i["symbol"] for i in [*(dashboard.get("rules") or []), *(dashboard.get("watch") or [])] if "symbol" in i]
    dates = sorted({latest(data, s)["date"] for s in symbols if latest(data, s)})
    market = f" · 行情 {_e(_short(dates[-1]))}" if dates else ""
    return (f'<section class="panel status"><div class="panel-head"><h2>{heading}</h2>'
            f'<span class="asof">判斷日 {_e(dashboard["as_of"])}{market}</span></div>'
            f'<p class="summary">{_e(dashboard["summary"])}</p>'
            f'{rules_html(dashboard, data)}{watch_html(dashboard, data)}</section>')


# ---------------------------------------------------------------- predictions

def _role(record: dict, level: dict) -> str:
    claim = record["claim"]
    if level["role"] in ("low", "high"):
        return "區間下緣" if level["role"] == "low" else "區間上緣"
    if level["role"] == "threshold":
        return "報酬門檻"
    if claim["kind"] == "held":
        close = claim.get("basis") == "close"
        if claim["op"] == ">":
            return "收盤守住" if close else "守住"
        return "收盤不站上" if close else "不碰"
    return "收盤高於" if claim["op"] == ">" else "收盤低於"


def _remaining(record: dict, data: dict | None) -> int | None:
    now = latest(data, INDEX)
    check = record.get("expected_check_session")
    return sessions_after(now["date"], check) if now and check else None


def _when(record: dict, data: dict | None) -> str:
    check = record.get("expected_check_session")
    left = _remaining(record, data)
    tail = f" · 剩 {left} 個交易日" if left is not None and record["status"] == "pending" else ""
    return f"{_short(check)} 判定{tail}" if check else "檢查日未定"


def _levels(record: dict) -> str:
    levels = record.get("levels") or []
    side = ""
    if record["claim"]["kind"] == "range" and len(levels) == 2:
        inside = levels[0]["distance_pct"] <= 0 <= levels[1]["distance_pct"]
        side = f'<span class="badge {"hit" if inside else "miss"}">{"現在在區間內" if inside else "現在在區間外"}</span>'
    return side + " ".join(f'<span class="chip">{_role(record, lv)} {price(lv["price"])} '
                    f'<span class="dist {_direction(lv["distance_pct"])}">{pct(lv["distance_pct"])}</span></span>'
                    for lv in record.get("levels") or [])


def key_result(record: dict) -> str:
    """One short line for a judged prediction; the predictions page keeps the full evidence."""
    claim = record["claim"]
    if record.get("decided_early"):
        where = "收盤" if claim.get("basis") == "close" else "盤中"
        return f"{_short(record['breach_session'])} {where} {price(record['breach_price'])}，提前確定"
    if claim["kind"] == "manual":
        return record.get("reason") or "人工判定"
    if "check_close" not in record:
        return ""
    if claim["kind"] == "return":
        return f"報酬 {pct(record['return_pct'])}"
    if claim["kind"] == "held":
        word = "最低" if claim["op"] == ">" else "最高"
        return f"期間{word} {price(record['extreme'])}（{_short(record['extreme_session'])}）"
    return f"{_short(record['check_session'])} 收 {price(record['check_close'])}"


def decided_on(record: dict) -> str:
    return record.get("breach_session") or record.get("check_session") or record.get("expected_check_session") or ""


def _decision(record: dict, entry: dict | None) -> str:
    decision = record.get("decision") or (entry or {}).get("decision")
    parts = []
    if decision:
        parts.append(f'<dl class="kv"><dt>規則</dt><dd>{_e(decision["rule"])}</dd>'
                     f'<dt>命中</dt><dd>{_e(decision["if_hit"])}</dd>'
                     f'<dt>未命中</dt><dd>{_e(decision["if_miss"])}</dd></dl>')
    return "".join(parts)


def _review(entry: dict | None) -> tuple[str, str]:
    """(one line with the review date, cause and action; the note) from the ledger, or empty strings."""
    review = (entry or {}).get("review")
    if not review:
        return "", ""
    line = f'回顧 {_short(str(review["date"]))}：{CAUSES.get(review["cause"], review["cause"])} · ' \
        f'{ACTIONS.get(review["action"], review["action"])}'
    note = " ".join(str(review.get("note") or "").split())
    return line, (f'<dl class="kv"><dt>回顧</dt><dd>{_e(note)}</dd></dl>' if note else "")


def prediction_card(record: dict, entry: dict | None, data: dict | None, full: bool = False) -> str:
    status = record["status"]
    badge = _badge(STATUS_BADGES[status], status) if status in STATUS_BADGES and status != "pending" else ""
    result = key_result(record) if status in ("hit", "miss") else ""
    meta = f'<span class="when">{_e(_when(record, data))}</span>' if status in OPEN else \
        f'<span class="when">{_e(_short(decided_on(record)))}</span>'
    review_line, review_note = _review(entry) if full else ("", "")
    body = [review_note, _decision(record, entry)]
    if full:
        reasoning = " ".join(str((entry or {}).get("reasoning") or "").split())
        if reasoning:
            body.append(f'<p class="reason">{_e(reasoning)}</p>')
        facts = [("類型", TRIGGERS.get(record.get("trigger"), record.get("trigger") or "—")),
                 ("方法", " ".join(x for x in (record.get("method"), record.get("method_version")) if x)),
                 ("起算日", record.get("start_session") or "—"), ("First seen", (record.get("first_seen") or "—")[:16])]
        base = record.get("base_rate") or {}
        if base.get("status") == "available":
            facts.append(("基準率", f'{base["rate"]:.2f}（{base["windows"]:,} 個窗口）'))
        if record.get("reason") and status not in ("hit", "miss"):
            facts.append(("備註", record["reason"]))
        body.append('<dl class="kv">' + "".join(f"<dt>{_e(k)}</dt><dd>{_e(v)}</dd>" for k, v in facts) + "</dl>")
    details = "".join(body)
    summary = ("回顧、理由和規則" if review_note else "理由和規則") if full else "命中、未命中怎麼走"
    return (f'<article class="pred" id="{_e(record["id"])}"><div class="pred-head">{meta}'
            f'<span class="prob">機率 {record["probability"]:.2f}</span>{badge}</div>'
            f'<div class="cond">{_e(record["condition"])}</div>'
            + (f'<div class="result">{_e(result)}</div>' if result else "")
            + (f'<div class="review">{_e(review_line)}</div>' if review_line else "")
            + (f'<div class="chips">{_levels(record)}</div>' if record.get("levels") else "")
            + (f'<details><summary>{_e(record["id"])} · {summary}</summary>{details}</details>' if details else
               f'<div class="sub">{_e(record["id"])}</div>')
            + "</article>")


def _groups(records: list[dict], data: dict | None) -> list[tuple[str, list[dict]]]:
    soon, week, later, review = [], [], [], []
    for record in records:
        if record["status"] == "awaiting_review":
            review.append(record)
            continue
        left = _remaining(record, data)
        (soon if left is not None and left <= 1 else week if left is not None and left <= 5 else later).append(record)
    order = lambda r: (r.get("expected_check_session") or "9999", r["id"])  # noqa: E731
    return [(name, sorted(items, key=order)) for name, items in
            (("待回顧", review), ("下個交易日", soon), ("5 個交易日內", week), ("更遠", later)) if items]


def ladder_rows(dashboards: dict[str, dict], data: dict | None) -> list[dict]:
    """TAIEX price lines from active rules and pending predictions that name a decision rule."""
    rows = []
    for dashboard in dashboards.values():
        for rule in dashboard.get("rules") or []:
            if rule.get("symbol") != INDEX or rule["state"] == "inactive":
                continue
            for key, role in (("line", "觸發"), ("release", "解除")):
                if key in rule:
                    rows.append({"price": rule[key], "name": rule["name"], "role": role, "kind": "rule"})
    for record in (data or {}).get("records") or []:
        if record["status"] != "pending" or not record.get("decision") or record["claim"].get("symbol") != INDEX:
            continue
        for level in record.get("levels") or []:
            rows.append({"price": level["price"], "name": record["id"], "role": _role(record, level),
                         "kind": "prediction", "check": record.get("expected_check_session")})
    merged: dict[float, dict] = {}
    for row in sorted(rows, key=lambda r: (-r["price"], r["kind"] != "rule")):
        key = round(row["price"], 2)
        if key in merged:
            merged[key]["also"].append(row)
        else:
            merged[key] = {**row, "also": []}
    return list(merged.values())


def boundary_lines(dashboards: dict[str, dict]) -> list[dict]:
    """The TAIEX line that would change each rule's state: an active rule's release, otherwise its line."""
    out = []
    for dashboard in dashboards.values():
        for rule in dashboard.get("rules") or []:
            if rule.get("symbol") != INDEX or rule["state"] == "inactive":
                continue
            key = "release" if rule["state"] == "active" and "release" in rule else "line"
            if key in rule:
                out.append({"price": rule[key], "name": rule["name"], "role": "解除" if key == "release" else "觸發"})
    return out


def _ladder_line(row: dict) -> str:
    """A rule keeps its role beside the name; a prediction id links to its card, role and due date below."""
    if row["kind"] != "prediction":
        return f'<div><span class="name">{_e(row["name"])}</span> <span class="role">{_e(row["role"])}</span></div>'
    due = f' · {_short(row["check"])}' if row.get("check") else ""
    return (f'<div><a class="name" href="predictions.html#{_e(row["name"])}">{_e(row["name"])}</a>'
            f'<span class="sub">{_e(row["role"])}{due}</span></div>')


def ladder_html(dashboards: dict[str, dict], data: dict | None) -> str:
    now = latest(data, INDEX)
    rows = ladder_rows(dashboards, data)
    if not rows:
        return ""
    atr = (now or {}).get("atr14")
    out, placed = [], now is None
    for row in rows:
        if not placed and row["price"] < now["close"]:
            out.append(f'<tr class="now"><td class="num">{price(now["close"])}</td><td>現價（{_short(now["date"])}）</td>'
                       '<td></td><td class="atr"></td></tr>')
            placed = True
        move = (row["price"] / now["close"] - 1) * 100 if now else None
        multiple = (row["price"] - now["close"]) / atr if now and atr else None
        what = "".join(_ladder_line(r) for r in [row, *row.get("also", [])])
        out.append(f'<tr class="{row["kind"]}"><td class="num">{price(row["price"])}</td><td>{what}</td>'
                   f'<td class="num"><span class="dist {_direction(move or 0)}">{pct(move) if move is not None else "—"}</span></td>'
                   f'<td class="num atr">{f"{multiple:+.1f}".replace("-", "−") if multiple is not None else "—"}</td></tr>')
    if not placed:
        out.append(f'<tr class="now"><td class="num">{price(now["close"])}</td><td>現價（{_short(now["date"])}）</td>'
                   '<td></td><td class="atr"></td></tr>')
    return ('<div class="table-wrap ladder"><table><thead><tr><th class="num">價位</th><th>線</th>'
            '<th class="num">距現價</th><th class="num atr">ATR</th></tr></thead>'
            f'<tbody>{"".join(out)}</tbody></table></div>')


def scorecard_html(data: dict | None) -> str:
    if data is None:
        return '<p class="sub">判定資料沒有更新。</p>'
    rows = data.get("scorecard") or []
    if not rows:
        return '<p class="sub">還沒有判定的預測。</p>'

    def num(value, digits=2):
        return "—" if value is None else f"{value:.{digits}f}"
    body = []
    for row in rows:
        better = (row["brier_with_base"] is not None and row["base_brier"] is not None
                  and row["brier_with_base"] < row["base_brier"])
        tag = "" if row["judged"] >= MIN_JUDGED_FOR_REVIEW else ' <span class="badge na">累積中</span>'
        body.append(f'<tr><th scope="row">{_e(row["label"])}{tag}</th><td class="num">{row["judged"]}</td>'
                    f'<td class="num">{num(row["hit_rate"])}</td>'
                    f'<td class="num{" good" if better else ""}">{num(row["brier"], 3)}</td>'
                    f'<td class="num">{num(row["base_brier"], 3)}'
                    + (f'<span class="sub">（{row["with_base"]} 筆，同筆 {num(row["brier_with_base"], 3)}）</span>'
                       if row["with_base"] and row["with_base"] != row["judged"] else "") + '</td></tr>')
    coverage = "".join(f'<li>{r["probability"]:.0%} 區間：{r["inside"]}/{r["judged"]} 落在區間內'
                       + (f'，平均寬 {r["mean_width_pct"]:.1f}%' if r.get("mean_width_pct") is not None else "")
                       + "</li>" for r in (data or {}).get("range_coverage") or [])
    return ('<div class="table-wrap"><table><thead><tr><th>方法</th><th class="num">已判定</th>'
            '<th class="num">命中率</th><th class="num">Brier</th><th class="num">基準率 Brier</th></tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>'
            '<p class="sub">Brier 越低越好；基準率 Brier 只算有基準率的預測。不到 10 筆只記錄，不改方法。</p>'
            + (f'<ul class="coverage">{coverage}</ul>' if coverage else ""))


def source_warning(data: dict) -> str:
    """A warning when this run could not read the index, or a prediction's bars (#221)."""
    failed = {r["claim"]["symbol"] for r in data.get("records") or [] if r.get("source_error")}
    if latest(data, INDEX) is None:
        failed.add(INDEX)
    if not failed:
        return ""
    names = "、".join("加權指數" if symbol == INDEX else symbol for symbol in sorted(failed))
    return (f'<div class="todo warn">{_e(names)}行情沒有取得，這次沒有重新判定：'
            '成績和進行中的預測不完整，下次排程會再判定。</div>')


def todo_html(data: dict | None) -> str:
    if data is None:
        return ('<div class="todo warn">行情和判定沒有更新：這次排程沒有產生 dashboard.json，'
                '下面只有知識庫寫下的現況。</div>')
    warning = source_warning(data)
    items = []
    now = latest(data, INDEX)
    for record in data.get("records") or []:
        if record["status"] == "awaiting_review":
            items.append(f'<li><a href="predictions.html#{_e(record["id"])}">{_e(record["id"])}</a> 已到期，'
                         '要在週回顧人工判定</li>')
        elif record["status"] in ("hit", "miss") and now and decided_on(record) == now["date"]:
            items.append(f'<li>{_badge(STATUS_BADGES[record["status"]], record["status"])} '
                         f'<a href="predictions.html#{_e(record["id"])}">{_e(record["id"])}</a> {_e(key_result(record))}</li>')
    if data.get("weekly_reminder"):
        items.append("<li>這週結束後沒有週預測，下週一開盤前要寫新的週預測</li>")
    return warning + (f'<div class="todo"><ul>{"".join(items)}</ul></div>' if items else "")


def overview_html(dashboards: dict[str, dict], data: dict | None, ledger: dict[str, dict],
                  pages: dict[str, str], references: list[tuple[str, str]], paper: str = "") -> str:
    """`pages` maps a topic file name to (href, title) text; `references` lists (href, title); `paper` is
    the 模擬單 panel."""
    now = latest(data, INDEX)
    stats = []
    if now:
        stats.append(f'<div class="stat"><div class="lbl">加權指數</div><div class="big">{price(now["close"])}</div>'
                     f'<div class="dist {_direction(now["change_pct"])}">{pct(now["change_pct"])}</div></div>')
        if now.get("atr14"):
            stats.append(f'<div class="stat"><div class="lbl">14 日 ATR</div><div class="val">{price(round(now["atr14"]))}'
                         f'<span class="sub">（{now["atr14_pct"]:.2f}%）</span></div></div>')
        backup = '<div class="sub">FinMind 備援</div>' if now.get("fallback_reason") else ""
        stats.append(f'<div class="stat"><div class="lbl">行情日</div><div class="val">{_e(now["date"])}</div>'
                     f'{backup}</div>')
        lines = boundary_lines(dashboards)
        if lines:
            near = min(lines, key=lambda r: abs(r["price"] - now["close"]))
            stats.append(f'<div class="stat"><div class="lbl">最近的規則線</div><div class="val">{price(near["price"])} '
                         f'{_distance(near["price"], now)}</div><div class="sub">{_e(near["name"])} {_e(near["role"])}</div></div>')
    statusbar = f'<section class="statusbar">{"".join(stats)}</section>' if stats else ""
    topics = "".join(status_panel(d, data, title, href) for name, d in dashboards.items()
                     for href, title in [pages.get(name, (name, name))])
    records = (data or {}).get("records") or []
    open_records = [r for r in records if r["status"] in OPEN]
    groups = "".join(
        (f'<details class="later"><summary>{_e(name)}（{len(items)} 筆）</summary>' if name == "更遠" else f'<h3>{_e(name)}</h3>')
        + "".join(prediction_card(r, ledger.get(r["id"]), data) for r in items)
        + ("</details>" if name == "更遠" else "")
        for name, items in _groups(open_records, data))
    if not records:
        groups = '<p class="sub">判定資料沒有更新；預測內容見<a href="predictions.html">預測</a>。</p>'
    judged = sorted((r for r in records if r["status"] in ("hit", "miss")), key=decided_on, reverse=True)[:5]
    recent = "".join(f'<li>{_badge(STATUS_BADGES[r["status"]], r["status"])}'
                     f'<a href="predictions.html#{_e(r["id"])}">{_e(r["id"])}</a>'
                     f'<span class="sub">{_e(key_result(r))}</span></li>' for r in judged)
    refs = "".join(f'<li><a href="{_e(href)}">{_e(title)}</a></li>' for href, title in references)
    return f"""<h1 class="sr-only">總覽</h1>
{statusbar}
{todo_html(data)}
<div class="grid two">{topics}</div>
<div class="grid ladder-grid">
<section class="panel"><div class="panel-head"><h2>加權指數價位</h2></div>{ladder_html(dashboards, data) or '<p class="sub">沒有進行中的價位。</p>'}</section>
<section class="panel"><div class="panel-head"><h2>進行中的預測</h2><a class="more" href="predictions.html">全部</a></div>{groups or '<p class="sub">沒有進行中的預測。</p>'}</section>
</div>
<div class="grid two">
<section class="panel"><div class="panel-head"><h2>最近判定</h2></div>{f'<ul class="recent">{recent}</ul>' if recent else ('<p class="sub">判定資料沒有更新。</p>' if data is None or source_warning(data) else '<p class="sub">還沒有判定的預測。</p>')}</section>
<section class="panel"><div class="panel-head"><h2>成績</h2></div>{scorecard_html(data)}</section>
</div>
{paper}
<section class="panel refs"><div class="panel-head"><h2>參考</h2></div><ul>{refs}</ul></section>
"""


def predictions_html(data: dict | None, ledger: dict[str, dict], run_url: str | None) -> str:
    if data is None:
        cards = "".join(prediction_card({"id": pid, "status": "unknown", "claim": e["claim"],
                                         "condition": claim_text(e["claim"], e["horizon_sessions"]),
                                         "probability": e["probability"], "decision": e.get("decision"),
                                         "trigger": e.get("trigger"), "method": e.get("method"),
                                         "method_version": e.get("method_version")}, e, None, full=True)
                        for pid, e in reversed(list(ledger.items())))
        return (f'<h1>預測</h1>{todo_html(None)}<p class="lede">非買賣建議。寫法見'
                f'<a href="guide.html#預測紀錄">寫法</a>。</p><section><h2>預測紀錄</h2>{cards}</section>')
    records = data.get("records") or []
    open_records = [r for r in records if r["status"] in OPEN]
    judged = sorted((r for r in records if r["status"] in ("hit", "miss")), key=decided_on, reverse=True)
    closed = [r for r in records if r["status"] in CLOSED]
    source = f'（<a href="{_e(run_url)}">執行紀錄</a>）' if run_url else ""

    def section(title, items, grouped=False):
        if not items:
            return ""
        if grouped:
            inner = "".join(f'<h3>{_e(name)}</h3>' + "".join(prediction_card(r, ledger.get(r["id"]), data, True)
                                                            for r in group) for name, group in _groups(items, data))
        else:
            inner = "".join(prediction_card(r, ledger.get(r["id"]), data, True) for r in items)
        return f'<section><h2>{_e(title)}（{len(items)}）</h2>{inner}</section>'
    return (f'<h1>預測</h1><p class="lede">非買賣建議。資料日期 {_e(data.get("as_of", "—"))}{source}。'
            f'寫法見<a href="guide.html#預測紀錄">寫法</a>。</p>{todo_html(data)}'
            f'<section class="panel"><div class="panel-head"><h2>成績</h2></div>{scorecard_html(data)}</section>'
            + section("進行中", open_records, grouped=True) + section("已判定", judged) + section("作廢、撤回", closed)
            + (f'<section><h2>已刪除（{len(data["deleted"])}）</h2><p class="sub">曾經合併、後來從預測紀錄刪除：'
               f'{_e("、".join(data["deleted"]))}</p></section>' if data.get("deleted") else ""))
