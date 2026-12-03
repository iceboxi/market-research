"""Regenerate the numbers in knowledge/backtest-rules.md from knowledge/data (#214, #216, #228).

Usage: uv run python scripts/rule_backtest.py [--write]
Without --write it prints the blocks; with --write it replaces each block between its markers.
"""
import argparse
from pathlib import Path

from market_research import exposure_backtest, fixed_standard_backtest, rule_backtest

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "knowledge" / "data"
REPORT = ROOT / "knowledge" / "backtest-rules.md"
BLOCKS = {
    "rule-backtest": lambda: rule_backtest.render_report(rule_backtest.load_inputs(DATA)),
    "fixed-standard-backtest": lambda: fixed_standard_backtest.render_report(fixed_standard_backtest.load_inputs(DATA)),
    "exposure-backtest": lambda: exposure_backtest.render_report(exposure_backtest.load_inputs(DATA)),
}


def markers(name: str) -> tuple[str, str]:
    return f"<!-- {name}:begin -->", f"<!-- {name}:end -->"


def generated_block(text: str, name: str = "rule-backtest") -> str:
    begin, end = markers(name)
    return text.split(begin, 1)[1].split(end, 1)[0].strip()


def replace_block(text: str, name: str, block: str) -> str:
    begin, end = markers(name)
    head, rest = text.split(begin, 1)
    return f"{head}{begin}\n{block}\n{end}{rest.split(end, 1)[1]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    blocks = {name: render() for name, render in BLOCKS.items()}
    if not a.write:
        print("\n\n".join(blocks.values()))
        return
    text = REPORT.read_text(encoding="utf-8")
    for name, block in blocks.items():
        text = replace_block(text, name, block)
    REPORT.write_text(text, encoding="utf-8")
    print(f"wrote {REPORT}")


if __name__ == "__main__":
    main()
