"""Paper-trade backtest of the knowledge/ memory fixed standard v2 (#216). Not advice.

Invariant: a judgment on evaluation day t uses quarters whose filing deadline is on or before t
and prices up to t; trades fill at a later session's open; data that cannot support a judgment
yields not_evaluated, which keeps the position instead of guessing.
"""
from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .rule_backtest import BUY_FEE, fillable, max_drawdown

SELL_FEE = 0.001425
SELL_TAX = 0.003
SLIPPAGE = 0.002
AVOID, BUY, WATCH = "避開", "考慮買進", "觀望"
SYMBOLS = ("2408", "2344", "8299")
NAMES = {"2408": "南亞科", "2344": "華邦電", "8299": "群聯"}
ROE_QUARTERS = 20
PBR_YEARS = 5

# Pre-registered in #216 before any run; changing them needs a new Issue.
MAX_CAGR_LAG = 0.01
MIN_MDD_GAIN = 0.10
MIN_CAGR_LEAD = 0.01
MIN_STOCKS = 2


def filing_deadline(quarter_end: date) -> date:
    """Latest consolidated filing date (method-timing-revenue.md, 公布日對齊)."""
    y, m = quarter_end.year, quarter_end.month
    if m == 3:
        return date(y, 5, 15)
    if m == 6:
        return date(y, 8, 14) if y >= 2013 else date(y, 9, 14)
    if m == 9:
        return date(y, 11, 14)
    return date(y + 1, 3, 31) if y >= 2011 else date(y + 1, 4, 30)


@dataclass(frozen=True)
class Stock:
    symbol: str
    daily: pd.DataFrame       # index: date; open, high, low, close, pbr
    quarters: pd.DataFrame    # index: quarter_end date; eps, net_income, equity, inventory, ocf_ytd
    cash_dividends: dict
    share_factors: dict       # new shares per old share on the action day


def load_stock(data_dir: Path, symbol: str) -> Stock:
    daily = pd.read_csv(data_dir / "stocks" / f"{symbol}_daily.csv")
    daily["date"] = pd.to_datetime(daily["date"]).dt.date
    q = pd.read_csv(data_dir / "stocks" / f"{symbol}_quarterly.csv")
    q["quarter_end"] = pd.to_datetime(q["quarter_end"]).dt.date
    quarters = pd.DataFrame({
        "eps": q["is_EPS"], "net_income": q["is_EquityAttributableToOwnersOfParent"],
        "equity": q["bs_EquityAttributableToOwnersOfParent"], "inventory": q["bs_Inventories"],
        "ocf_ytd": q["cf_ytd_CashFlowsFromOperatingActivities"],
    }).set_index(q["quarter_end"])
    actions = pd.read_csv(data_dir / "stocks" / f"{symbol}_actions.csv")
    cash, factors = {}, {}
    for d, c, s, r in actions[["date", "cash_dividend", "stock_dividend_per_10_shares",
                               "capital_reduction_ratio"]].itertuples(index=False):
        day = date.fromisoformat(d)
        if pd.notna(c):
            cash[day] = float(c)
        factor = (1 + (float(s) if pd.notna(s) else 0.0) / 10) / (float(r) if pd.notna(r) else 1.0)
        if factor != 1.0:
            factors[day] = factor
    return Stock(symbol, daily.set_index("date")[["open", "high", "low", "close", "pbr"]], quarters, cash, factors)


# ---------------------------------------------------------------- judgment

def quarterly_roe(stock: Stock, method: str) -> dict:
    """Quarter ROE: 'total' = net income ÷ quarter-end equity; 'per_share' = EPS ÷ (close ÷ PBR)."""
    q = stock.quarters
    if method == "total":
        ok = q["net_income"].notna() & (q["equity"] > 0)
        return {d: float(n / e) for d, n, e in zip(q.index[ok], q["net_income"][ok], q["equity"][ok])}
    if method != "per_share":
        raise ValueError(f"unknown ROE method {method}")
    priced = stock.daily[(stock.daily["pbr"] > 0) & (stock.daily["close"] > 0)]
    days = list(priced.index)
    out = {}
    for d, eps in q["eps"].dropna().items():
        at = np.searchsorted(days, d, side="right") - 1
        if at >= 0 and d - days[at] <= timedelta(days=10):
            row = priced.iloc[at]
            out[d] = float(eps) / (row["close"] / row["pbr"])
    return out


