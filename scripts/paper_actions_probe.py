"""Live probe of the FinMind corporate-action tables on Actions (#218 Go condition 2, #249).

Each case names an action that must be found; a forced bad dataset must raise
CorporateActionsUnavailable. Exits non-zero when any case fails. Read-only: no repository,
Issue or Pages writes.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from market_research.corporate_actions import CorporateActionsUnavailable, finmind_get, load_actions

TAIPEI = timezone(timedelta(hours=8))
# (symbol, since, kinds that must appear, market) — each kind is a known past action.
CASES = (
    ("0050.TW", date(2025, 1, 1), ("split", "cash_dividend"), "上市 ETF"),  # 1:4 split effective 2025-06-18
    ("2330.TW", date(2025, 1, 1), ("cash_dividend",), "上市股票"),
    ("8299.TWO", date(2024, 1, 1), ("cash_dividend",), "上櫃股票"),
    ("2408.TW", date(2014, 1, 1), ("reduction",), "上市股票"),    # loss reduction effective 2014-09-09
    ("2317.TW", date(2018, 10, 1), ("reduction",), "上市股票"),   # cash-refund reduction effective 2018-10-26
)


def recording_get(fields: dict):
    def get(params):
        payload = finmind_get(params)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if rows:
            fields.setdefault(params["dataset"], sorted(rows[0]))
        return payload
    return get


def run_case(symbol, since, kinds, market, get) -> dict:
    expect = "、".join(kinds)
    try:
        actions = load_actions(symbol, since, get=get)
    except CorporateActionsUnavailable as error:
        return {"symbol": symbol, "market": market, "expect": expect, "ok": False, "error": str(error)}
    found = [a for a in actions if a.kind in kinds]
    ok = all(any(a.kind == kind for a in found) for kind in kinds)
    return {"symbol": symbol, "market": market, "expect": expect, "since": since.isoformat(), "ok": ok,
            "count_by_kind": {k: sum(a.kind == k for a in actions) for k in sorted({a.kind for a in actions})},
            "sample": [{"date": a.date.isoformat(), "cash": a.cash, "share_factor": round(a.share_factor, 6),
                        "price_before": a.price_before, "price_after": a.price_after} for a in found[:3]]}


def degradation_case(get) -> dict:
    """A dataset FinMind does not serve must surface as unavailable, never as 'no actions'."""
    def bad_get(params):
        return get({**params, "dataset": params["dataset"] + "Invalid"})
    try:
        actions = load_actions("2330.TW", date(2025, 1, 1), get=bad_get)
    except CorporateActionsUnavailable as error:
        return {"case": "invalid dataset", "ok": True, "error": str(error)}
    return {"case": "invalid dataset", "ok": False, "error": f"returned {len(actions)} actions instead of raising"}


def render(report: dict) -> str:
    lines = [f"# FinMind 公司行動三表探測（{report['queried_at']}）", "",
             "| 標的 | 市場 | 要找到 | 結果 | 各類筆數 | 樣本 |", "| --- | --- | --- | --- | --- | --- |"]
    for case in report["cases"]:
        sample = "；".join(f"{s['date']} 現金 {s['cash']:g} 股數 ×{s['share_factor']:g}" for s in case.get("sample", []))
        lines.append(f"| {case['symbol']} | {case['market']} | {case['expect']} | {'通過' if case['ok'] else '失敗'} "
                     f"| {case.get('count_by_kind', case.get('error', ''))} | {sample} |")
    d = report["degradation"]
    lines += ["", f"降級：{d['case']} → {'通過' if d['ok'] else '失敗'}（{d['error']}）", "", "## 欄位", ""]
    lines += [f"- `{name}`：{', '.join(fields)}" for name, fields in sorted(report["fields"].items())]
    lines += ["", f"FinMind 呼叫次數：{report['calls']}（匿名，不帶 token）"]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    fields: dict = {}
    calls = {"n": 0}

    def counted(params):
        calls["n"] += 1
        return recording_get(fields)(params)

    report = {"queried_at": datetime.now(TAIPEI).isoformat(timespec="minutes"),
              "cases": [run_case(*case, counted) for case in CASES]}
    report["degradation"] = degradation_case(counted)
    report["fields"], report["calls"] = fields, calls["n"]
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "paper_actions_probe.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    (args.out / "paper_actions_probe.md").write_text(render(report), encoding="utf-8")
    ok = all(c["ok"] for c in report["cases"]) and report["degradation"]["ok"]
    print(render(report))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
