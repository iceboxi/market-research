"""The 模擬單 page (#218, #255), rendered from the paper run's paper.json.

Presentation only: every number, the cost assumptions included, comes from paper.json, so the page
imports no replay code. Without paper.json it shows the banner and says the data is not updated.
"""
from __future__ import annotations

from datetime import datetime
import html
import json
from pathlib import Path
from zoneinfo import ZoneInfo

BANNER = "非買賣建議、不自動下單、虛擬本金。"
LEVELS_LABEL = "事前登記的模擬單規則價位"
STALE = "資料未更新：這次執行沒有產生模擬單資料。"
STATUS = {"not_started": "待起算", "waiting": "待進場", "holding": "持有", "closed": "已平倉",
          "not_entered": "未進場", "not_evaluated": "無法評估"}
STATUS_BADGE = {"holding": "active", "closed": "hit", "not_entered": "miss", "not_evaluated": "watch"}
LEDGER_TITLES = {"verified": "驗證帳本", "experimental": "實驗帳本（未驗證）"}
LEDGER_NOTES = {"verified": "0050 每月定期定額，台股的基準", "experimental": "事前登記的策略"}
EDITED, DELETED = "合併後改過（照原始版本計算）", "已刪除（仍計入帳本）"
OPS = {"<=": "≤", ">=": "≥"}
HOLD_LABEL = "同檔持有"  # risk-policy.md：個股和 00631L 另外比起算日買進、持有同一檔到出場日
MARKET_LABEL, SECTOR_LABEL = "大盤同期", "同類 ETF"  # 0050 for TW orders, SPY for US ones; the US order's own benchmark
TAIPEI = ZoneInfo("Asia/Taipei")