def quarterly_ocf(stock: Stock) -> dict:
    """Single-quarter operating cash flow from year-to-date figures."""
    ytd = stock.quarters["ocf_ytd"].dropna().to_dict()
    out = {}
    for d, v in ytd.items():
        if d.month == 3:
            out[d] = float(v)
        else:
            prev = date(d.year, d.month - 3, 30 if d.month - 3 in (6, 9) else 31)
            if prev in ytd:
                out[d] = float(v - ytd[prev])
    return out


def available(series: dict, t: date, n: int):
    """The latest n quarters whose filing deadline is on or before t, oldest first, or None."""
    quarters = sorted(d for d in series if filing_deadline(d) <= t)
    return quarters[-n:] if len(quarters) >= n else None


def reward_to_risk(base: float, bear: float, close: float) -> float:
    if bear >= close:
        return math.inf
    return (base / close - 1) / (1 - bear / close)


@dataclass(frozen=True)
class Judgment:
    label: str | None          # None = not_evaluated
    reason: str
    base: float = math.nan
    bear: float = math.nan


def valuation(close: float, pbr: float, pbr_window, roes) -> tuple[float, float]:
    """(Base, Bear) of fixed standard v2 from 20 quarter ROEs and a 5-year PBR window."""
    book = close / pbr
    p20, p50 = np.percentile(np.asarray(pbr_window, dtype=float), [20, 50])
    norm = sum(roes) / len(roes)
    worst4 = min(sum(roes[k:k + 4]) for k in range(len(roes) - 3))
    return book * (1 + 4 * norm) * p50, book * (1 + worst4) * p20


def judge(stock: Stock, t: date, roe: dict, ocf: dict, missing_cash_flow: str = "not_evaluated") -> Judgment:
    """v2 judgment on evaluation day t. missing_cash_flow='ignore' only for the flagged appendix."""
    if t not in stock.daily.index:
        return Judgment(None, "停牌")
    close, pbr = stock.daily.at[t, "close"], stock.daily.at[t, "pbr"]
    if not (close > 0 and pbr > 0):
        return Judgment(None, "沒有收盤或 PBR")
    priced = stock.daily["pbr"][stock.daily["pbr"] > 0]
    if priced.index[0] > t - timedelta(days=PBR_YEARS * 365 - 30):
        return Judgment(None, "PBR 不滿 5 年")
    window = priced[(priced.index >= t - timedelta(days=PBR_YEARS * 365 + 1)) & (priced.index <= t)]
    quarters = available(roe, t, ROE_QUARTERS)
    if quarters is None:
        return Judgment(None, "ROE 不滿 20 季")
    roes = [roe[q] for q in quarters]
    base, bear = valuation(close, pbr, window.to_numpy(), roes)
    if sum(roes[-4:]) < -0.10:
        return Judgment(AVOID, "ROE 侵蝕", base, bear)
    cash_flow = cash_flow_avoid(stock, t, ocf)
    if cash_flow:
        return Judgment(AVOID, "現金流與存貨", base, bear)
    if cash_flow is None and missing_cash_flow != "ignore":
        return Judgment(None, "現金流條件無法評估", base, bear)
    label = BUY if reward_to_risk(base, bear, close) >= 1 else WATCH
    return Judgment(label, "", base, bear)


def cash_flow_avoid(stock: Stock, t: date, ocf: dict):
    """True/False for 'two negative OCF quarters and inventory above half of equity'; None if unknown."""
    last = available(stock.quarters["ocf_ytd"].dropna().to_dict(), t, 2)
    if last is None or any(q not in ocf for q in last):
        return None
    inventory, equity = stock.quarters.at[last[-1], "inventory"], stock.quarters.at[last[-1], "equity"]
    if pd.isna(inventory) or pd.isna(equity):
        return None
    return all(ocf[q] < 0 for q in last) and inventory > 0.5 * equity


