"""Render the knowledge site: overview, predictions page and `knowledge/*.md` (#173, #211).

Usage: python -m scripts.build_knowledge_site --src knowledge --out _site/knowledge [--dashboard output/dashboard.json]
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

from market_research.knowledge_site import DEFAULT_REPO_URL, build_knowledge_site, load_dashboard_data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src", type=Path, default=Path("knowledge"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--dashboard", type=Path, default=None,
                        help="the review run's dashboard.json; missing or unreadable builds degraded pages")
    args = parser.parse_args(argv)
    server, repo = os.getenv("GITHUB_SERVER_URL"), os.getenv("GITHUB_REPOSITORY")
    repo_url = f"{server}/{repo}" if server and repo else DEFAULT_REPO_URL
    data = load_dashboard_data(args.dashboard)
    if args.dashboard is not None and data is None:
        print(f"dashboard data unavailable: {args.dashboard}; building degraded overview")
    written = build_knowledge_site(args.src, args.out, repo_url=repo_url, sha=os.getenv("GITHUB_SHA", ""), data=data)
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