def _e(value) -> str:
    return html.escape(str(value), quote=True)


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def _money(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


def _rate(value: float) -> str:
    return f"{value * 100:.4f}".rstrip("0").rstrip(".") + "%"


def _taipei(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M（台北）") if iso else "—"


def assumptions_html(a: dict) -> str:
    items = [
        f"成本：買進 {_rate(a['buy_fee'])}；賣出 {_rate(a['sell_fee'])} ＋ 證交稅（ETF {_rate(a['etf_sell_tax'])}、股票 "
        f"{_rate(a['stock_sell_tax'])}）。零滑價、沒有 20 元低消、不含股利稅。基準也扣一樣的成本。",
        f"零股照比例計。1 單位 {_money(a['unit_cash'])} 元；實驗帳本本金 {_money(a['experimental_capital'])} 元，"
        f"現金不計息；驗證帳本每月第一個交易日開盤投入 {_money(a['dca_contribution'])} 元。",
        "成交在下一個交易日開盤；一字鎖死或停牌就順延；中間缺日線的日子照停牌處理，在「說明」標示缺哪一天。資料不足的單和帳本標「無法評估」，不補值。",
        "公司行動照 FinMind 的除權息、分割和減資調整股數與現金；現金減資退還的錢沒有欄位，併進參考價比率，"
        "等於照參考價再投入。超過漲跌幅、公司行動又解釋不了的跳空，那張單標「無法評估」。",
        f"美股：手續費 {_rate(a.get('us_fee', 0.0))}、沒有漲跌幅；價位線用沒有除息調整的原始價，分割會調整。"
        "各單報酬和基準用美元算；帳本用 TWD=X 換成台幣，每個台股收盤取前一個美股收盤和同一天的匯率。",
    ]
    return '<section class="panel"><div class="panel-head"><h2>假設</h2></div><ul>' + "".join(
        f"<li>{_e(item)}</li>" for item in items) + "</ul></section>"


def _stat(label: str, value: str, sub: str = "") -> str:
    sub_html = f'<div class="sub">{_e(sub)}</div>' if sub else ""
    return f'<div class="stat"><div class="lbl">{_e(label)}</div><div class="val">{_e(value)}</div>{sub_html}</div>'


def ledger_html(ledger: dict) -> str:
    name, metrics = ledger["name"], ledger["metrics"]
    head = (f'<div class="panel-head"><h2>{_e(LEDGER_TITLES.get(name, name))}</h2>'
            f'<span class="asof">{_e(LEDGER_NOTES.get(name, ""))}</span></div>')
    if not ledger["nav"]:
        return f'<section class="panel">{head}<p class="sub">還沒有起算的單。</p></section>'
    last = next((p for p in ledger["nav"] if p["date"] == metrics["as_of"]), None)
    stats = [_stat("淨值", _money(last["nav"] if last else None), f"{metrics['as_of'] or '—'} 收盤"),
             _stat("累計報酬", _pct(metrics["cumulative_return"])),
             _stat("最大回撤", _pct(metrics["max_drawdown"])),
             _stat("報酬 ÷ 最大回撤", "—" if metrics["return_over_mdd"] is None else f"{metrics['return_over_mdd']:.2f}")]
    if name == "experimental":
        stats.append(_stat("0050 同期買進持有", _pct(metrics["benchmark_return"])))
    if metrics["annualized_twr"] is None:
        stats.append(_stat("年化", "滿 180 天才算", f"第 {metrics['days']} 天"))
    else:
        stats += [_stat("年化（TWR）", _pct(metrics["annualized_twr"])), _stat("XIRR", _pct(metrics["xirr"]))]
    rule = f"滿 6 個月、10 筆已結算才下結論（目前 {metrics['settled_orders']} 筆）" if name == "experimental" else "滿 6 個月才下結論"
    notes = [f'<span class="badge">{_e(metrics["conclusion"])}</span><span class="sub">{_e(rule)}</span>']
    missing = [p for p in ledger["nav"] if p["nav"] is None]
    if missing:
        notes.append(f'<p class="reason">{len(missing)} 天無法評估，最近 {_e(missing[-1]["date"])}：'
                     f'{_e(missing[-1]["not_evaluated"])}</p>')
    if ledger["nav"][-1]["halted"]:
        notes.append('<p class="reason"><span class="badge watch">停止新增</span>從高點回撤到 −50%，新單要等 resume。</p>')
    for halt in ledger["halts"]:
        notes.append(f'<p class="sub">{_e(halt["date"])} 停止新增：淨值 {_money(halt["nav"])}，高點 {_money(halt["high_water"])}</p>')
    for resume in ledger["resumes"]:
        state = "恢復" if resume["applied"] else "當時沒有停止新增，不生效"
        notes.append(f'<p class="sub">{_e(resume["date"])} {_e(resume["id"])}：{state}</p>')
    return (f'<section class="panel">{head}<div class="statusbar">{"".join(stats)}</div>'
            f'{"".join(notes)}</section>')


def _number(value) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


def levels_text(order: dict) -> str:
    if order.get("template") == "dca":
        return "每月第一個交易日開盤投入"
    entry, exit_ = order.get("entry") or {}, order.get("exit") or {}
    signal = order.get("signal_symbol", "")
    prefix = "" if signal == order.get("trade_symbol") else f"{signal} "
    if entry.get("kind") == "touch":
        parts = [f"進場：{prefix}收盤 {OPS.get(entry['op'], entry['op'])} {_number(entry['level'])}，"
                 f"{entry['valid_sessions']} 個交易日內"]
    else:
        parts = ["進場：下一個開盤"]
    if "stop" in exit_:
        parts.append(f"失效：{prefix}收盤 ≤ {_number(exit_['stop'])}")
    if "target" in exit_:
        parts.append(f"目標：{prefix}收盤 ≥ {_number(exit_['target'])}")
    if "max_horizon_sessions" in exit_:
        parts.append(f"最長 {exit_['max_horizon_sessions']} 個交易日")
    return "；".join(parts)


def _benchmark(result: dict, name: str) -> float | None:
    return next((b["ret"] for b in result.get("benchmarks") or [] if b["name"] == name), None)


def _exit_reason(result: dict) -> str:
    exits = [event for event in result.get("events") or [] if event["kind"] == "exit_signal"]
    return f"{exits[-1]['date']} {exits[-1]['reason']}" if exits else ""


def _benchmarks(entry: dict, result: dict) -> tuple[str, str, str]:
    """(market, sector ETF, same stock) cells; the sector cell names its ETF."""
    order = entry["order"]
    us = not order["trade_symbol"].endswith((".TW", ".TWO"))
    sector = order["benchmark"] if us and order["benchmark"] != "SPY" else None
    sector_ret = _benchmark(result, sector) if sector else None
    return (_pct(_benchmark(result, "SPY" if us else "0050.TW")),
            f"{sector} {_pct(sector_ret)}" if sector and sector_ret is not None else "—",
            _pct(_benchmark(result, "hold:" + entry["trade_symbol"])))


def _order_row(entry: dict) -> str:
    result = entry.get("result") or {}
    reason = entry["reason"] or (_exit_reason(result) if entry["status"] == "closed" else "")
    marks = [text for flag, text in ((entry["edited"], EDITED), (entry["deleted"], DELETED)) if flag]
    gaps = [f"{gap['symbol']} 缺 {'、'.join(gap['dates'])} 日線" for gap in entry["missing_bars"]]
    note = "；".join([*([reason] if reason else []), *gaps, *marks])
    status = entry["status"]
    badge = f'<span class="badge {STATUS_BADGE.get(status, "")}">{_e(STATUS.get(status, status))}</span>'
    return (f'<tr id="{_e(entry["id"])}"><td>{_e(entry["id"])}</td><td>{_e(LEDGER_TITLES.get(entry["ledger"], entry["ledger"]))}</td>'
            f'<td>{_e(entry["trade_symbol"])}</td><td>{badge}</td><td>{_e(levels_text(entry["order"]))}</td>'
            f'<td>{_e(entry["start"] or "—")}</td><td class="num">{_pct(result.get("ret"))}</td>'
            + "".join(f'<td class="num">{_e(cell)}</td>' for cell in _benchmarks(entry, result))
            + f'<td>{_e(note)}</td></tr>')


def orders_html(orders: list[dict]) -> str:
    if not orders:
        return '<p class="sub">還沒有登記的單。</p>'
    numeric = {"報酬", MARKET_LABEL, SECTOR_LABEL, HOLD_LABEL}
    head = "".join(f'<th class="num">{_e(h)}</th>' if h in numeric else f"<th>{_e(h)}</th>"
                   for h in ("單", "帳本", "標的", "狀態", LEVELS_LABEL, "起算", "報酬", MARKET_LABEL, SECTOR_LABEL,
                             HOLD_LABEL, "說明"))
    rows = "".join(_order_row(entry) for entry in orders)
    return f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>'


def sources_html(data: dict) -> str:
    rows = []
    for symbol, source in sorted((data.get("sources") or {}).items()):
        bars, actions = source.get("bars", {}), source.get("actions", {})
        if "error" in bars:
            bar_text = f"失敗：{bars['error']}"
        else:
            backup = f"（備援；主來源：{bars['fallback_reason']}）" if bars.get("fallback_reason") else ""
            bar_text = f"{bars.get('source', '—')}{backup}，{bars.get('first')}～{bars.get('last')}"
        action_text = f"失敗：{actions['error']}" if "error" in actions else f"{actions.get('count', 0)} 筆"
        rows.append(f"<tr><td>{_e(symbol)}</td><td>{_e(source.get('since', '—'))}</td><td>{_e(bar_text)}</td>"
                    f"<td>{_e(action_text)}</td></tr>")
    fx = data.get("fx")
    if fx:
        fx_text = f"失敗：{fx['error']}" if "error" in fx else f"{fx['source']}，{fx['first']}～{fx['last']}"
        rows.append(f"<tr><td>TWD=X</td><td>{_e(fx['since'])}</td><td>{_e(fx_text)}</td><td>—</td></tr>")
    table = ('<div class="table-wrap"><table><thead><tr><th>標的</th><th>抓取起點</th><th>行情</th><th>公司行動</th></tr>'
             f'</thead><tbody>{"".join(rows)}</tbody></table></div>') if rows else '<p class="sub">沒有起算的單，沒有抓資料。</p>'
    return (f'<section class="panel"><div class="panel-head"><h2>資料來源</h2>'
            f'<span class="asof">評估日 {_e(data.get("as_of", "—"))}，產生於 {_e(_taipei(data.get("generated_at")))}</span></div>'
            f'<p class="sub">行情：上市股票和加權指數用證交所官方日線（加權指數失敗時用 FinMind 備援），'
            f'上櫃股票用 FinMind TaiwanStockPrice。公司行動：{_e(data.get("action_source", ""))}。'
            f'美股的行情、除息和分割用 Yahoo Finance（yfinance），匯率用 TWD=X 收盤。</p>'
            f'{table}</section>')


def paper_html(data: dict | None) -> str:
    banner = f'<div class="todo warn"><strong>{_e(BANNER)}</strong></div>'
    if data is None:
        return f'<h1>模擬單</h1>{banner}<p class="sub">{_e(STALE)}</p>'
    ledgers = "".join(ledger_html(ledger) for ledger in data["ledgers"])
    return (f'<h1>模擬單</h1>{banner}<div class="grid two">{ledgers}</div>'
            f'<section class="panel"><div class="panel-head"><h2>各單</h2></div>{orders_html(data["orders"])}</section>'
            f'{sources_html(data)}{assumptions_html(data["assumptions"])}')


def paper_panel(data: dict | None) -> str:
    """The overview's entry to the 模擬單 page."""
    if data is None:
        body = f'<p class="sub">{_e(STALE)}</p>'
    else:
        items = []
        for ledger in data["ledgers"]:
            metrics = ledger["metrics"]
            value = "還沒有起算的單" if not ledger["nav"] else f"累計 {_pct(metrics['cumulative_return'])}（{metrics['as_of'] or '無法評估'}）"
            items.append(f"<li>{_e(LEDGER_TITLES.get(ledger['name'], ledger['name']))}<span class=\"sub\">{_e(value)}</span></li>")
        body = f'<ul class="recent">{"".join(items)}</ul>'
    return (f'<section class="panel"><div class="panel-head"><h2>模擬單</h2><a class="more" href="paper.html">全部</a></div>'
            f'<p class="sub">{_e(BANNER)}</p>{body}</section>')


def load_paper_data(path: Path | None) -> dict | None:
    """The paper run's paper.json, or None when it is missing or unreadable (the page shows 資料未更新)."""
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None