def month_ends(sessions: list, last_session: date) -> list:
    """Last session of each complete calendar month; the data's final, partial month is excluded."""
    ends = {}
    for d in sessions:
        ends[(d.year, d.month)] = d
    return [d for (y, m), d in sorted(ends.items()) if (y, m) < (last_session.year, last_session.month)]


# ---------------------------------------------------------------- positions and simulation

def next_target(policy: str, label: str | None, holding: bool) -> bool:
    if label is None:
        return holding
    if policy == "three_state":
        return (holding and label != AVOID) or (not holding and label == BUY)
    if policy == "buy_only":
        return label == BUY
    if policy == "avoid_flat":
        return label != AVOID
    if policy == "buy_hold":
        return True
    raise ValueError(f"unknown policy {policy}")


@dataclass
class Sleeve:
    dates: list
    values: list
    exposure: list
    trades: list = field(default_factory=list)   # (date, 買進 or 賣出, open price)
    sells: int = 0
    buys: int = 0
    not_evaluated: int = 0
    flat_on_avoid: bool = False


def simulate_stock(stock: Stock, sessions: list, judgments: dict, policy: str,
                   start_held: bool = False, slippage: float = 0.0) -> Sleeve:
    """One stock from sessions[0] (the first evaluation day) with 1.0 in cash at its close."""
    bars = stock.daily
    action_days = sorted(set(stock.cash_dividends) | set(stock.share_factors))
    shares, cash, target, reinvest = 0.0, 1.0, False, False
    last_close = prev_close = math.nan
    last_bar = None
    sleeve = Sleeve([], [], [])
    for n, d in enumerate(sessions):
        if d in bars.index:
            o, h, l, c = (float(bars.at[d, k]) for k in ("open", "high", "low", "close"))
            # Actions dated on a closed or halted day take effect on the next bar (8299, 2016-07-08 typhoon).
            after = last_bar or d - timedelta(days=1)
            dividend, factor = 0.0, 1.0
            for a in action_days[bisect_right(action_days, after):bisect_right(action_days, d)]:
                dividend += stock.cash_dividends.get(a, 0.0) * factor
                factor *= stock.share_factors.get(a, 1.0)
            last_bar = d
            cash += shares * dividend
            shares *= factor
            prev_ref = (prev_close - dividend) / factor
            if n and shares > 0 and not target and fillable(o, h, l, c, prev_ref, d.isoformat(), "sell"):
                cash += shares * o * (1 - slippage) * (1 - SELL_FEE - SELL_TAX)
                shares = 0.0
                sleeve.sells += 1
                sleeve.trades.append((d, "賣出", o))
            elif (n and target and cash > 0 and (shares == 0 or reinvest)
                  and fillable(o, h, l, c, prev_ref, d.isoformat(), "buy")):
                if shares == 0:
                    sleeve.buys += 1
                    sleeve.trades.append((d, "買進", o))
                shares += cash / (o * (1 + slippage) * (1 + BUY_FEE))
                cash, reinvest = 0.0, False
            last_close = prev_close = c
        held = shares * last_close if shares else 0.0
        sleeve.dates.append(d)
        sleeve.values.append(held + cash)
        sleeve.exposure.append(held / (held + cash))
        if d in judgments:
            label = judgments[d].label
            sleeve.not_evaluated += label is None
            if n == 0 and policy == "buy_hold":
                target = True
            elif n == 0:
                target = (label != AVOID) if start_held else next_target(policy, label, False)
                sleeve.flat_on_avoid = label == AVOID and not target
            else:
                target = next_target(policy, label, shares > 0)
            reinvest = target and shares > 0 and cash > 0
    return sleeve


@dataclass(frozen=True)
class Metrics:
    cagr: float
    mdd: float
    exposure: float
    sells: int = 0
    not_evaluated: int = 0
    flat_on_avoid: bool = False

    @property
    def reward_to_drawdown(self) -> float:
        return self.cagr / abs(self.mdd) if self.mdd else math.inf


