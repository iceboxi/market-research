"""#222: Pages is replaced as a whole on every deploy, so only knowledge-site.yml deploys it."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
PAGES_ACTIONS = ("actions/configure-pages", "actions/upload-pages-artifact", "actions/deploy-pages")


def steps(workflow: Path):
    for job in (yaml.safe_load(workflow.read_text())["jobs"] or {}).values():
        yield from job.get("steps") or []


def test_only_the_knowledge_site_workflow_touches_pages():
    owners = {workflow.name for workflow in WORKFLOWS.glob("*.yml")
              for step in steps(workflow) if step.get("uses", "").startswith(PAGES_ACTIONS)}
    assert owners == {"knowledge-site.yml"}


def test_every_prediction_review_summary_reads_the_dashboard_status():
    summaries = {workflow.name: step["run"] for workflow in WORKFLOWS.glob("*.yml")
                 for step in steps(workflow) if "scripts.prediction_review" in step.get("run", "")}
    assert set(summaries) == {"knowledge-site.yml", "scan.yml"}
    for name, run in summaries.items():
        assert "dashboard=\\(.dashboard.status" in run, name
        assert ".page." not in run, name
