"""Run the restoration CLI with the real codec and mocked remote reads."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publication_artifacts import digest  # noqa: E402
import restore_review_ledger as restore  # noqa: E402
import task_document_state as task_state  # noqa: E402


REPO = "org/rbac"
PR = 7
REVIEW = 18
TASK = f"review-only:github:{REPO}#{PR}"
HEAD, BASE, OLD = "a" * 40, "b" * 40, "c" * 40
PR_ENDPOINT = f"repos/{REPO}/pulls/{PR}"
REVIEW_ENDPOINT = f"{PR_ENDPOINT}/reviews/{REVIEW}"
FINDINGS = [{"id": "F1", "status": "addressed", "severity": "nit", "source_dimensions": []}]


def risk_assessment(head=HEAD, base=BASE):
    return {
        "risk": "low",
        "explanation": "The change affects one permission default.",
        "evidence_files": ["api.py"],
        "head_sha": head,
        "base_sha": base,
        "stale": False,
    }


def body(head=HEAD, base=BASE, count=2):
    return (
        f"## Review {count + 1}\n\nAdjust defaults.\n\n"
        "Change risk: Low\n\n"
        f"<!-- dev-review-bot:fabric-access-review:{head}:{base} -->"
    )


def review_state():
    return {
        "schema_version": 1,
        "task_key": TASK,
        "repo": REPO,
        "pr": PR,
        "head_sha": HEAD,
        "base_sha": BASE,
        "update_count": 2,
        "findings": FINDINGS,
        "risk_assessment": risk_assessment(),
    }


def artifact_bundle():
    artifacts = {
        "ledger": FINDINGS,
        "inline_comments": [],
        "context_question_comments": None,
        "context_response_comments": None,
        "risk_assessment": risk_assessment(),
        "comment_links": None,
    }
    return {
        "version": 1,
        "sha256": {name: digest(value) for name, value in artifacts.items()},
        "artifacts": artifacts,
    }


def participant_feedback(ident, status, disposition, comment_id):
    return {
        "id": ident,
        "status": status,
        "severity": "not recorded",
        "source_dimensions": [],
        "category": "participant_feedback",
        "source": "issue comment",
        "source_author": "reviewer",
        "source_comment_key": f"issue:{comment_id}",
        "source_comment_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{comment_id}",
        "source_comment_updated_at": "2026-12-08T13:00:00Z",
        "claim": "Keep this review suggestion in the participant-feedback ledger.",
        "disposition": disposition,
    }


@pytest.fixture
def runner(monkeypatch, tmp_path):
    review = {"state": "COMMENTED", "user": {"login": "review-bot"}, "body": body(OLD, OLD)}
    live = {"state": "open", "head": {"sha": HEAD}, "base": {"sha": BASE}}
    responses = {PR_ENDPOINT: live, REVIEW_ENDPOINT: review, f"{REVIEW_ENDPOINT}/comments": [[]]}
    commands = []

    def gh(command, **_kwargs):
        commands.append(command)
        assert command[:2] == ["gh", "api"]
        assert command[3:] == (["--paginate", "--slurp"] if command[2].endswith("/comments") else [])
        return subprocess.CompletedProcess(command, 0, json.dumps(responses[command[2]]), "")

    publication = {"body": body()}
    pending = {
        "repo": REPO, "pr": PR, "head_sha": HEAD, "base_sha": BASE, "operation": "review",
        "publication_body": publication["body"], "publication_json": publication,
        "publication_sha256": digest(publication), "publication_artifacts": artifact_bundle(),
        "update_count": 2,
    }
    task = {"external_key": TASK, "source_type": "github", "instance_id": "review-instance",
            "status": "in_progress", "metadata": {"review_id": REVIEW, "pending_publication": pending}}
    document = {
        "id": 91, "revision": 1, "name": "review-ledger-v1", "external_key": TASK,
        "source_type": "github", "data": review_state(),
    }
    memory_calls = []

    def memory_call(tool, arguments):
        memory_calls.append((tool, arguments))
        if tool == "task_get":
            return task
        if tool == "task_document_list":
            return [] if task.get("missing_document") else [{"name": "review-ledger-v1"}]
        if tool == "task_document_get":
            return document
        raise AssertionError(tool)

    cleanup = Mock()
    monkeypatch.setattr(restore, "resolve_memory_tools", lambda: (memory_call, cleanup))
    monkeypatch.setattr(task_state, "resolve_memory_tools", lambda: (memory_call, cleanup))
    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setenv("GH_USER_NAME", "Review-Bot")
    monkeypatch.setenv("BOT_INSTANCE_ID", "review-instance")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["restore_review_ledger.py", "--repo", REPO, "--pr", str(PR),
                                     "--head-sha", HEAD, "--base-sha", BASE, "--review-id", str(REVIEW),
                                     "--task-key", TASK])
    return task, document, responses, commands, memory_calls, cleanup


def test_restores_tracked_historical_ledger_read_only(runner, capsys):
    _, _, _, commands, memory_calls, cleanup = runner
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "review"
    assert output["update_count"] == 2
    assert output["pr_summary"] == "Adjust defaults."
    path = Path(output["ledger_path"])
    assert path.is_absolute() and path.parent.name == "restored-ledgers"
    assert json.loads(path.read_text()) == FINDINGS
    assert json.loads(Path(output["risk_assessment_path"]).read_text()) == risk_assessment()
    assert [command[2] for command in commands] == [PR_ENDPOINT, REVIEW_ENDPOINT, PR_ENDPOINT]
    assert [tool for tool, _ in memory_calls] == [
        "task_get", "task_document_list", "task_document_get", "task_get",
    ]
    assert cleanup.call_count == 2


def test_restores_informational_and_superseded_C_comments(runner, capsys):
    _, document, _, _, _, _ = runner
    c1 = participant_feedback("C1", "informational", "informational", 101)
    c2 = participant_feedback("C2", "superseded", "follow-up", 102)
    document["data"]["findings"] = [*FINDINGS, c1, c2]

    restore.main()

    output = json.loads(capsys.readouterr().out)
    ledger = json.loads(Path(output["ledger_path"]).read_text())
    assert ledger[-2:] == [c1, c2]


def test_non_actionable_C_statuses_remain_invalid_for_F_findings():
    state = review_state()
    state["findings"] = [{
        "id": "F1", "status": "informational", "severity": "low", "source_dimensions": [],
    }]

    with pytest.raises(ValueError, match="invalid for a code finding"):
        task_state.validate_state(state, TASK, REPO, PR)


def test_restores_validated_body_for_pending_retry(runner, capsys):
    _, _, responses, commands, _, _ = runner
    responses[REVIEW_ENDPOINT].update(state="PENDING", body="", commit_id=HEAD)
    sys.argv.append("--pending")
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert output["source"] == "pending"
    assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS
    artifacts = output["publication_artifacts"]
    assert json.loads(Path(artifacts["publication"]).read_text())["body"] == body()
    assert json.loads(Path(artifacts["inline_comments"]).read_text()) == []
    assert json.loads(Path(artifacts["risk_assessment"]).read_text()) == risk_assessment()
    assert Path(output["pending_state_path"]).is_file()
    assert f"{REVIEW_ENDPOINT}/comments" in [command[2] for command in commands]


@pytest.mark.parametrize("failure", ["wrong-task", "paused", "wrong-id", "wrong-author", "base-changed",
                                     "head-changed", "missing-document", "pending-mismatch",
                                     "pending-body-mismatch", "pending-comments", "pending-stale-draft"])
def test_fails_closed_without_materializing_anything(runner, capsys, failure):
    task, _, responses, _, _, _ = runner
    review = responses[REVIEW_ENDPOINT]
    pending = task["metadata"]["pending_publication"]
    if failure == "wrong-task":
        task["instance_id"] = "other-instance"
    elif failure == "paused":
        task["status"] = "paused"
    elif failure == "wrong-id":
        task["metadata"]["review_id"] = REVIEW + 1
    elif failure == "wrong-author":
        review["user"]["login"] = "another-user"
        sys.argv.append("--pending")
    elif failure in {"base-changed", "head-changed"}:
        responses[PR_ENDPOINT][failure.split("-")[0]]["sha"] = OLD
    elif failure == "missing-document":
        task["missing_document"] = True
    else:
        sys.argv.append("--pending")
        if failure == "pending-mismatch":
            pending["update_count"] = 3
        elif failure == "pending-body-mismatch":
            pending["publication_json"]["body"] = "different"
        else:
            review.update(state="PENDING", body="", commit_id=HEAD)
            if failure == "pending-comments":
                responses[f"{REVIEW_ENDPOINT}/comments"] = [[{"id": 1}]]
            else:
                review["commit_id"] = OLD

    with pytest.raises(SystemExit) as exc:
        restore.main()
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert not captured.out and "Ledger restoration blocked" in captured.err
    assert not Path("data").exists()


def test_legacy_comment_payload_is_ignored(runner, capsys):
    _, _, responses, _, _, _ = runner
    responses[REVIEW_ENDPOINT]["body"] = (
        "## Review 3\n\nOld human-readable summary.\n"
        "<!-- dev-review-bot:review-ledger:v1:malformed -->"
    )
    restore.main()
    output = json.loads(capsys.readouterr().out)
    assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS


@pytest.mark.parametrize("failure", [None, "wrong-owner", "changed-head", "legacy"])
def test_selected_profile_invokes_helper_without_pythonpath(tmp_path, failure):
    home = tmp_path / "private" / "home"
    app = home / "app"
    profile_root = app / "data/remote-config" if failure == "legacy" else app
    workflow = profile_root / "instance/rbac-config-review/agent/workflows/review-only"
    shutil.copytree(Path(restore.__file__).parent, workflow)
    agent = workflow.parents[1]
    shutil.copy2(Path(__file__).resolve().parents[3] / "instance.yaml", agent / "instance.yaml")
    bot = app / "bot"
    bot.mkdir()
    (bot / "__init__.py").write_text("")
    repo = Path(__file__).resolve().parents[6]
    shutil.copy2(repo / "dev-bot/bot/coordinator_bridge.py", bot / "coordinator_bridge.py")
    task = {"external_key": TASK, "source_type": "github", "instance_id": (
        "other-instance" if failure == "wrong-owner" else "review-instance"
    ), "status": "pr_open", "metadata": {"review_id": REVIEW}}
    document = {
        "id": 91, "revision": 1, "name": "review-ledger-v1", "external_key": TASK,
        "source_type": "github", "data": review_state(),
    }
    (bot / "memory_mcp.py").write_text(
        "import json\n"
        f"task = json.loads({json.dumps(json.dumps(task))})\n"
        f"document = json.loads({json.dumps(json.dumps(document))})\n"
        "def memory_call(tool, arguments):\n"
        "    if tool == 'task_get': return task\n"
        "    if tool == 'task_document_list': return [{'name': 'review-ledger-v1'}]\n"
        "    if tool == 'task_document_get': return document\n"
        "    raise AssertionError(tool)\n"
        "def memory_cleanup(): pass\n"
    )
    responses = {
        PR_ENDPOINT: {"state": "open", "head": {"sha": OLD if failure == "changed-head" else HEAD},
                      "base": {"sha": BASE}},
        REVIEW_ENDPOINT: {"state": "COMMENTED", "user": {"login": "review-bot"}, "body": body(OLD, OLD)},
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f"responses = json.loads({json.dumps(json.dumps(responses))})\n"
        "print(json.dumps(responses[sys.argv[2]]))\n"
    )
    gh.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bin_dir}:{os.defpath}", "REHOR_INPUT_SOURCE": "sandbox",
           "BOT_CONFIG_PATH": "instance/rbac-config-review", "BOT_INSTANCE_ID": "review-instance",
           "GH_USER_NAME": "review-bot"}
    if failure == "legacy":
        env.pop("REHOR_INPUT_SOURCE")
    else:
        selected = subprocess.run(
            [sys.executable, "-c", "from pathlib import Path; from bot.coordinator_bridge import _baked_profile; "
             "print(_baked_profile(Path.cwd())[0])"],
            cwd=app, env=env, capture_output=True, text=True, check=False,
        )
        assert selected.returncode == 0, selected.stderr
        assert Path(selected.stdout.strip()) == agent
        assert not (app / "data/remote-config").exists()
    context_help = subprocess.run(
        [sys.executable, str(workflow / "build_context.py"), "--help"],
        cwd=app, env=env, capture_output=True, text=True, check=False,
    )
    assert context_help.returncode == 0, context_help.stderr
    command = [sys.executable, str(workflow / "restore_review_ledger.py"), "--repo", REPO,
               "--pr", str(PR), "--head-sha", HEAD, "--base-sha", BASE,
               "--review-id", str(REVIEW), "--task-key", TASK]
    result = subprocess.run(command, cwd=app, env=env, capture_output=True, text=True, check=False)
    if failure in {"wrong-owner", "changed-head"}:
        assert result.returncode != 0
        assert "Ledger restoration blocked" in result.stderr
        assert not (app / "data").exists()
    else:
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert Path(output["ledger_path"]).is_relative_to(app / "data")
        assert json.loads(Path(output["ledger_path"]).read_text()) == FINDINGS