def metrics_of(dates: list, values: list, exposure: list, sleeves: list | None = None) -> Metrics:
    days = (dates[-1] - dates[0]).days
    sleeves = sleeves or []
    return Metrics(
        cagr=float((values[-1] / values[0]) ** (365.0 / days) - 1),
        mdd=max_drawdown(values),
        exposure=float(np.mean(exposure)),
        sells=sum(s.sells for s in sleeves),
        not_evaluated=sum(s.not_evaluated for s in sleeves),
        flat_on_avoid=any(s.flat_on_avoid for s in sleeves),
    )


def sleeve_metrics(sleeve: Sleeve) -> Metrics:
    return metrics_of(sleeve.dates, sleeve.values, sleeve.exposure, [sleeve])


def portfolio_metrics(sleeves: list) -> Metrics:
    """Equal thirds, never rebalanced: the sum of sleeves that each start with the same cash."""
    values = np.sum([s.values for s in sleeves], axis=0) / len(sleeves)
    held = np.sum([np.multiply(s.values, s.exposure) for s in sleeves], axis=0) / len(sleeves)
    return metrics_of(sleeves[0].dates, list(values), list(held / values), sleeves)


# ---------------------------------------------------------------- pass rule

def beats(rule: Metrics, hold: Metrics) -> bool:
    """Conditions 1-3 of #216 against buy-and-hold under the same costs."""
    return (rule.cagr > 0
            and rule.reward_to_drawdown > hold.reward_to_drawdown
            and rule.cagr >= hold.cagr - MAX_CAGR_LAG
            and (rule.mdd - hold.mdd >= MIN_MDD_GAIN
                 or (rule.cagr >= hold.cagr + MIN_CAGR_LEAD and rule.mdd >= hold.mdd)))


def avoided_risk(m: Metrics) -> bool:
    return m.sells >= 1 or m.flat_on_avoid


def verdict(portfolio, portfolio_hold, stocks: dict, slipped, slipped_hold, held_start) -> dict:
    """The six #216 conditions; stocks maps symbol -> (rule, hold)."""
    core = beats(portfolio, portfolio_hold)
    stock_ok = sum(beats(r, h) and avoided_risk(r) for r, h in stocks.values())
    checks = {
        "1–3 組合勝過買進持有": core,
        f"4 至少 {MIN_STOCKS} 檔個股勝過而且避開過風險（{stock_ok} 檔）": stock_ok >= MIN_STOCKS,
        "5 每邊加 0.2% 滑價仍勝過": beats(slipped, slipped_hold),
        "6 期初持有的三態組合仍勝過": beats(held_start, portfolio_hold),
    }
    return checks


# ---------------------------------------------------------------- knowledge/data runner and report

@dataclass(frozen=True)
class Inputs:
    sessions: list            # TAIEX sessions (date)
    stocks: dict              # symbol -> Stock
    taiex: pd.DataFrame
    etf_inputs: object        # rule_backtest.Inputs for the 0050 comparison


def load_inputs(data_dir: Path) -> Inputs:
    from . import rule_backtest

    etf_inputs = rule_backtest.load_inputs(data_dir)
    sessions = [date.fromisoformat(d) for d in etf_inputs.taiex["date"]]
    stocks = {s: load_stock(data_dir, s) for s in SYMBOLS}
    return Inputs(sessions, stocks, etf_inputs.taiex, etf_inputs)


def judgments_for(inputs: Inputs, method: str, missing_cash_flow: str = "not_evaluated") -> dict:
    """symbol -> {evaluation day: Judgment} over every complete month."""
    ends = month_ends(inputs.sessions, inputs.sessions[-1])
    out = {}
    for symbol, stock in inputs.stocks.items():
        roe, ocf = quarterly_roe(stock, method), quarterly_ocf(stock)
        out[symbol] = {t: judge(stock, t, roe, ocf, missing_cash_flow) for t in ends}
    return out


