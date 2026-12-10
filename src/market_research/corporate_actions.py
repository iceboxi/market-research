"""Taiwan corporate actions for paper-order replay (#218, #249): FinMind dividend, split and reduction tables.

Invariant: only a successful query with no rows means "no actions". A failed or malformed
query raises CorporateActionsUnavailable, so the caller marks the order not_evaluated instead of
pricing it as if nothing happened.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, timedelta

import httpx

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
DIVIDEND = "TaiwanStockDividend"
SPLIT = "TaiwanStockSplitPrice"
REDUCTION = "TaiwanStockCapitalReductionReferencePrice"
DATASETS = (DIVIDEND, SPLIT, REDUCTION)
# The dividend table's start_date filters on its record `date`, 6–8 days after the ex-date in every
# row checked (2330 ex 2026-12-10, date 2026-12-16); the lead keeps a row whose date precedes its
# ex-date in the result. Rows whose ex-dates are all before `since` are skipped unvalidated.
DIVIDEND_LEAD = timedelta(days=31)
TW_SYMBOL = re.compile(r"(\d{4,6}[A-Z]?)\.(TW|TWO)")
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
    match = TW_SYMBOL.fullmatch(symbol)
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
    if (not isinstance(payload, dict) or payload.get("msg") != "success" or payload.get("status", 200) != 200
            or not isinstance(payload.get("data"), list)):
        message = f"{payload.get('msg')} status={payload.get('status')}" if isinstance(payload, dict) else type(payload).__name__
        raise CorporateActionsUnavailable(f"FinMind {dataset} {stock_id}：{message}")
    if not all(isinstance(row, dict) for row in payload["data"]):
        raise CorporateActionsUnavailable(f"FinMind {dataset} {stock_id}：資料列不是物件")
    return payload["data"]


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _require(row: dict, fields, dataset: str) -> None:
    missing = [name for name in fields if name not in row or row[name] is None]
    if missing:
        raise CorporateActionsUnavailable(f"FinMind {dataset} {row.get('date')} 缺欄位 {missing}")


def _amount(row: dict, *fields) -> float:
    total = 0.0
    for name in fields:
        value = row[name]
        if not _finite(value) or value < 0:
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


def _dividends(rows: list[dict], since: date) -> list[Action]:
    cash: dict[date, float] = {}
    stock: dict[date, float] = {}
    for row in rows:
        _require(row, DIVIDEND_FIELDS, DIVIDEND)
        cash_day = _ex_date(row["CashExDividendTradingDate"])
        stock_day = _ex_date(row["StockExDividendTradingDate"])
        if cash_day and cash_day >= since:
            amount = _amount(row, "CashEarningsDistribution", "CashStatutorySurplus")
            if amount > 0:
                cash[cash_day] = cash.get(cash_day, 0.0) + amount
        if stock_day and stock_day >= since:
            amount = _amount(row, "StockEarningsDistribution", "StockStatutorySurplus")
            if amount > 0:
                stock[stock_day] = stock.get(stock_day, 0.0) + amount
    return ([Action(day, "cash_dividend", cash=value) for day, value in cash.items()]
            + [Action(day, "stock_dividend", share_factor=1.0 + value / 10.0) for day, value in stock.items()])


def _price_ratio(rows: list[dict], dataset: str, fields, kind: str) -> list[Action]:
    actions = []
    for row in rows:
        _require(row, fields, dataset)
        _, before_field, after_field = fields
        before, after = row[before_field], row[after_field]
        if not all(_finite(x) and x > 0 for x in (before, after)):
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
    # Split and reduction rows are dated on the first session after the action, so `since` filters them.
    actions = (_dividends(_rows(get, DIVIDEND, stock_id, since - DIVIDEND_LEAD), since)
               + _price_ratio(_rows(get, SPLIT, stock_id, since), SPLIT, SPLIT_FIELDS, "split")
               + _price_ratio(_rows(get, REDUCTION, stock_id, since), REDUCTION, REDUCTION_FIELDS, "reduction"))
    return sorted((a for a in actions if a.date >= since), key=lambda a: (a.date, a.kind))
