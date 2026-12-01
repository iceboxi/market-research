"""Prediction review (#183): when each ledger prediction starts, when it is due, and its status.

A prediction starts at the latest completed TWSE session when it first appeared on main (First
seen), so nothing written after the fact can count. A due price prediction is judged from
official daily bars: the check session is the horizon-th bar after the start, so a closed day
never counts. A held claim is a miss on the first session that breaks its level, before it is
due, because no later price can change that outcome. Missing bars or a failed source leave a due
prediction not_evaluated, never a miss. Nothing here writes to the repository: every status is
derived again from the ledger, its git history and prices on each run.
"""
from __future__ import annotations

from datetime import date, datetime

import exchange_calendars as xcals
import pandas as pd

from .market_calendar import expected_complete_session
# Same split handling as the core-ETF price watch; shared within the package.
from .price_watch import MAX_UNADJUSTED_DAY_RATIO, _reference_scale as reference_scale

STATUS_LABELS = {"pending": "未到期", "withdrawn": "已撤回", "void": "作廢", "hit": "命中",
                 "miss": "未命中", "not_evaluated": "未評估", "awaiting_review": "待人工判定"}
VOID_REASONS = {"late_entry": "事件發生後才合併", "edited": "合併後改過"}
# Only these may change after First seen; any other field change voids the prediction.
MUTABLE_FIELDS = {"withdrawn", "review"}
TIME_FIELDS = {"event_time", "written_at"}
SYMBOL_NAMES = {"TAIEX": "加權指數"}
TRIGGER_LABELS = {"weekly": "週預測", "event": "事件預測", "inference": "推論轉預測"}


def start_session(first_seen: datetime, closed_sessions=()):
    """Latest completed TW session at First seen (close + 60 minutes, as the pipeline uses)."""
    return expected_complete_session("tw", first_seen, closed_sessions)


def expected_check_session(start, horizon: int):
    """The horizon-th XTAI session after start; None when beyond the published calendar."""
    calendar = xcals.get_calendar("XTAI")
    try:
        window = calendar.sessions_window(pd.Timestamp(start), horizon + 1)
    except ValueError:  # RequestedSessionOutOfBounds: the calendar is published about a year ahead
        return None
    return window[-1].date()


def _number(value):
    return f"{value:,.2f}" if isinstance(value, float) and not value.is_integer() else f"{value:,}"


def _held_price(claim):
    return "收盤" if claim["basis"] == "close" else ("最低價" if claim["op"] == ">" else "最高價")


def claim_text(claim: dict, horizon: int) -> str:
    """One readable line for the condition, in the knowledge base's wording."""
    if claim["kind"] == "manual":
        return claim["text"]
    name = SYMBOL_NAMES.get(claim["symbol"], claim["symbol"])
    if claim["kind"] == "range":
        return f"{name} 第 {horizon} 個交易日收盤在 {_number(claim['low'])}–{_number(claim['high'])} 之間"
    op = claim["op"]
    if claim["kind"] == "return":
        return f"{name} {horizon} 個交易日報酬 {op} {claim['threshold_pct']:g}%"
    level = _number(claim["level"])
    if claim["kind"] == "close_at_check":
        return f"{name} 第 {horizon} 個交易日收盤 {op} {level}"
    return f"{name} {horizon} 個交易日內每天{_held_price(claim)} {op} {level}"


def _normalized(key, value):
    """Field values as YAML loaded them, with quoting differences on time fields removed."""
    if key in TIME_FIELDS:
        try:
            return datetime.fromisoformat(str(value)).isoformat()
        except ValueError:
            return value
    return value


def edited_fields(original: dict, current: dict) -> list[str]:
    """Fields other than withdrawn and review whose values differ from the First seen version."""
    keys = (set(original) | set(current)) - MUTABLE_FIELDS
    return sorted(k for k in keys
                  if _normalized(k, original.get(k)) != _normalized(k, current.get(k)))


