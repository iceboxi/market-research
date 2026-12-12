"""Render the knowledge site: overview, predictions page and `knowledge/*.md` (#173, #211).

Usage: python -m scripts.build_knowledge_site --src knowledge --out _site/knowledge [--dashboard output/dashboard.json]
       [--paper output/paper.json]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from market_research.knowledge_site import DEFAULT_REPO_URL, build_knowledge_site, load_dashboard_data
from market_research.paper_page import load_paper_data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, default=Path("knowledge"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--dashboard", type=Path, default=None,
                        help="the review run's dashboard.json; missing or unreadable builds degraded pages")
    parser.add_argument("--paper", type=Path, default=None,
                        help="the paper run's paper.json; missing or unreadable builds a 資料未更新 paper page")
    args = parser.parse_args(argv)
    server, repo = os.getenv("GITHUB_SERVER_URL"), os.getenv("GITHUB_REPOSITORY")
    repo_url = f"{server}/{repo}" if server and repo else DEFAULT_REPO_URL
    data = load_dashboard_data(args.dashboard)
    if args.dashboard is not None and data is None:
        print(f"dashboard data unavailable: {args.dashboard}; building degraded overview")
    paper = load_paper_data(args.paper)
    if args.paper is not None and paper is None:
        print(f"paper data unavailable: {args.paper}; building a 資料未更新 paper page")
    written = build_knowledge_site(args.src, args.out, repo_url=repo_url, sha=os.getenv("GITHUB_SHA", ""), data=data,
                                   paper=paper)
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
