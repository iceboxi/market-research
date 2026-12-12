"""Paper order book format (#218, #250): orders, rule exclusions and resumes in knowledge/paper_orders.yaml.

An order counts once it reaches main and starts at the first open of its market (TW or US) after its
First seen; the replay always uses the First seen version. A merged order or resume is never deleted or edited; an order may
gain one close_event. `guard_changes` enforces that on PRs, `order_history` recovers First seen versions.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
from pathlib import Path
import re
import subprocess

import exchange_calendars as xcals
import pandas as pd
import yaml

from market_research.knowledge_dashboard import load_dashboards
from market_research.knowledge_site import page_anchors

PAPER_ORDERS = Path("knowledge") / "paper_orders.yaml"
RISK_POLICY = "risk-policy.md"
SECTIONS = ("orders", "exclusions", "resumes")
TEMPLATE_OF_LEDGER = {"verified": "dca", "experimental": "single_leg"}
ORDER_ID = re.compile(r"^O-(\d{8})-[a-z0-9-]+$")
RESUME_ID = re.compile(r"^R-(\d{8})-[a-z0-9-]+$")
TW_SYMBOL = re.compile(r"^(\d{4,6}[A-Z]?)\.(TW|TWO)$")
US_SYMBOL = re.compile(r"^[A-Z]{1,5}(-[A-Z])?$")  # Yahoo tickers, e.g. SPY, NET, BRK-B
INDEX_SYMBOL = "TAIEX"
US_BENCHMARK = "SPY"
CALENDARS = {"tw": "XTAI", "us": "XNYS"}
TW_BENCHMARK = "0050.TW"
MAX_SESSIONS = 252
ORDER_KEYS = {"id", "ledger", "template", "source", "rule", "signal_symbol", "trade_symbol", "stress_class",
              "units", "entry", "exit", "benchmark", "close_event"}
ORDER_REQUIRED = {"id", "ledger", "template", "source", "signal_symbol", "trade_symbol", "stress_class",
                  "units", "benchmark"}
ENTRY_KEYS = {"next_open": {"kind"}, "touch": {"kind", "op", "level", "valid_sessions"}}
TOUCH_OPS = {"<=", ">="}
EXIT_REQUIRED, EXIT_KEYS = {"stop", "max_horizon_sessions"}, {"stop", "target", "max_horizon_sessions"}
RESUME_KEYS = {"id", "ledger", "reason", "policy"}
MUTABLE_FIELDS = {"orders": {"close_event"}, "resumes": set()}
GUARD_HINTS = {"orders": ("單", "改進出場條件要新開一張單"), "resumes": ("resume", "要再恢復就追加新的 resume")}


@dataclass(frozen=True)
class StressClass:
    policy_row: str  # the 類別 cell of risk-policy.md's 壓力損失表
    etf: bool
    leveraged: bool
    market: str = "tw"


STRESS_CLASSES = {
    "tw_index_etf": StressClass("0050、台股大盤 ETF", etf=True, leveraged=False),
    "tw_2x_etf": StressClass("00631L、兩倍台股", etf=True, leveraged=True),
    "tw_stock": StressClass("個股（台股、美股）", etf=False, leveraged=False),
    "us_index_etf": StressClass("SPY、美股大盤 ETF", etf=True, leveraged=False, market="us"),
    "us_sector_etf": StressClass("科技類股 ETF", etf=True, leveraged=False, market="us"),
    "us_stock": StressClass("個股（台股、美股）", etf=False, leveraged=False, market="us"),
}
# (effective date, loss by class), oldest first. Entry checks use the version in effect that day.
# The US rows were in risk-policy.md's table from its first version (#248), so they share its date.
STRESS_LOSS = (
    (date(2026, 12, 10), {"tw_index_etf": 0.56, "tw_2x_etf": 0.84, "tw_stock": 0.97,
                          "us_index_etf": 0.56, "us_sector_etf": 0.83, "us_stock": 0.97}),
)


class PaperOrderError(ValueError):
    pass


@dataclass(frozen=True)
class PaperBook:
    orders: tuple[dict, ...] = ()
    exclusions: tuple[dict, ...] = ()
    resumes: tuple[dict, ...] = ()


def stress_loss(stress_class: str, day: date) -> float:
    versions = [losses for effective, losses in STRESS_LOSS if effective <= day]
    if not versions:
        raise ValueError(f"{day} 早於第一版壓力損失表（{STRESS_LOSS[0][0]}）")
    return versions[-1][stress_class]


def market_of(symbol: str) -> str:
    """"tw" for TW codes and TAIEX, "us" for US tickers; raises for anything else."""
    if symbol == INDEX_SYMBOL or TW_SYMBOL.fullmatch(symbol):
        return "tw"
    if US_SYMBOL.fullmatch(symbol):
        return "us"
    raise ValueError(f"{symbol} 不是台股代號、TAIEX 或美股代號")


def start_session(first_seen: datetime, closed_sessions=(), market: str = "tw") -> date:
    """The first session of `market` whose open is after `first_seen`: an order, close or resume takes effect there.

    `closed_sessions` are TW closures (typhoon days); US orders pass none.
    """
    if first_seen.tzinfo is None:
        raise ValueError("First seen 要帶時區")
    calendar = xcals.get_calendar(CALENDARS[market])
    session = calendar.minute_to_session(calendar.next_open(pd.Timestamp(first_seen).tz_convert("UTC")))
    closed = {pd.Timestamp(day) for day in closed_sessions}
    while session in closed:
        session = calendar.next_session(session)
    return session.date()


# ---------------------------------------------------------------- format

def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise PaperOrderError(f"{where} 要是非空字串")
    return value


def _positive(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise PaperOrderError(f"{where} 要是大於 0 的有限數字")
    return value


def _sessions(value, where):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_SESSIONS:
        raise PaperOrderError(f"{where} 要是 1–{MAX_SESSIONS} 的整數（交易日數）")
    return value


def _id(value, pattern, example):
    text = str(value)
    match = pattern.fullmatch(text)
    if not match:
        raise PaperOrderError(f"{text}: id 格式是 {example}（日期＋小寫英數與連字號）")
    try:
        datetime.strptime(match.group(1), "%Y%m%d")
    except ValueError:
        raise PaperOrderError(f"{text}: id 裡的日期不是有效日期") from None
    return text


def _rule_ref(value, where):
    if not isinstance(value, dict) or set(value) != {"file", "name"}:
        raise PaperOrderError(f"{where} 要寫成 {{file: <主題檔名>, name: <dashboard 規則名>}}，例如 "
                              "{file: market-tw.md, name: 00631L 不攤平}")
    return (_text(value["file"], f"{where}.file"), _text(value["name"], f"{where}.name"))


def _symbol(value, where, index_ok):
    symbol = _text(value, where)
    if symbol == INDEX_SYMBOL:
        if index_ok:
            return symbol
        raise PaperOrderError(f"{where} 要是台股代號或美股代號（加權指數不能成交）")
    if not (TW_SYMBOL.fullmatch(symbol) or US_SYMBOL.fullmatch(symbol)):
        allowed = "TAIEX、台股代號或美股代號" if index_ok else "台股代號或美股代號（加權指數不能成交）"
        raise PaperOrderError(f"{where} 要是{allowed}，例如 0050.TW、00631L.TW、8299.TWO、SPY、NET")
    return symbol


def _check_entry(oid, entry):
    if not isinstance(entry, dict) or entry.get("kind") not in ENTRY_KEYS:
        raise PaperOrderError(f"{oid}: entry.kind 要是 {sorted(ENTRY_KEYS)} 之一")
    keys = ENTRY_KEYS[entry["kind"]]
    if set(entry) != keys:
        raise PaperOrderError(f"{oid}: {entry['kind']} 的 entry 欄位要剛好是 {sorted(keys)}")
    if entry["kind"] == "touch":
        if entry["op"] not in TOUCH_OPS:
            raise PaperOrderError(f"{oid}: entry.op 要是 \"<=\" 或 \">=\"（加引號，YAML 會把開頭的 > 當成區塊）")
        _positive(entry["level"], f"{oid}: entry.level")
        _sessions(entry["valid_sessions"], f"{oid}: entry.valid_sessions")


def _check_exit(oid, exit_, entry):
    if not isinstance(exit_, dict) or not EXIT_REQUIRED <= set(exit_) <= EXIT_KEYS:
        raise PaperOrderError(f"{oid}: exit 要有 stop（失效線）和 max_horizon_sessions（最長持有交易日數），"
                              "target 選填")
    stop = _positive(exit_["stop"], f"{oid}: exit.stop")
    _sessions(exit_["max_horizon_sessions"], f"{oid}: exit.max_horizon_sessions")
    target = _positive(exit_["target"], f"{oid}: exit.target") if "target" in exit_ else None
    if target is not None and not stop < target:
        raise PaperOrderError(f"{oid}: exit.stop 要低於 exit.target（只做多）")
    if entry["kind"] == "touch":
        level = entry["level"]
        if not stop < level or (target is not None and not level < target):
            raise PaperOrderError(f"{oid}: 價位要是 stop < entry.level < target；觸價就碰到失效線或目標的單沒有意義")


def _check_stress(oid, stress, trade_symbol):
    if stress not in STRESS_CLASSES:
        raise PaperOrderError(f"{oid}: stress_class 要是 {sorted(STRESS_CLASSES)} 之一"
                              f"（對應 knowledge/{RISK_POLICY} 的壓力損失表）")
    market = market_of(trade_symbol)
    if STRESS_CLASSES[stress].market != market:
        raise PaperOrderError(f"{oid}: {trade_symbol} 是{'美股' if market == 'us' else '台股'}，"
                              f"stress_class 要用 {sorted(k for k, v in STRESS_CLASSES.items() if v.market == market)} 之一")
    if market == "us":
        return  # a US ticker does not say whether it is an ETF: the class is the registrant's call, checked in review
    code = TW_SYMBOL.fullmatch(trade_symbol).group(1)
    etf_code = code.startswith("00")
    if etf_code != STRESS_CLASSES[stress].etf:
        kind = "ETF（代號 00 開頭）" if etf_code else "個股"
        raise PaperOrderError(f"{oid}: {trade_symbol} 是{kind}，stress_class {stress} 對不上")
    if etf_code and code[-1].isalpha() and code[-1] != "L":
        raise PaperOrderError(f"{oid}: {trade_symbol} 不收：台股 ETF 只收大盤型和兩倍槓桿（L）；反向（R）等於做空，"
                              "債券、期貨等 ETF 不在壓力損失表的台股類別")
    if etf_code and code.endswith("L") != STRESS_CLASSES[stress].leveraged:
        kind = "兩倍槓桿 ETF" if code.endswith("L") else "非槓桿 ETF"
        raise PaperOrderError(f"{oid}: {trade_symbol} 是{kind}，stress_class {stress} 對不上")


def check_order(order) -> None:
    """Raise PaperOrderError naming the order and the fix; references to knowledge files are not checked."""
    if not isinstance(order, dict):
        raise PaperOrderError("每張單要是一個 mapping")
    oid = order.get("id", "<沒有 id>")
    missing, unknown = ORDER_REQUIRED - set(order), set(order) - ORDER_KEYS
    if missing:
        raise PaperOrderError(f"{oid}: 缺少欄位 {sorted(missing)}")
    if unknown:
        raise PaperOrderError(f"{oid}: 不認得的欄位 {sorted(unknown)}")
    _id(oid, ORDER_ID, "O-YYYYMMDD-slug，例如 O-20261215-0050-dca")
    ledger = order["ledger"]
    if ledger not in TEMPLATE_OF_LEDGER:
        raise PaperOrderError(f"{oid}: ledger 要是 {sorted(TEMPLATE_OF_LEDGER)} 之一")
    if order["template"] != TEMPLATE_OF_LEDGER[ledger]:
        raise PaperOrderError(f"{oid}: {ledger} 帳本只收 template: {TEMPLATE_OF_LEDGER[ledger]}")
    _text(order["source"], f"{oid}: source")
    if "rule" in order:
        _rule_ref(order["rule"], f"{oid}: rule")
    signal = _symbol(order["signal_symbol"], f"{oid}: signal_symbol", index_ok=True)
    trade = _symbol(order["trade_symbol"], f"{oid}: trade_symbol", index_ok=False)
    market = market_of(trade)
    if market_of(signal) != market:
        raise PaperOrderError(f"{oid}: signal_symbol 和 trade_symbol 要在同一個市場（交易日曆不同，訊號和成交對不上）")
    _check_stress(oid, order["stress_class"], trade)
    if type(order["units"]) is not int or order["units"] != 1:
        raise PaperOrderError(f"{oid}: units 固定是 1（1 單位 = 實驗帳本本金的 10%，不能事後加碼）")
    if market == "tw" and order["benchmark"] != TW_BENCHMARK:
        raise PaperOrderError(f"{oid}: 台股單的 benchmark 是 {TW_BENCHMARK}（knowledge/{RISK_POLICY} 的基準）")
    if market == "us":
        if order["template"] != "single_leg":
            raise PaperOrderError(f"{oid}: 美股只收實驗帳本的 single_leg（驗證帳本是 0050 定期定額）")
        benchmark = order["benchmark"]
        if not isinstance(benchmark, str) or benchmark == INDEX_SYMBOL or not US_SYMBOL.fullmatch(benchmark):
            raise PaperOrderError(f"{oid}: 美股單的 benchmark 寫 {US_BENCHMARK}，或同類 ETF 的代號（例如資安寫 CIBR）；"
                                  f"{US_BENCHMARK} 一律會比")
    if order["template"] == "dca":
        if "entry" in order or "exit" in order:
            raise PaperOrderError(f"{oid}: dca 每月第一個交易日開盤投入，不寫 entry 和 exit")
        if signal != trade:
            raise PaperOrderError(f"{oid}: dca 沒有訊號，signal_symbol 要和 trade_symbol 相同")
        if "close_event" in order:
            raise PaperOrderError(f"{oid}: dca 沒有提前平倉（#218 只定義 single_leg 的 close_event）")
    else:
        if "entry" not in order or "exit" not in order:
            raise PaperOrderError(f"{oid}: single_leg 要寫 entry（進場）和 exit（出場）")
        _check_entry(oid, order["entry"])
        _check_exit(oid, order["exit"], order["entry"])
    if "close_event" in order:
        close = order["close_event"]
        if not isinstance(close, dict) or set(close) != {"reason"}:
            raise PaperOrderError(f"{oid}: close_event 只寫 reason；生效時間取它第一次出現在 main 的時間")
        _text(close["reason"], f"{oid}: close_event.reason")


def _check_exclusion(item, where):
    if not isinstance(item, dict) or set(item) != {"rule", "reason"}:
        raise PaperOrderError(f"{where} 要寫 rule（{{file, name}}）和 reason（為什麼不登記成單）")
    _text(item["reason"], f"{where}.reason")
    return _rule_ref(item["rule"], f"{where}.rule")


def _check_resume(item):
    if not isinstance(item, dict):
        raise PaperOrderError("每筆 resume 要是一個 mapping")
    rid = item.get("id", "<沒有 id>")
    if set(item) != RESUME_KEYS:
        raise PaperOrderError(f"{rid}: resume 欄位要剛好是 {sorted(RESUME_KEYS)}")
    _id(rid, RESUME_ID, "R-YYYYMMDD-slug，例如 R-20270301-experimental")
    if item["ledger"] not in TEMPLATE_OF_LEDGER:
        raise PaperOrderError(f"{rid}: ledger 要是 {sorted(TEMPLATE_OF_LEDGER)} 之一")
    _text(item["reason"], f"{rid}: reason")
    if not _text(item["policy"], f"{rid}: policy").startswith(f"{RISK_POLICY}#"):
        raise PaperOrderError(f"{rid}: policy 要連到更新後的 {RISK_POLICY}#<標題錨點>")


def parse_book(data) -> PaperBook:
    """The checked book from parsed YAML (None: no file yet); knowledge references are not checked."""
    if data is None:
        return PaperBook()
    if not isinstance(data, dict) or set(data) != set(SECTIONS) or not all(
            isinstance(data[key], list) for key in SECTIONS):
        raise PaperOrderError(f"模擬單檔的頂層要剛好是 {list(SECTIONS)}，每個都是清單（沒有內容寫 []）")
    order_ids = set()
    for order in data["orders"]:
        check_order(order)
        if order["id"] in order_ids:
            raise PaperOrderError(f"{order['id']}: id 重複；id 不能重複使用")
        order_ids.add(order["id"])
    excluded = set()
    for i, item in enumerate(data["exclusions"]):
        ref = _check_exclusion(item, f"exclusions[{i}]")
        if ref in excluded:
            raise PaperOrderError(f"exclusions[{i}]: {ref[0]}「{ref[1]}」重複列出")
        excluded.add(ref)
    resume_ids = set()
    for item in data["resumes"]:
        _check_resume(item)
        if item["id"] in resume_ids:
            raise PaperOrderError(f"{item['id']}: id 重複；id 不能重複使用")
        resume_ids.add(item["id"])
    return PaperBook(tuple(data["orders"]), tuple(data["exclusions"]), tuple(data["resumes"]))


# ---------------------------------------------------------------- references

def _ref(rule: dict) -> tuple[str, str]:
    return rule["file"], rule["name"]


class _Anchors:
    def __init__(self, knowledge_dir: Path):
        self.knowledge_dir, self._cache = knowledge_dir, {}

    def check(self, link: str, where: str) -> None:
        name, sep, anchor = link.partition("#")
        if not sep or not anchor or "/" in name or not name.endswith(".md"):
            raise PaperOrderError(f"{where} 要寫成 <knowledge 裡的檔名>#<標題錨點>，例如 market-tw.md#失效條件與轉折訊號")
        path = self.knowledge_dir / name
        if not path.is_file():
            raise PaperOrderError(f"{where}：knowledge/{name} 不存在")
        if name not in self._cache:
            self._cache[name] = page_anchors(name, path.read_text(encoding="utf-8"))
        if anchor not in self._cache[name]:
            raise PaperOrderError(f"{where}：knowledge/{name} 沒有標題錨點 #{anchor}。錨點是網站上的標題 id："
                                  "小寫、去掉標點、空白換成連字號，例如「## 決策摘要（2026-11-05）」是 決策摘要2026-11-05")


def check_references(book: PaperBook, knowledge_dir: Path) -> None:
    """Every active dashboard rule has an order or an exclusion; links and rule references resolve."""
    dashboards = load_dashboards(knowledge_dir, None)
    active = {(name, rule["name"]) for name, dashboard in dashboards.items()
              for rule in dashboard["rules"] if rule["state"] == "active"}
    ordered = {_ref(order["rule"]) for order in book.orders if "rule" in order}
    excluded = {_ref(item["rule"]) for item in book.exclusions}
    uncovered = sorted(active - ordered - excluded)
    if uncovered:
        names = "、".join(f"{name}「{rule}」" for name, rule in uncovered)
        raise PaperOrderError(f"{names} 是生效中的 dashboard 規則：登記一張 rule 指向它的單，"
                              "或列進 exclusions 並寫原因")
    anchors = _Anchors(knowledge_dir)
    for order in book.orders:
        anchors.check(order["source"], f"{order['id']}: source")
        if "rule" in order and "close_event" not in order:
            ref = _ref(order["rule"])
            if ref not in active:
                raise PaperOrderError(f"{order['id']}: rule 指向的 {ref[0]}「{ref[1]}」已經不存在或不是 active；"
                                      "在改 dashboard 的同一個 PR 追加 close_event")
    for item in book.resumes:
        anchors.check(item["policy"], f"{item['id']}: policy")


def load_orders(path: Path, knowledge_dir: Path) -> PaperBook:
    """Parse and check the book and its knowledge references; raise PaperOrderError naming the fix."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise PaperOrderError(f"讀不到 {path}（{error.strerror}）；已登記的單不能刪，這個檔案要保留") from None
    except yaml.YAMLError as error:
        raise PaperOrderError(f"{path.name} 不是有效的 YAML：{error}") from None
    if data is None:
        raise PaperOrderError(f"{path.name} 是空的；頂層要有 {list(SECTIONS)}")
    book = parse_book(data)
    check_references(book, knowledge_dir)
    return book


