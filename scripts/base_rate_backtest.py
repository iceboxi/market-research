"""Regenerate the numbers in knowledge/backtest-base-rate.md from knowledge/data (#265).

Usage: uv run python -m scripts.base_rate_backtest [--write]
Without --write it prints the block; with --write it replaces the block between its markers.
"""
import argparse

from market_research.base_rate_backtest import evaluate, load_bars, render_report
from scripts.rule_backtest import DATA, ROOT, replace_block

REPORT = ROOT / "knowledge" / "backtest-base-rate.md"
BLOCK = "base-rate-backtest"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    block = render_report(evaluate(load_bars(DATA)))
    if not a.write:
        print(block)
        return
    REPORT.write_text(replace_block(REPORT.read_text(encoding="utf-8"), BLOCK, block), encoding="utf-8")
    print(f"wrote {REPORT}")


if __name__ == "__main__":
    main()
