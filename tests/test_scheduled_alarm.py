"""scheduled-alarm.yml watches workflows by their `name:`; a renamed one would go unwatched."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _load(path: Path) -> dict:
    workflow = yaml.safe_load(path.read_text())
    workflow["on"] = workflow.pop(True, workflow.get("on"))  # YAML 1.1 reads `on:` as True
    return workflow


def test_every_watched_workflow_exists_and_runs_on_a_schedule() -> None:
    watched = _load(WORKFLOWS / "scheduled-alarm.yml")["on"]["workflow_run"]["workflows"]
    scheduled = {
        wf["name"] for wf in map(_load, WORKFLOWS.glob("*.yml")) if "schedule" in (wf["on"] or {})
    }
    assert watched, "the alarm watches nothing"
    assert set(watched) <= scheduled, f"not a scheduled workflow: {set(watched) - scheduled}"


def test_only_the_alarm_job_writes_issues_and_it_checks_out_nothing() -> None:
    job = _load(WORKFLOWS / "scheduled-alarm.yml")["jobs"]["issue"]
    assert job["permissions"] == {"actions": "read", "issues": "write"}
    assert not any("uses" in step for step in job["steps"])
