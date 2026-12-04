"""scheduled-alarm.yml watches workflows by their `name:`; a renamed one would go unwatched."""

from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _load(path: Path) -> dict:
    workflow = yaml.safe_load(path.read_text())
    workflow["on"] = workflow.pop(True, workflow.get("on"))  # YAML 1.1 reads `on:` as True
    return workflow


def test_the_alarm_watches_exactly_the_scheduled_workflows() -> None:
    watched = _load(WORKFLOWS / "scheduled-alarm.yml")["on"]["workflow_run"]["workflows"]
    scheduled = {
        wf["name"] for wf in map(_load, WORKFLOWS.glob("*.yml")) if "schedule" in (wf["on"] or {})
    }
    assert watched, "the alarm watches nothing"
    assert set(watched) <= scheduled, f"not a scheduled workflow: {set(watched) - scheduled}"
    assert scheduled <= set(watched), f"scheduled but unwatched: {scheduled - set(watched)}"


def test_only_default_branch_runs_of_a_schedule_or_dispatch_count() -> None:
    condition = " ".join(_load(WORKFLOWS / "scheduled-alarm.yml")["jobs"]["issue"]["if"].split())
    for clause in (
        """contains(fromJSON('["schedule", "workflow_dispatch"]'), """
        "github.event.workflow_run.event)",
        "github.event.workflow_run.conclusion != 'cancelled'",
        "github.event.workflow_run.head_branch == github.event.repository.default_branch",
    ):
        assert clause in condition, clause


def test_only_the_alarm_job_writes_issues_and_it_checks_out_nothing() -> None:
    workflow = _load(WORKFLOWS / "scheduled-alarm.yml")
    assert workflow["permissions"] == {}
    assert "concurrency" not in workflow, "a skipped run would hold the group"
    assert workflow["jobs"]["issue"]["concurrency"] == {
        "group": "scheduled-alarm-${{ github.event.workflow_run.name }}",
        "cancel-in-progress": False,
    }
    job = workflow["jobs"]["issue"]
    assert job["permissions"] == {"actions": "read", "issues": "write"}
    assert not any("uses" in step for step in job["steps"])


def test_the_issue_is_found_by_title_label_and_bot_author() -> None:
    script = _load(WORKFLOWS / "scheduled-alarm.yml")["jobs"]["issue"]["steps"][0]["run"]
    assert '--label "$label"' in script.split("gh issue list", 1)[1].split("\n")[0]
    assert '.author.login == "app/github-actions"' in script
    assert 'gh issue create --title "$title" --label "$label"' in script
