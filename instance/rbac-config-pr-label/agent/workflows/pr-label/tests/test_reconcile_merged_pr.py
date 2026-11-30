"""Verify the merge and the Jira-side PR association before transitioning."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "reconcile_merged_pr", Path(__file__).resolve().parents[1] / "reconcile_merged_pr.py",
)
assert spec and spec.loader
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)


@pytest.fixture
def reconcile(monkeypatch):
    monkeypatch.setenv("REHOR_INPUT_SOURCE", "sandbox")
    monkeypatch.setenv("FABRIC_JIRA_PROJECT", "RHCLOUD")
    repos = {"demo": {"upstream": "https://github.com/org/demo.git"}}

    def run(key, description, *, state="MERGED", status="In Progress"):
        calls = []
        issue = {"key": key, "description": description, "status": {"name": status}}

        def call(tool, args):
            calls.append(tool)
            if tool == "jira_get_issue":
                return issue
            if tool == "jira_get_transitions":
                return {"transitions": [{"id": "12", "to": {"name": "Release Pending"}}]}
            issue["status"] = {"name": "Release Pending"}
            return {"success": True}

        result = workflow.reconcile(
            "org/demo", 17, key, call=call, read_pr=lambda *_: {"state": state},
            configured_repos=repos,
        )
        return result, calls

    return run


def test_transitions_only_the_jira_issue_that_links_to_the_merged_pr(reconcile):
    result, calls = reconcile("RHCLOUD-41", "See [the PR](https://github.com/org/demo/pull/17).")
    assert result == {"jira_key": "RHCLOUD-41", "transitioned": True}
    assert calls == ["jira_get_issue", "jira_get_transitions", "jira_transition_issue", "jira_get_issue"]


@pytest.mark.parametrize("description", [
    "No recorded pull request",
    "https://github.com/org/demo/pull/170",
    "https://github.com/other/demo/pull/17",
])
def test_issue_link_must_match_exactly(reconcile, description):
    with pytest.raises(ValueError, match="does not link"):
        reconcile("RHCLOUD-41", description)


def test_blocks_other_projects_and_open_prs(reconcile):
    with pytest.raises(ValueError, match="outside the configured project"):
        reconcile("OTHER-41", "https://github.com/org/demo/pull/17")
    with pytest.raises(ValueError, match="has not been merged"):
        reconcile("RHCLOUD-41", "https://github.com/org/demo/pull/17", state="OPEN")


def test_preserves_already_completed_jira_status(reconcile):
    result, calls = reconcile("RHCLOUD-41", "https://github.com/org/demo/pull/17", status="Done")
    assert result == {"jira_key": "RHCLOUD-41", "transitioned": False}
    assert calls == ["jira_get_issue"]