def deleted(entries: list[dict], history: dict) -> list[dict]:
    """Ids that once reached main and are no longer in the ledger, with their First seen."""
    present = {entry["id"] for entry in entries}
    return [{"id": pid, "first_seen": item["first_seen"].isoformat(),
             "condition": claim_text(item["entry"]["claim"], item["entry"]["horizon_sessions"])
             if isinstance(item.get("entry"), dict) and "claim" in item["entry"] else None}
            for pid, item in history.items() if pid not in present]


# ---------------------------------------------------------------- judging

def _start_basis(frame, start_bar, check):
    """Prices on the start session's basis, or a reason they cannot be compared.

    TWSE reference breaks (splits) are undone as the price watch does; a large unexplained gap
    inside the window, or any such gap where the source has no reference price, is not judged.
    """
    dates = [pd.Timestamp(d).date() for d in frame.index]
    try:
        scale, _, _, gaps = reference_scale(frame)
    except ValueError:  # no reference price (TPEx via FinMind): compare raw, refuse split-sized gaps
        close = frame["close"].astype(float).to_numpy()
        gaps = [dates[i] for i in range(1, len(dates))
                if max(close[i] / close[i - 1], close[i - 1] / close[i]) > MAX_UNADJUSTED_DAY_RATIO]
        scale = pd.Series(1.0, index=frame.index)
    inside = [d.isoformat() for d in gaps if start_bar < d <= check]
    if inside:
        return None, f"價格斷層無法還原：{', '.join(inside)}"
    factor = scale / float(scale.iloc[dates.index(start_bar)])
    prices = frame[["open", "high", "low", "close"]].astype(float).mul(factor, axis=0)
    prices.index = dates
    return prices, None


def _first_breach(claim, prices, window) -> dict | None:
    """{breach_session, breach_price} of the first session where a held claim broke its level, else None."""
    above = claim["op"] == ">"
    column = "close" if claim["basis"] == "close" else ("low" if above else "high")
    for day in window:
        price = float(prices.loc[day, column])
        if not (price > claim["level"] if above else price < claim["level"]):
            return {"breach_session": day.isoformat(), "breach_price": round(price, 4)}
    return None


def _early_miss(claim, frame, start_bar, window):
    """The first session in a partial window where a held claim already broke its level, else None."""
    prices, reason = _start_basis(frame, start_bar, window[-1])
    if reason:
        return None
    breach = _first_breach(claim, prices, window)
    if breach is None:
        return None
    return {"status": "miss", "decided_early": True, "start_bar": start_bar.isoformat(),
            "start_close": round(float(prices.loc[start_bar, "close"]), 4), **breach}


def judge(claim: dict, horizon: int, start, frame: pd.DataFrame, latest) -> dict:
    """Status and evidence for one price claim from official daily bars.

    Before the check session only a held claim can be decided (a miss on its first breach);
    anything else stays pending.
    """
    dates = [pd.Timestamp(d).date() for d in frame.index]
    before = [d for d in dates if d <= start]
    if not before:
        return {"status": "not_evaluated", "reason": f"缺起算日 {start} 以前的行情"}
    start_bar = before[-1]  # a closed start day falls back to the session before it
    after = [d for d in dates if start_bar < d <= latest]
    if len(after) < horizon:
        early = _early_miss(claim, frame, start_bar, after) if claim["kind"] == "held" and after else None
        if early:
            return early
        if dates[-1] >= latest:
            return {"status": "pending", "reason": f"休市使檢查日延後（已有 {len(after)}／{horizon} 個交易日）"}
        return {"status": "not_evaluated", "reason": f"缺 {latest} 以前的行情（最新 {dates[-1]}）"}
    window = after[:horizon]
    check = window[-1]
    prices, reason = _start_basis(frame, start_bar, check)
    if reason:
        return {"status": "not_evaluated", "reason": reason}
    start_close, check_close = float(prices.loc[start_bar, "close"]), float(prices.loc[check, "close"])
    detail = {"start_bar": start_bar.isoformat(), "start_close": round(start_close, 4),
              "check_session": check.isoformat(), "check_close": round(check_close, 4)}
    above = claim.get("op") == ">"
    if claim["kind"] == "range":
        hit = claim["low"] <= check_close <= claim["high"]
    elif claim["kind"] == "return":
        pct = (check_close / start_close - 1) * 100
        detail["return_pct"] = round(pct, 4)
        hit = pct > claim["threshold_pct"] if above else pct < claim["threshold_pct"]
    elif claim["kind"] == "close_at_check":
        hit = check_close > claim["level"] if above else check_close < claim["level"]
    else:
        column = "close" if claim["basis"] == "close" else ("low" if above else "high")
        series = prices.loc[window, column]
        session = series.idxmin() if above else series.idxmax()
        extreme = float(series.loc[session])
        detail.update(extreme=round(extreme, 4), extreme_session=session.isoformat())
        hit = extreme > claim["level"] if above else extreme < claim["level"]
        if not hit:  # the day it was decided, which the knowledge site lists results by (#224)
            detail.update(_first_breach(claim, prices, window))
    return {"status": "hit" if hit else "miss", **detail}


