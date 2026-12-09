from datetime import date

import httpx
import pytest

from market_research import corporate_actions as ca
from market_research.corporate_actions import Action, CorporateActionsUnavailable, load_actions


def dividend(ex_cash="", cash=0.0, ex_stock="", stock=0.0, announced="2026-01-01", **override):
    row = {"date": announced, "stock_id": "2330", "CashEarningsDistribution": cash, "CashStatutorySurplus": 0.0,
           "CashExDividendTradingDate": ex_cash, "StockEarningsDistribution": stock,
           "StockStatutorySurplus": 0.0, "StockExDividendTradingDate": ex_stock}
    row.update(override)
    return row


# Trimmed from live FinMind responses fetched 2026-12-10.
SPLIT_0050 = {"date": "2025-06-18", "stock_id": "0050", "type": "分割", "before_price": 188.65, "after_price": 47.16}
REDUCTION_2408 = {"date": "2014-09-09", "stock_id": "2408", "ClosingPriceonTheLastTradingDay": 8.1,
                  "PostReductionReferencePrice": 80.93, "ReasonforCapitalReduction": "Making up losses"}


def fake_get(tables, calls=None):
    def get(params):
        if calls is not None:
            calls.append(params)
        return {"msg": "success", "status": 200, "data": tables.get(params["dataset"], [])}
    return get


def test_cash_dividend_announced_before_since_is_kept_by_its_ex_date():
    calls = []
    rows = [dividend("2026-12-10", 7.00000137, announced="2026-11-25"),
            dividend("2026-09-11", 6.0, announced="2026-08-25")]
    actions = load_actions("2330.TW", date(2026, 12, 1), get=fake_get({ca.DIVIDEND: rows}, calls))
    assert actions == [Action(date(2026, 12, 10), "cash_dividend", cash=7.00000137)]
    assert {c["start_date"] for c in calls} == {"2025-11-30"}
    assert {c["data_id"] for c in calls} == {"2330"}


def test_dividend_without_an_ex_date_yet_is_not_an_action():
    rows = [dividend("", 3.0, announced="2026-12-01"), dividend("2026-11-20", 2.0, announced="2026-10-30")]
    actions = load_actions("2330.TW", date(2026, 11, 1), get=fake_get({ca.DIVIDEND: rows}))
    assert actions == [Action(date(2026, 11, 20), "cash_dividend", cash=2.0)]


def test_cash_and_stock_parts_become_separate_actions_and_same_day_records_add_up():
    rows = [dividend("2026-07-01", 1.0, "2026-07-08", 1.5),
            dividend("2026-07-01", 0.5, announced="2026-01-02", CashStatutorySurplus=0.25)]
    actions = load_actions("8299.TWO", date(2026, 1, 1), get=fake_get({ca.DIVIDEND: rows}))
    assert actions == [Action(date(2026, 7, 1), "cash_dividend", cash=1.75),
                       Action(date(2026, 7, 8), "stock_dividend", share_factor=1.15)]


def test_split_and_reduction_turn_reference_prices_into_share_factors():
    split = load_actions("0050.TW", date(2025, 1, 1), get=fake_get({ca.SPLIT: [SPLIT_0050]}))
    assert split == [Action(date(2025, 6, 18), "split", share_factor=188.65 / 47.16, price_before=188.65,
                            price_after=47.16)]
    reduction = load_actions("2408.TW", date(2014, 1, 1), get=fake_get({ca.REDUCTION: [REDUCTION_2408]}))
    assert reduction[0].kind == "reduction"
    assert reduction[0].share_factor == pytest.approx(8.1 / 80.93)


def test_actions_from_all_tables_are_merged_in_date_order():
    tables = {ca.DIVIDEND: [dividend("2025-07-21", 1.0)], ca.SPLIT: [SPLIT_0050]}
    kinds = [(a.date.isoformat(), a.kind) for a in load_actions("0050.TW", date(2025, 1, 1), get=fake_get(tables))]
    assert kinds == [("2025-06-18", "split"), ("2025-07-21", "cash_dividend")]


def test_successful_query_with_no_rows_means_no_actions():
    calls = []
    assert load_actions("2330.TW", date(2026, 1, 1), get=fake_get({}, calls)) == []
    assert [c["dataset"] for c in calls] == list(ca.DATASETS)


def test_taiex_has_no_actions_and_makes_no_query():
    def get(params):
        raise AssertionError("TAIEX must not query FinMind")
    assert load_actions("TAIEX", date(2026, 1, 1), get=get) == []


def test_symbol_outside_taiwan_format_is_rejected():
    with pytest.raises(ValueError):
        load_actions("AAPL", date(2026, 1, 1), get=fake_get({}))


@pytest.mark.parametrize("payload", [
    {"msg": "Requests reach the upper limit.", "status": 402},
    {"msg": "success", "status": 200, "data": None},
    ["not", "a", "dict"],
])
def test_unsuccessful_payload_is_unavailable_not_empty(payload):
    with pytest.raises(CorporateActionsUnavailable):
        load_actions("2330.TW", date(2026, 1, 1), get=lambda params: payload)


@pytest.mark.parametrize("tables", [
    {ca.DIVIDEND: [{"date": "2026-01-01", "CashEarningsDistribution": 1.0}]},
    {ca.DIVIDEND: [dividend("2026-07-01", None)]},
    {ca.DIVIDEND: [dividend("2026-07-01", -1.0)]},
    {ca.DIVIDEND: [dividend("2026/07/01", 1.0)]},
    {ca.SPLIT: [{**SPLIT_0050, "after_price": 0}]},
    {ca.SPLIT: [{"date": "2025-06-18", "before_price": 188.65}]},
    {ca.REDUCTION: [{**REDUCTION_2408, "ClosingPriceonTheLastTradingDay": 0.0}]},
])
def test_malformed_rows_are_unavailable_instead_of_guessed(tables):
    with pytest.raises(CorporateActionsUnavailable):
        load_actions("2330.TW", date(2014, 1, 1), get=fake_get(tables))


def test_http_failure_such_as_quota_402_is_unavailable(monkeypatch):
    def refuse(url, params, timeout):
        return httpx.Response(402, json={"msg": "quota"}, request=httpx.Request("GET", url))
    monkeypatch.setattr(ca.httpx, "get", refuse)
    with pytest.raises(CorporateActionsUnavailable, match="402"):
        load_actions("2330.TW", date(2026, 1, 1))


def test_network_error_is_unavailable(monkeypatch):
    def fail(url, params, timeout):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(ca.httpx, "get", fail)
    with pytest.raises(CorporateActionsUnavailable, match="ConnectError"):
        load_actions("2330.TW", date(2026, 1, 1))
