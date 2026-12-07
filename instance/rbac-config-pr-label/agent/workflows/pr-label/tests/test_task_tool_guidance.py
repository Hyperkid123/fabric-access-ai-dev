"""Guard the Code Mode task-tool clarification in the profile instructions.

Stage evidence (cycle runs 90879/90892/90915/90920/90926, 2026-12-04): triage
sessions saw the cycle prompt name task_list/task_add/task_check_capacity as
plain tool calls, found none in the first-class tool list, and reported
"task tools unavailable" without a single tool event — while task_work cycle
90905 on the same runtime reached every bot-memory tool through Code Mode
execute (tools["bot-memory"].… and search({query, namespace: "bot-memory"})).
The clarification below must stay so discovery sessions take the working path
and still report honestly when execute itself fails.
"""

from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parents[3]
PROFILE = AGENT_DIR / "AGENTS.md"
WORKFLOW = AGENT_DIR / "workflows" / "pr-label" / "AGENTS.md"


def test_profile_documents_code_mode_only_task_tools():
    text = PROFILE.read_text(encoding="utf-8")
    assert "## Task tools are Code Mode-only" in text
    # The executable path that stage cycle 90905 verified.
    assert 'tools["bot-memory"]' in text
    assert 'search({ query: "<tool-name>", namespace: "bot-memory" })' in text
    # Absence from the first-class list is normal, not an outage.
    assert "NOT first-class tools" in text
    assert "not an outage" in text


def test_profile_keeps_honest_failure_reporting():
    text = PROFILE.read_text(encoding="utf-8")
    # "unavailable" is allowed only with execute/bot-memory error evidence.
    assert "ONLY when `execute` itself errors" in text
    assert "missing from `search` results" in text


def test_workflow_claim_instructions_preserved():
    text = WORKFLOW.read_text(encoding="utf-8")
    # Legitimate discovery: the claim path must keep naming the task tools.
    assert "task_check_capacity" in text
    assert "task_add" in text
