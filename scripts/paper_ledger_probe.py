"""Live probe of the paper ledger run on Actions (#218, #255, #252): sample orders through the real sources.

The knowledge site's run replays only registered orders, and none existed when the page shipped, so this
probe feeds `scripts.paper_ledger.payload` a fixed sample: a dca, a listed stock across its ex-dividend
date, a 2x ETF on a TAIEX signal, a TPEx stock and a US stock with SPY, a sector ETF and TWD=X. It also
checks the US loader's split un-adjustment on AAPL's 2020 split against that day's quotes. Exits
non-zero when any symbol or TWD=X fails to load, any order is not_evaluated or the AAPL check fails.
Read-only: the sample is never registered, and the page is an artifact only.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from market_research.corporate_actions import load_actions
from market_research.paper_orders import PaperBook
from market_research.paper_page import paper_html
from market_research.paper_us import load_us_bars
from scripts.paper_ledger import live_sources, payload, summary_lines

TPE = ZoneInfo("Asia/Taipei")
# (merged at, order): each starts at the next TW open. Experimental starts are on or after the
# first stress table (2026-12-10). 2330 goes ex-dividend on its start session (bought ex, no
# dividend) and 8299 on 2026-12-15 (a dividend accrued while held).
SAMPLE = (
    ("2026-09-30T18:00", {"id": "PROBE-0050-dca", "ledger": "verified", "template": "dca", "source": "-",
                          "signal_symbol": "0050.TW", "trade_symbol": "0050.TW", "stress_class": "tw_index_etf",
                          "units": 1, "benchmark": "0050.TW"}),
    ("2026-12-09T18:00", {"id": "PROBE-2330", "ledger": "experimental", "template": "single_leg", "source": "-",
                          "signal_symbol": "2330.TW", "trade_symbol": "2330.TW", "stress_class": "tw_stock", "units": 1,
                          "entry": {"kind": "next_open"}, "exit": {"stop": 1, "max_horizon_sessions": 60},
                          "benchmark": "0050.TW"}),
    ("2026-12-09T18:00", {"id": "PROBE-00631L", "ledger": "experimental", "template": "single_leg", "source": "-",
                          "signal_symbol": "TAIEX", "trade_symbol": "00631L.TW", "stress_class": "tw_2x_etf",
                          "units": 1, "entry": {"kind": "touch", "op": "<=", "level": 999999, "valid_sessions": 5},
                          "exit": {"stop": 1, "max_horizon_sessions": 60}, "benchmark": "0050.TW"}),
    ("2026-12-09T18:00", {"id": "PROBE-8299", "ledger": "experimental", "template": "single_leg", "source": "-",
                          "signal_symbol": "8299.TWO", "trade_symbol": "8299.TWO", "stress_class": "tw_stock",
                          "units": 1, "entry": {"kind": "next_open"}, "exit": {"stop": 1, "max_horizon_sessions": 60},
                          "benchmark": "0050.TW"}),
    # 05:00 ET on 2026-12-10: starts at that day's NYSE open
    ("2026-12-10T18:00", {"id": "PROBE-NET", "ledger": "experimental", "template": "single_leg", "source": "-",
                          "signal_symbol": "NET", "trade_symbol": "NET", "stress_class": "us_stock", "units": 1,
                          "entry": {"kind": "next_open"}, "exit": {"stop": 1, "max_horizon_sessions": 60},
                          "benchmark": "CIBR"}),
)
# AAPL's 4:1 split on 2020-08-31: the raw close the day before and the raw dividend of 2020-08-07,
# which Yahoo serves divided by 4.
SPLIT_CHECK = {"symbol": "AAPL", "since": date(2020, 8, 3), "close": (date(2020, 8, 28), 499.23),
               "dividend": (date(2020, 8, 7), 0.82)}


def sample_history() -> tuple[PaperBook, dict]:
    history = {order["id"]: {"section": "orders", "first_seen": datetime.fromisoformat(merged).replace(tzinfo=TPE),
                             "commit": "probe", "entry": order, "field_first_seen": {}} for merged, order in SAMPLE}
    return PaperBook(orders=tuple(order for _, order in SAMPLE)), history


def split_check() -> dict:
    """AAPL around its 2020 split through load_us_bars, against that day's quotes; never raises."""
    check = SPLIT_CHECK
    try:
        bars, actions = load_us_bars(check["symbol"], check["since"])
        close_day, close = check["close"]
        dividend_day, dividend = check["dividend"]
        got_close = float(bars.loc[close_day, "close"])
        got_dividend = next((a.cash for a in actions if a.date == dividend_day and a.kind == "cash_dividend"), math.nan)
    except Exception as error:  # reported and failed below, like a symbol that does not load
        return {"ok": False, "text": f"{type(error).__name__}：{error}"}
    ok = abs(got_close - close) < 0.01 and abs(got_dividend - dividend) < 0.001
    return {"ok": ok, "text": f"{close_day} 收盤 {got_close:.2f}（當日 {close}）；{dividend_day} 股利 {got_dividend:.4f}"
                              f"（當日 {dividend}）"}


def render(data: dict, check: dict) -> str:
    lines = [f"# 模擬單回放探測（樣本單，未登記；評估日 {data['as_of']}）", "", "## 資料來源", "",
             *summary_lines(data), "", f"美股分割還原（AAPL 2020-08-31 4:1）：{'通過' if check['ok'] else '失敗'}，"
             f"{check['text']}", "", "## 各單", "", "| 單 | 狀態 | 原因 | 報酬 |", "| --- | --- | --- | --- |"]
    for order in data["orders"]:
        ret = (order.get("result") or {}).get("ret")
        lines.append(f"| {order['id']} | {order['status']} | {order['reason']} | {_pct(ret)} |")
    for ledger in data["ledgers"]:
        metrics = ledger["metrics"]
        missing = [p["date"] for p in ledger["nav"] if p["nav"] is None]
        lines.append(f"\n{ledger['name']}：起算 {ledger['start']}，評估到 {metrics['as_of']}，"
                     f"累計 {_pct(metrics['cumulative_return'])}，無法評估 {len(missing)} 天"
                     + (f"（{'、'.join(missing)}）" if missing else ""))
    return "\n".join(lines) + "\n"


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    now, closed, bars_fn = live_sources()
    book, history = sample_history()
    data = payload(book, history, now, bars_fn, load_actions, closed)
    check = split_check()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "paper_probe.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, allow_nan=False),
                                               encoding="utf-8")
    (args.out / "paper_probe.html").write_text(f'<!DOCTYPE html><meta charset="utf-8">{paper_html(data)}', encoding="utf-8")
    (args.out / "paper_probe.md").write_text(render(data, check), encoding="utf-8")
    print(render(data, check))
    failed = [s for s, source in data["sources"].items() if "error" in source["bars"] or "error" in source["actions"]]
    stuck = [o["id"] for o in data["orders"] if o["status"] == "not_evaluated"]
    fx_failed = "error" in (data.get("fx") or {"error": "沒有抓匯率"})
    return 1 if failed or stuck or fx_failed or not check["ok"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
