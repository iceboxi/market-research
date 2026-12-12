"""PR guard for the paper order book (#250): merged orders and resumes are never deleted or edited.

Checks HEAD's knowledge/paper_orders.yaml, then compares it with the version at
merge-base(origin/main, HEAD). A missing base fails loudly instead of skipping. Read-only.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

from market_research.paper_orders import PAPER_ORDERS, book_at, git, guard_changes, load_orders

ROOT = Path(__file__).resolve().parents[1]


def run_guard(repo: Path, base_ref: str, run=subprocess.run) -> tuple[list[str], str]:
    """(violations, the log line naming what was compared)."""
    head = load_orders(repo / PAPER_ORDERS, repo / "knowledge")
    try:
        base_sha = git(repo, "merge-base", base_ref, "HEAD", run=run).strip()
        head_sha = git(repo, "rev-parse", "HEAD", run=run).strip()
    except RuntimeError as error:
        raise SystemExit(f"防刪改檢查找不到 base（{base_ref}）：{error}。CI 要用 actions/checkout 的 "
                         "fetch-depth: 0，並 fetch origin/main；這個檢查不能跳過") from None
    base = book_at(repo, base_sha, run=run)
    compared = (f"防刪改檢查：merge-base({base_ref}, HEAD) {base_sha[:12]} → HEAD {head_sha[:12]}；"
                f"base {len(base.orders)} 張單、{len(base.resumes)} 筆 resume，"
                f"HEAD {len(head.orders)} 張單、{len(head.resumes)} 筆 resume")
    return guard_changes(base, head), compared


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=ROOT)
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args(argv)
    violations, compared = run_guard(args.repo, args.base)
    print(compared)
    for violation in violations:
        print(f"違規：{violation}", file=sys.stderr)
    print("沒有違規" if not violations else f"{len(violations)} 項違規")
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
