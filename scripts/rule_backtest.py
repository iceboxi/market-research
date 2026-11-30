"""Regenerate the numbers in knowledge/backtest-rules.md from knowledge/data (#214).

Usage: uv run python scripts/rule_backtest.py [--write]
Without --write it prints the block; with --write it replaces the block between the markers.
"""
import argparse
from pathlib import Path

from market_research.rule_backtest import load_inputs, render_report

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "knowledge" / "backtest-rules.md"
BEGIN, END = "<!-- rule-backtest:begin -->", "<!-- rule-backtest:end -->"


def generated_block(text: str) -> str:
    return text.split(BEGIN, 1)[1].split(END, 1)[0].strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    block = render_report(load_inputs(ROOT / "knowledge" / "data"))
    if not a.write:
        print(block)
        return
    text = REPORT.read_text(encoding="utf-8")
    head, rest = text.split(BEGIN, 1)
    REPORT.write_text(f"{head}{BEGIN}\n{block}\n{END}{rest.split(END, 1)[1]}", encoding="utf-8")
    print(f"wrote {REPORT}")


if __name__ == "__main__":
    main()