def first_evaluable(judgments: dict, symbols) -> date:
    days = sorted(next(iter(judgments.values())))
    return next(t for t in days if all(judgments[s][t].label is not None for s in symbols))


def run_period(inputs: Inputs, judgments: dict, start: date, policy: str, symbols=SYMBOLS,
               start_held: bool = False, slippage: float = 0.0) -> dict:
    sessions = [d for d in inputs.sessions if d >= start]
    return {s: simulate_stock(inputs.stocks[s], sessions, judgments[s], policy, start_held, slippage)
            for s in symbols}


def _pct(x: float) -> str:
    return f"{x * 100:+.2f}%"


def _line(label: str, m: Metrics, verdict_mark: str = "") -> str:
    ratio = "∞" if math.isinf(m.reward_to_drawdown) else f"{m.reward_to_drawdown:.3f}"
    return (f"| {label} | {_pct(m.cagr)} | {_pct(m.mdd)} | {ratio} | {m.exposure * 100:.1f}% | "
            f"{m.sells} | {m.not_evaluated} | {verdict_mark} |")


HEADER = ("| 版本 | 年化報酬 | 最大回撤 | 報酬 ÷ 回撤 | 平均曝險 | 賣出次數 | 未評估月數 | 勝過買進持有 |\n"
          "| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")


def _mark(ok: bool) -> str:
    return "是" if ok else "否"


def compare_rows(inputs, judgments, start, symbols=SYMBOLS) -> list:
    rule = run_period(inputs, judgments, start, "three_state", symbols)
    hold = run_period(inputs, judgments, start, "buy_hold", symbols)
    rows = []
    if len(symbols) > 1:
        r, h = portfolio_metrics(list(rule.values())), portfolio_metrics(list(hold.values()))
        rows += [_line("三態組合", r, _mark(beats(r, h))), _line("三檔等權買進持有", h)]
    for s in symbols:
        r, h = sleeve_metrics(rule[s]), sleeve_metrics(hold[s])
        rows += [_line(f"{NAMES[s]} 三態", r, _mark(beats(r, h))), _line(f"{NAMES[s]} 買進持有", h)]
    return rows