def result_text(record: dict) -> str:
    """The evidence behind a status, for the Issue body and comments."""
    if record.get("decided_early"):
        return (f"{record['breach_session']} {_held_price(record['claim'])} {record['breach_price']:,.2f}，"
                f"未到檢查日就確定；{record['start_bar']} 收 {record['start_close']:,.2f}")
    if record["status"] not in ("hit", "miss") or "check_close" not in record:
        return record.get("reason") or ""
    claim = record["claim"]
    if claim["kind"] == "return":
        text = f"報酬 {record['return_pct']:+.2f}%"
    elif claim["kind"] == "held":
        price = "收盤" if claim["basis"] == "close" else "價"
        text = f"期間{'最低' if claim['op'] == '>' else '最高'}{price} {record['extreme']:,.2f}（{record['extreme_session']}）"
    else:
        text = f"檢查日收盤 {record['check_close']:,.2f}"
    return (f"{text}；{record['start_bar']} 收 {record['start_close']:,.2f} → "
            f"{record['check_session']} 收 {record['check_close']:,.2f}")


# ---------------------------------------------------------------- base rate and scorecard

BASE_RATE_YEARS = 5


def base_rate_since(start):
    """First day of the base-rate lookback for a prediction that starts on `start`."""
    return start.replace(year=start.year - BASE_RATE_YEARS) if not (start.month == 2 and start.day == 29) \
        else start.replace(year=start.year - BASE_RATE_YEARS, day=28)


def base_rate(claim: dict, horizon: int, start, frame: pd.DataFrame) -> dict:
    """Share of same-length windows in the 5 years before `start` that met the same condition.

    Only bars up to the start session are used. Level conditions become a return relative to
    the start close. Windows crossing a price gap that cannot be undone are skipped.
    """
    dates = [pd.Timestamp(d).date() for d in frame.index]
    before = [d for d in dates if d <= start]
    if not before:
        return {"status": "not_evaluated", "reason": f"缺起算日 {start} 以前的行情", "retry": True}
    start_bar = before[-1]
    cutoff = base_rate_since(start)
    calendar = xcals.get_calendar("XTAI")
    first = dates[0]
    if first > cutoff and len(calendar.sessions_in_range(pd.Timestamp(cutoff), pd.Timestamp(first))) > 1:
        return {"status": "not_evaluated", "reason": f"歷史不足 {BASE_RATE_YEARS} 年（最早 {first}，需要 {cutoff}）",
                "retry": False}
    upto = frame.loc[[d <= start_bar for d in dates]]
    prices, reason = _start_basis(upto, start_bar, start_bar)
    if reason:  # a gap at the start bar itself is impossible; kept for symmetry
        return {"status": "not_evaluated", "reason": reason, "retry": False}
    try:
        _, _, _, gaps = reference_scale(upto)
    except ValueError:
        close = upto["close"].astype(float).to_numpy()
        days = list(prices.index)
        gaps = [days[i] for i in range(1, len(days))
                if max(close[i] / close[i - 1], close[i - 1] / close[i]) > MAX_UNADJUSTED_DAY_RATIO]
    days = list(prices.index)
    gap_index = {days.index(g) for g in gaps}
    close = prices["close"].to_numpy()
    above = claim.get("op") == ">"
    start_close = float(prices.loc[start_bar, "close"])
    if claim["kind"] == "range":
        low, high = claim["low"] / start_close - 1, claim["high"] / start_close - 1

        def met(change):
            return low <= change <= high
    else:
        threshold = claim["threshold_pct"] / 100 if claim["kind"] == "return" else claim["level"] / start_close - 1

        def met(change):
            return change > threshold if above else change < threshold
    column = None
    if claim["kind"] == "held":
        column = prices["close" if claim["basis"] == "close" else ("low" if above else "high")].to_numpy()
    hits = windows = 0
    last = len(days) - 1
    for i, day in enumerate(days):
        if day < cutoff or i + horizon > last:
            continue
        if any(i < g <= i + horizon for g in gap_index):
            continue
        if column is None:
            change = close[i + horizon] / close[i] - 1
        else:
            span = column[i + 1:i + horizon + 1]
            change = (span.min() if above else span.max()) / close[i] - 1
        windows += 1
        hits += bool(met(change))
    if not windows:
        return {"status": "not_evaluated", "reason": "沒有可比較的窗口", "retry": False}
    return {"status": "available", "rate": round(float(hits) / windows, 4), "windows": windows,
            "from": cutoff.isoformat(), "to": start_bar.isoformat()}