# ---------------------------------------------------------------- history

def git(repo: Path, *args: str, run=subprocess.run) -> str:
    result = run(["git", "-C", str(repo), *args], text=True, capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def book_at(repo: Path, ref: str, path: Path = PAPER_ORDERS, run=subprocess.run) -> PaperBook:
    """The book as committed at `ref`; empty when the file did not exist there yet."""
    if not git(repo, "ls-tree", "--name-only", ref, "--", path.as_posix(), run=run).strip():
        return PaperBook()
    return parse_book(yaml.safe_load(git(repo, "show", f"{ref}:{path.as_posix()}", run=run)))


def order_history(repo: Path, ref: str = "HEAD", path: Path = PAPER_ORDERS, run=subprocess.run):
    """First seen of every order and resume on `ref`'s first-parent history, and of each of their fields.

    Returns ({id: {"section", "first_seen", "commit", "entry", "field_first_seen"}}, warnings). `entry`
    is the First seen version and `field_first_seen[field]` holds the first commit, time and value of
    that field, so a later edit or deletion changes neither. A version that does not parse is skipped
    and named in the warnings.
    """
    history, warnings = {}, []
    log = git(repo, "log", "--first-parent", "--reverse", "--format=%H%x09%cI", ref, "--", path.as_posix(), run=run)
    for line in filter(None, log.splitlines()):
        sha, committed = line.split("\t")
        try:
            data = yaml.safe_load(git(repo, "show", f"{sha}:{path.as_posix()}", run=run)) or {}
            sections = {section: data.get(section) or [] for section in MUTABLE_FIELDS}
        except (RuntimeError, yaml.YAMLError, AttributeError) as error:
            warnings.append(f"{sha[:7]}：{type(error).__name__}")
            continue
        seen = datetime.fromisoformat(committed)
        for section, items in sections.items():
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                    continue
                record = history.setdefault(item["id"], {"section": section, "first_seen": seen, "commit": sha,
                                                         "entry": item, "field_first_seen": {}})
                for key, value in item.items():
                    if value is not None:
                        record["field_first_seen"].setdefault(key, {"first_seen": seen, "commit": sha, "value": value})
    return history, warnings


# ---------------------------------------------------------------- PR guard

def guard_changes(base: PaperBook, head: PaperBook) -> list[str]:
    """Violations of 'merged records are never deleted or edited'; adding a close_event once is allowed."""
    violations = []
    for section, (label, hint) in GUARD_HINTS.items():
        now = {item["id"]: item for item in getattr(head, section)}
        for item in getattr(base, section):
            rid = item["id"]
            if rid not in now:
                violations.append(f"{rid}: 已登記的{label}不能刪除")
                continue
            changed = sorted(key for key in set(item) | set(now[rid])
                             if key not in MUTABLE_FIELDS[section] and item.get(key) != now[rid].get(key))
            if changed:
                violations.append(f"{rid}: 已登記的{label}不能改 {changed}；{hint}")
            if "close_event" in item and item["close_event"] != now[rid].get("close_event"):
                violations.append(f"{rid}: close_event 合併後不能再改或刪除")
    return violations
