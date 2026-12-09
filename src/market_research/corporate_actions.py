"""Taiwan corporate actions for paper-order replay (#218, #249): FinMind dividend, split and reduction tables.

Invariant: only a successful query with no rows means "no actions". A failed or malformed
query raises CorporateActionsUnavailable, so the caller marks the order not_evaluated instead of
pricing it as if nothing happened.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

import httpx

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
DIVIDEND = "TaiwanStockDividend"
SPLIT = "TaiwanStockSplitPrice"
REDUCTION = "TaiwanStockCapitalReductionReferencePrice"
DATASETS = (DIVIDEND, SPLIT, REDUCTION)
# The dividend table's start_date filters on its announcement `date`, which precedes the ex-date
# by weeks (2330: announced 2026-11-25, ex 2026-12-10); query this far back and filter on ex-dates.
ANNOUNCEMENT_LEAD = timedelta(days=366)
TW_SYMBOL = re.compile(r"^(\d{4,6}[A-Z]?)\.(TW|TWO)$")
DIVIDEND_FIELDS = ("CashEarningsDistribution", "CashStatutorySurplus", "CashExDividendTradingDate",
                   "StockEarningsDistribution", "StockStatutorySurplus", "StockExDividendTradingDate")
SPLIT_FIELDS = ("date", "before_price", "after_price")
REDUCTION_FIELDS = ("date", "ClosingPriceonTheLastTradingDay", "PostReductionReferencePrice")
TIMEOUT_SECONDS = 30


class CorporateActionsUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Action:
    """One action, effective from `date`: the first session priced after it.

    `cash` is NT$ per pre-action share. `share_factor` multiplies the share count: 1 + stock
    dividend ÷ 10 (par value NT$10), or last close ÷ reference price for a split or a reduction.
    A cash reduction's refund has no FinMind field, so it is folded into that ratio, which is the
    same as reinvesting the refund at the reference price.
    """

    date: date
    kind: str  # cash_dividend | stock_dividend | split | reduction
    cash: float = 0.0
    share_factor: float = 1.0
    price_before: float | None = None
    price_after: float | None = None


def data_id(symbol: str) -> str | None:
    """FinMind id of a TWSE/TPEx symbol; None for TAIEX, which has no corporate actions."""
    if symbol == "TAIEX":
        return None
    match = TW_SYMBOL.match(symbol)
    if not match:
        raise ValueError(f"{symbol} 不是台股代號（例如 2330.TW、8299.TWO）")
    return match.group(1)


def finmind_get(params: dict) -> dict:
    """Anonymous FinMind call; any HTTP or decoding failure becomes CorporateActionsUnavailable."""
    try:
        response = httpx.get(FINMIND_URL, params=params, timeout=TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise CorporateActionsUnavailable(f"FinMind {params.get('dataset')}：{type(error).__name__}：{error}") from error


def _rows(get, dataset: str, stock_id: str, start: date) -> list[dict]:
    payload = get({"dataset": dataset, "data_id": stock_id, "start_date": start.isoformat()})
    if not isinstance(payload, dict) or payload.get("msg") != "success" or not isinstance(payload.get("data"), list):
        message = payload.get("msg") if isinstance(payload, dict) else type(payload).__name__
        raise CorporateActionsUnavailable(f"FinMind {dataset} {stock_id}：{message}")
    return payload["data"]


def _require(row: dict, fields, dataset: str) -> None:
    missing = [name for name in fields if name not in row or row[name] is None]
    if missing:
        raise CorporateActionsUnavailable(f"FinMind {dataset} {row.get('date')} 缺欄位 {missing}")


def _amount(row: dict, *fields) -> float:
    total = 0.0
    for name in fields:
        value = row[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise CorporateActionsUnavailable(f"FinMind {DIVIDEND} {row.get('date')} {name}={value!r}")
        total += float(value)
    return total


def _ex_date(value) -> date | None:
    """An ex-date, or None while the board has not set one yet (empty string)."""
    if value == "":
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as error:
        raise CorporateActionsUnavailable(f"FinMind {DIVIDEND} 除權息日格式不對：{value!r}") from error


def _dividends(rows: list[dict]) -> list[Action]:
    cash: dict[date, float] = {}
    stock: dict[date, float] = {}
    for row in rows:
        _require(row, DIVIDEND_FIELDS, DIVIDEND)
        amount = _amount(row, "CashEarningsDistribution", "CashStatutorySurplus")
        day = _ex_date(row["CashExDividendTradingDate"])
        if amount > 0 and day:
            cash[day] = cash.get(day, 0.0) + amount
        amount = _amount(row, "StockEarningsDistribution", "StockStatutorySurplus")
        day = _ex_date(row["StockExDividendTradingDate"])
        if amount > 0 and day:
            stock[day] = stock.get(day, 0.0) + amount
    return ([Action(day, "cash_dividend", cash=value) for day, value in cash.items()]
            + [Action(day, "stock_dividend", share_factor=1.0 + value / 10.0) for day, value in stock.items()])


def _price_ratio(rows: list[dict], dataset: str, fields, kind: str) -> list[Action]:
    actions = []
    for row in rows:
        _require(row, fields, dataset)
        _, before_field, after_field = fields
        before, after = row[before_field], row[after_field]
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in (before, after)):
            raise CorporateActionsUnavailable(f"FinMind {dataset} {row['date']} 價格不是正數：{before!r}／{after!r}")
        try:
            day = date.fromisoformat(row["date"])
        except (TypeError, ValueError) as error:
            raise CorporateActionsUnavailable(f"FinMind {dataset} 日期格式不對：{row['date']!r}") from error
        actions.append(Action(day, kind, share_factor=before / after, price_before=float(before),
                              price_after=float(after)))
    return actions


def load_actions(symbol: str, since: date, get=finmind_get) -> list[Action]:
    """Actions effective on or after `since`, sorted by date; [] for TAIEX."""
    stock_id = data_id(symbol)
    if stock_id is None:
        return []
    actions = (_dividends(_rows(get, DIVIDEND, stock_id, since - ANNOUNCEMENT_LEAD))
               + _price_ratio(_rows(get, SPLIT, stock_id, since - ANNOUNCEMENT_LEAD), SPLIT, SPLIT_FIELDS, "split")
               + _price_ratio(_rows(get, REDUCTION, stock_id, since - ANNOUNCEMENT_LEAD), REDUCTION,
                              REDUCTION_FIELDS, "reduction"))
    return sorted((a for a in actions if a.date >= since), key=lambda a: (a.date, a.kind))