def brier(probability: float, hit: bool) -> float:
    return (probability - (1.0 if hit else 0.0)) ** 2


def _mean(values):
    return sum(values) / len(values) if values else None


def scorecard(records: list[dict]) -> list[dict]:
    """Rows for all judged predictions and for each method version.

    Judged = hit or miss, including manual outcomes. Brier compares each probability with the
    outcome; on the predictions that have a base rate, it is set beside the base rate's own Brier.
    """
    judged = [r for r in records if r["status"] in ("hit", "miss")]
    groups = {"全部": judged}
    for r in judged:
        label = f"{r['method']} {r['method_version']}" if r.get("method_version") else r["method"]
        groups.setdefault(label, []).append(r)
    rows = []
    for label, items in groups.items():
        hits = [r["status"] == "hit" for r in items]
        based = [r for r in items if (r.get("base_rate") or {}).get("status") == "available"]
        rows.append({
            "label": label, "judged": len(items),
            "hit_rate": _mean([float(h) for h in hits]),
            "mean_probability": _mean([r["probability"] for r in items]),
            "brier": _mean([brier(r["probability"], r["status"] == "hit") for r in items]),
            "with_base": len(based),
            "brier_with_base": _mean([brier(r["probability"], r["status"] == "hit") for r in based]),
            "base_brier": _mean([brier(r["base_rate"]["rate"], r["status"] == "hit") for r in based]),
        })
    return rows


def range_coverage(records: list[dict]) -> list[dict]:
    """Judged range predictions by stated probability: how often the close fell inside, and how wide.

    A well-calibrated 0.8 range holds the close about 80% of the time; the width, relative to
    the start close, shows whether that coverage came from a useful interval or a very wide one.
    """
    groups = {}
    for r in records:
        if (r.get("claim") or {}).get("kind") == "range" and r["status"] in ("hit", "miss"):
            groups.setdefault(r["probability"], []).append(r)
    rows = []
    for probability in sorted(groups):
        items = groups[probability]
        inside = sum(r["status"] == "hit" for r in items)
        widths = [(r["claim"]["high"] - r["claim"]["low"]) / r["start_close"] * 100
                  for r in items if r.get("start_close")]
        rows.append({"probability": probability, "judged": len(items), "inside": inside,
                     "coverage": inside / len(items), "mean_width_pct": _mean(widths)})
    return rows


# ---------------------------------------------------------------- weekly reminder

def week_of(session) -> str:
    year, week, _ = session.isocalendar()
    return f"{year}-W{week:02d}"