def render_report(inputs: Inputs) -> str:
    """The generated memory block of knowledge/backtest-rules.md; a test recomputes it."""
    from .rule_backtest import index_metrics, run as run_etf

    end = inputs.sessions[-1]
    total = judgments_for(inputs, "total")
    start = first_evaluable(total, SYMBOLS)

    rule = run_period(inputs, total, start, "three_state")
    hold = run_period(inputs, total, start, "buy_hold")
    slipped = run_period(inputs, total, start, "three_state", slippage=SLIPPAGE)
    slipped_hold = run_period(inputs, total, start, "buy_hold", slippage=SLIPPAGE)
    held_start = run_period(inputs, total, start, "three_state", start_held=True)
    p_rule, p_hold = portfolio_metrics(list(rule.values())), portfolio_metrics(list(hold.values()))
    p_slip, p_slip_hold = portfolio_metrics(list(slipped.values())), portfolio_metrics(list(slipped_hold.values()))
    p_held = portfolio_metrics(list(held_start.values()))
    stock_pairs = {s: (sleeve_metrics(rule[s]), sleeve_metrics(hold[s])) for s in SYMBOLS}
    checks = verdict(p_rule, p_hold, stock_pairs, p_slip, p_slip_hold, p_held)

    first_trade = next(d for d in inputs.sessions if d > start)
    etf = run_etf(inputs.etf_inputs, "lump_sum", start=first_trade.isoformat())
    tri_cagr, tri_mdd = index_metrics(inputs.taiex["date"], inputs.taiex["return_index"], start.isoformat(),
                                      end.isoformat())

    lines = [
        f"主版期間：{start} 收盤第一次評估，{first_trade} 開盤開始交易，到 {end} 收盤。季 ROE 用總額法。",
        "",
        f"**判定：{'通過' if all(checks.values()) else '不通過'}（6 項條件全部成立才通過）**",
        "",
        "| 條件 | 結果 |",
        "| --- | --- |",
        *[f"| {name} | {'成立' if ok else '不成立'} |" for name, ok in checks.items()],
        "",
        HEADER,
        _line("三態組合", p_rule, _mark(beats(p_rule, p_hold))),
        _line("三檔等權買進持有", p_hold),
        _line("三態組合（每邊加 0.2% 滑價）", p_slip, _mark(beats(p_slip, p_slip_hold))),
        _line("三檔等權買進持有（每邊加 0.2% 滑價）", p_slip_hold),
        _line("三態組合（期初持有）", p_held, _mark(beats(p_held, p_hold))),
        f"| 0050 一次買進持有 | {_pct(etf.twr_cagr)} | {_pct(etf.mdd)} | {etf.twr_cagr / abs(etf.mdd):.3f} | — | — | — | — |",
        f"| 加權報酬指數（不計成本） | {_pct(tri_cagr)} | {_pct(tri_mdd)} | {tri_cagr / abs(tri_mdd):.3f} | — | — | — | — |",
        "",
        "### 個股（主版）",
        "",
        HEADER,
    ]
    for s in SYMBOLS:
        r, h = stock_pairs[s]
        lines += [_line(f"{NAMES[s]} 三態", r, _mark(beats(r, h))), _line(f"{NAMES[s]} 買進持有", h)]

    lines += ["", "### 主版的交易（三態）", "", "| 個股 | 日期 | 動作 | 開盤價 |", "| --- | --- | --- | ---: |"]
    lines += [f"| {NAMES[s]} | {d} | {action} | {price:,.2f} |" for s in SYMBOLS for d, action, price in rule[s].trades]
    lines += [f"| {NAMES[s]} | {end} | 期末收盤 | {inputs.stocks[s].daily.at[end, 'close']:,.2f} |" for s in SYMBOLS]
    lines += ["", "### 主版期間的判斷（月數）", "", "| 個股 | 考慮買進 | 觀望 | 避開 | 未評估 |",
              "| --- | ---: | ---: | ---: | ---: |"]
    for s in SYMBOLS:
        labels = [j.label for t, j in total[s].items() if t >= start]
        lines.append(f"| {NAMES[s]} | {labels.count(BUY)} | {labels.count(WATCH)} | {labels.count(AVOID)} | "
                     f"{labels.count(None)} |")

    per_share = judgments_for(inputs, "per_share")
    ps_start = first_evaluable(per_share, SYMBOLS)
    breaks = quarterly_roe(inputs.stocks["2408"], "per_share")
    lines += ["", f"### 附錄：README 每股法（季 EPS ÷ 收盤 ÷ PBR），{ps_start} 起", "",
              f"南亞科的季 ROE 在 2009 Q2 是 {_pct(breaks[date(2009, 6, 30)])}、2014 Q2 是 "
              f"{_pct(breaks[date(2014, 6, 30)])}，都是減資造成的斷層，會留在之後 20 季的計算裡。", "", HEADER,
              *compare_rows(inputs, per_share, ps_start)]

    relaxed = judgments_for(inputs, "per_share", missing_cash_flow="ignore")
    lines += ["", "### 附錄：每股法，各檔從可以評估的起點開始（存貨資料出現前，現金流條件不評估）", "",
              "| 個股 | 起點 |", "| --- | --- |"]
    starts = {s: first_evaluable(relaxed, [s]) for s in SYMBOLS}
    lines += [f"| {NAMES[s]} | {starts[s]} |" for s in SYMBOLS]
    lines += ["", HEADER]
    for s in SYMBOLS:
        lines += compare_rows(inputs, relaxed, starts[s], (s,))

    lines += ["", "### 附錄：持倉變體（主版期間、總額法）", "", HEADER]
    for policy, label in (("buy_only", "只在考慮買進時持有"), ("avoid_flat", "避開時空手（期初持有）")):
        p = portfolio_metrics(list(run_period(inputs, total, start, policy).values()))
        lines.append(_line(f"{label}組合", p, _mark(beats(p, p_hold))))
    return "\n".join(lines)
