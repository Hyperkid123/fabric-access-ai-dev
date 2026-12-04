"""Jira configuration follows catalog team ownership for each target repo."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_config  # noqa: E402
from jira_config import resolve  # noqa: E402
from review_config import ReviewConfigError, bot_team_config, load_config  # noqa: E402


@pytest.mark.parametrize(("repo", "target", "team_id", "name", "labels"), [
    ("insights-rbac", "project-kessel/insights-rbac", "b3a2bba6-3493-446f-aa14-a58d8b2334b8", "Console - Access", []),
    ("insights-rbac", "project-kessel/inventory-api", "0565e73b-8086-4228-9d8e-58a35ae78984", "Console - Kessel", []),
    ("insights-chrome", "RedHatInsights/insights-chrome", "ae9633ff-0523-49b5-b99b-16342fc5a327", "Console - Framework", ["platform-experience-services"]),
])
def test_target_repository_uses_its_owning_team(repo, target, team_id, name, labels):
    env = {"REHOR_INPUT_SOURCE": "sandbox", "FABRIC_JIRA_COMPONENT_ID_INSIGHTS_CHROME": "12345",
           "FABRIC_JIRA_PROJECT_INSIGHTS_CHROME": "WRONG", "FABRIC_JIRA_LABELS_INSIGHTS_CHROME": '["wrong"]'}
    result = resolve(repo, target, environ=env)
    assert result["project"] == "RHCLOUD"
    assert result["team_field"] == "customfield_10001"
    assert result["team_id"] == team_id
    assert result["team_name"] == name
    assert result["labels"] == labels
    if repo == "insights-chrome":
        assert result["component_id"] == "12345"


def test_review_profiles_do_not_require_project_or_label_environment():
    for context in load_config()["repositories"].values():
        for profile in context.get("jira", {}).get("profiles", {}).values():
            assert "project_env" not in profile
            assert "labels_env" not in profile


@pytest.mark.parametrize("refs", [[], ["missing"], ["first", "second"]])
def test_review_rejects_missing_or_ambiguous_agent_team(monkeypatch, tmp_path, refs):
    path = tmp_path / "catalog.yaml"
    path.write_text(json.dumps({"teams": {}, "agents": {"rbac-config-review": {"teams": refs}}}))
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(path))
    with pytest.raises(ReviewConfigError, match="team"):
        bot_team_config("rbac-config-review")


def test_target_team_must_be_unique(monkeypatch, tmp_path):
    team = {"name": "A", "jira_team_id": "1", "jira_team_field_id": "customfield_1",
            "jira-project": "SYNTH", "jira_labels": [], "repositories": [{"name": "insights-rbac"}]}
    path = tmp_path / "catalog.yaml"
    path.write_text(json.dumps({"teams": {"first": team, "second": team}}))
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(path))
    with pytest.raises(ReviewConfigError, match="one owning team"):
        resolve("insights-rbac", "project-kessel/insights-rbac", environ={})


def test_missing_catalog_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENTS_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    with pytest.raises(ReviewConfigError, match="Cannot read bot team catalog"):
        resolve("insights-rbac", "project-kessel/insights-rbac", environ={})


def test_invalid_component_fails_closed():
    with pytest.raises(ReviewConfigError, match="component"):
        resolve("insights-chrome", "RedHatInsights/insights-chrome",
                environ={"FABRIC_JIRA_COMPONENT_ID_INSIGHTS_CHROME": "not-a-number"})


def test_sandbox_requires_configured_component():
    with pytest.raises(ReviewConfigError, match="FABRIC_JIRA_COMPONENT_ID_INSIGHTS_CHROME"):
        resolve("insights-chrome", "RedHatInsights/insights-chrome",
                environ={"REHOR_INPUT_SOURCE": "sandbox", "BOT_JIRA_COMPONENT_ID_INSIGHTS_CHROME": "12345"})