def weekly_reminder(records: list[dict], now: datetime, closed_sessions=()):
    """The ISO week whose last session needs a reminder to write next week's prediction, else None.

    It is due on the run whose latest completed session is the last one of its week (exchange
    holidays and confirmed closures skipped), when no weekly prediction is still open and none
    started within the last 5 sessions.
    """
    calendar = xcals.get_calendar("XTAI")
    latest = expected_complete_session("tw", now, closed_sessions)
    closed = {pd.Timestamp(day).date() for day in closed_sessions}
    following = calendar.next_session(pd.Timestamp(latest)).date()
    while following in closed:
        following = calendar.next_session(pd.Timestamp(following)).date()
    if following.isocalendar()[:2] == latest.isocalendar()[:2]:
        return None
    recent = {session.date() for session in calendar.sessions_window(pd.Timestamp(latest), -5)}
    for record in records:
        if record["trigger"] != "weekly":
            continue
        if record["status"] in ("pending", "not_evaluated"):
            return None
        if record["start_session"] and date.fromisoformat(record["start_session"]) in recent:
            return None
    return week_of(latest)


# ---------------------------------------------------------------- evaluation

def evaluate(entries: list[dict], history: dict, now: datetime, bars_fn=None,
             closed_sessions=()) -> list[dict]:
    """One record per ledger entry: First seen, start, check session and status.

    `history` maps an id to {"first_seen": aware datetime, "entry": the First seen version} from
    main's git history; an id missing from it has not reached main yet and stays pending without
    a start. A field other than withdrawn or review that changed since First seen voids it. `bars_fn(symbol, since)`
    returns official daily bars from `since`; it is called once per symbol for due price
    predictions and for held predictions not yet due (to catch a breach). A raised error leaves
    the due ones not_evaluated and the others pending, and marks both with `source_error`.
    """
    latest = expected_complete_session("tw", now, closed_sessions)
    records, due, watch = [], [], []
    for entry in entries:
        pid, horizon = entry["id"], entry["horizon_sessions"]
        seen = (history.get(pid) or {}).get("first_seen")
        record = {
            "id": pid, "trigger": entry["trigger"], "method": entry["method"],
            "method_version": entry.get("method_version"), "claim": entry["claim"],
            "condition": claim_text(entry["claim"], horizon), "probability": entry["probability"],
            "horizon_sessions": horizon, "decision": entry.get("decision"),
            "first_seen": seen.isoformat() if seen else None,
            "start_session": None, "expected_check_session": None, "status": "pending",
            "reason": None,
        }
        records.append(record)
        if seen is None:
            record["reason"] = "尚未合併到 main"
            continue
        start = start_session(seen)
        check = expected_check_session(start, horizon)
        record.update(start_session=start.isoformat(),
                      expected_check_session=check.isoformat() if check else None)
        original = (history.get(pid) or {}).get("entry")
        changed = edited_fields(original, entry) if isinstance(original, dict) else []
        if changed:
            record.update(status="void", void_reason="edited",
                          reason=f"{VOID_REASONS['edited']}：{'、'.join(changed)}")
        elif entry["trigger"] == "event" and seen > datetime.fromisoformat(str(entry["event_time"])):
            record.update(status="void", void_reason="late_entry", reason=VOID_REASONS["late_entry"])
        elif "withdrawn" in entry:
            withdrawn = entry["withdrawn"]
            record.update(status="withdrawn", reason=f"{withdrawn['date']} 撤回：{withdrawn['reason']}")
        elif entry["claim"]["kind"] == "manual":
            outcome = (entry.get("review") or {}).get("outcome")
            if outcome:
                record.update(status=outcome, reason=f"人工判定（{entry['review']['date']}）")
            elif check is not None and latest >= check:
                record.update(status="awaiting_review", reason="已到期，請在回顧寫 review.outcome")
        elif check is not None and latest >= check:
            due.append((record, start))
        else:
            if check is None:
                record["reason"] = "檢查日超出交易所行事曆，之後再推算"
            if entry["claim"]["kind"] == "held":
                watch.append((record, start))
    frames, fetch = {}, due + watch
    for record, start in fetch:
        symbol = record["claim"]["symbol"]
        if symbol not in frames:
            since = min(s for r, s in fetch if r["claim"]["symbol"] == symbol)
            try:
                if bars_fn is None:
                    raise RuntimeError("沒有行情來源")
                frames[symbol] = bars_fn(symbol, since)
            except Exception as error:  # one symbol's source failure never blocks the others
                frames[symbol] = error
    for record, start in due:
        frame = frames[record["claim"]["symbol"]]
        if isinstance(frame, Exception):
            error = f"{type(frame).__name__}：{frame}"
            record.update(status="not_evaluated", reason=f"行情取得失敗：{error}", source_error=error)
            continue
        record.update(judge(record["claim"], record["horizon_sessions"], start, frame, latest))
    for record, start in watch:  # not due: only a breach changes the status
        frame = frames[record["claim"]["symbol"]]
        if isinstance(frame, Exception):
            record["source_error"] = f"{type(frame).__name__}：{frame}"
            continue
        result = judge(record["claim"], record["horizon_sessions"], start, frame, latest)
        if result["status"] == "miss":
            record.update(result, reason=None)
    return records


# ---------------------------------------------------------------- dashboard (#211)

ATR_SESSIONS = 14
INDEX_SYMBOL = "TAIEX"


def _atr(frame: pd.DataFrame) -> float | None:
    """14-session arithmetic mean True Range including the latest bar (docs/TECHNICAL_PRICE_CONTEXT.md)."""
    if len(frame) < ATR_SESSIONS + 1:
        return None
    high, low, close = (frame[c].astype(float).to_numpy() for c in ("high", "low", "close"))
    ranges = [max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
              for i in range(len(frame) - ATR_SESSIONS, len(frame))]
    return float(sum(ranges) / ATR_SESSIONS)


def snapshot(symbols, bars_fn, since) -> tuple[dict, dict]:
    """({symbol: latest completed close, previous close, change}, {symbol: frame}).

    One symbol's failure is reported as not_evaluated and never blocks the others. ATR is only
    computed for the index: stock bars can carry split breaks the snapshot does not rescale.
    """
    public, frames = {}, {}
    for symbol in sorted(symbols):
        try:
            frame = bars_fn(symbol, since)
            if frame is None or len(frame) < 2:
                raise ValueError("行情少於 2 個交易日")
        except Exception as error:  # isolation: the snapshot is extra to the review
            public[symbol] = {"status": "not_evaluated", "reason": f"{type(error).__name__}：{error}"}
            continue
        frames[symbol] = frame
        close, previous = float(frame["close"].iloc[-1]), float(frame["close"].iloc[-2])
        item = {"status": "available", "date": pd.Timestamp(frame.index[-1]).date().isoformat(),
                "close": round(close, 4), "prev_close": round(previous, 4),
                "change_pct": round((close / previous - 1) * 100, 4)}
        if symbol == INDEX_SYMBOL:
            atr = _atr(frame)
            item["atr14"] = round(atr, 4) if atr is not None else None
            item["atr14_pct"] = round(atr / close * 100, 4) if atr is not None else None
        public[symbol] = item
    return public, frames


def claim_levels(record: dict, frame: pd.DataFrame | None = None) -> list[dict]:
    """The price lines a pending price claim watches; a return threshold needs its start close."""
    claim = record["claim"]
    kind = claim["kind"]
    if kind in ("held", "close_at_check"):
        return [{"role": "level", "price": float(claim["level"])}]
    if kind == "range":
        return [{"role": "low", "price": float(claim["low"])}, {"role": "high", "price": float(claim["high"])}]
    if kind == "return" and frame is not None and record.get("start_session"):
        start = date.fromisoformat(record["start_session"])
        closes = [(pd.Timestamp(d).date(), float(c)) for d, c in frame["close"].items()]
        before = [c for d, c in closes if d <= start]
        if before:
            return [{"role": "threshold", "price": before[-1] * (1 + claim["threshold_pct"] / 100)}]
    return []


def attach_distances(records: list[dict], public: dict, frames: dict) -> None:
    """Add `levels` with distance_pct from the latest close to every pending price prediction."""
    for record in records:
        claim = record["claim"]
        if record["status"] != "pending" or claim["kind"] == "manual":
            continue
        latest = public.get(claim["symbol"]) or {}
        if latest.get("status") != "available":
            continue
        levels = claim_levels(record, frames.get(claim["symbol"]))
        for level in levels:
            level["price"] = round(level["price"], 4)
            level["distance_pct"] = round((level["price"] / latest["close"] - 1) * 100, 4)
        record["levels"] = levels
