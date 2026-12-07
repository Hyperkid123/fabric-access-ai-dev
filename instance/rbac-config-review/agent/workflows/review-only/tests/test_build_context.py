"""Context builder pins sources and refuses a stale PR head."""

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest

WORKFLOW_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKFLOW_DIR))

import build_context as context  # noqa: E402
from impact_analysis import changed_lines, parse_file_inventory  # noqa: E402


def git_inventory_result(args, path):
    if len(args) <= 3 or args[3] != "diff":
        return None
    if "--raw" in args:
        return f":100644 100644 {'a' * 40} {'b' * 40} M\0{path}\0"
    if "--numstat" in args:
        return f"1\t1\t{path}\0"
    return None


def test_diff_terms_prefers_changed_contract_identifiers():
    patch = (
        "+++ b/permissions.py\n"
        "+permission = 'inventory.read_hosts'\n"
        "-route = '/api/old-hosts'\n"
        "+route = '/api/hosts'\n"
        " unchanged_permission\n"
    )
    terms = context.diff_terms(patch)
    assert "inventory.read_hosts" in terms
    assert "api/old-hosts" in terms
    assert "unchanged_permission" not in terms


def test_parse_file_inventory_covers_modes_renames_and_binary_files():
    raw = (
        f":100644 100755 {'a' * 40} {'b' * 40} M\0script.sh\0"
        f":100644 100644 {'c' * 40} {'d' * 40} R100\0old.bin\0new.bin\0"
    )
    numstat = "1\t1\tscript.sh\0-\t-\t\0old.bin\0new.bin\0"

    files = parse_file_inventory(raw, numstat)

    assert files[0]["path"] == "script.sh"
    assert files[0]["mode_changed"] is True
    assert files[0]["binary"] is False
    assert files[1]["status"] == "R100"
    assert files[1]["old_path"] == "old.bin"
    assert files[1]["path"] == "new.bin"
    assert files[1]["paths"] == ["old.bin", "new.bin"]
    assert files[1]["binary"] is True


def test_fetch_doc_uses_resolved_sha(monkeypatch):
    sha = "a" * 40
    calls = []

    def fake_gh_json(endpoint):
        calls.append(endpoint)
        if "/commits/" in endpoint:
            return {"sha": sha}
        return {"encoding": "base64", "content": base64.b64encode(b"# Guidance\n").decode()}

    monkeypatch.setattr(context, "gh_json", fake_gh_json)
    text, url = context.fetch_doc("https://github.com/org/docs/blob/main/guides/review.md")
    assert text == "# Guidance\n"
    assert url == f"https://github.com/org/docs/blob/{sha}/guides/review.md"
    assert calls[1].endswith(f"guides/review.md?ref={sha}")


def test_find_matches_uses_git_tracked_related_code(tmp_path):
    repo = tmp_path / "related"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "permissions.py").write_text("permission = 'inventory.read_hosts'\n")
    subprocess.run(["git", "-C", str(repo), "add", "permissions.py"], check=True)
    subprocess.run([
        "git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
        "-c", "commit.gpgsign=false", "commit", "-qm", "seed",
    ], check=True)
    matches = context.find_matches(repo, ["inventory.read_hosts"])
    assert len(matches) == 1
    assert "permissions.py:1:permission" in matches[0]


def test_build_snapshots_related_code_and_any_number_of_docs(tmp_path, monkeypatch):
    sha = "a" * 40
    repo_file = tmp_path / "project-repos.json"
    repo_file.write_text(json.dumps({
        "insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"}
    }))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(context, "load_config", lambda: {
        "repositories": {
            "insights-rbac": {
                "related": [{"id": "rbac-config", "url": "https://github.com/project-kessel/rbac-config",
                             "relationship": "Permission configuration"}],
                "docs": [
                    {"id": "first", "url": "https://github.com/org/docs/blob/main/first.md"},
                    {"id": "second", "url": "https://github.com/org/docs/blob/main/second.md"},
                    {"id": "third", "url": "https://github.com/org/docs/blob/main/third.md"},
                ],
            }
        }
    })

    def fake_run(args, **_kwargs):
        if args[:3] == ["gh", "api", "user"]:
            return json.dumps({"login": "platex-rehor-bot"})
        if len(args) > 4 and args[:2] == ["gh", "api"] and args[-2:] == ["--paginate", "--slurp"]:
            return json.dumps([[]])
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps({"headRefOid": sha, "baseRefOid": "b" * 40, "title": "Permission fix"})
        if args[:3] == ["gh", "pr", "diff"]:
            return "+permission = 'inventory.read_hosts'\n"
        inventory = git_inventory_result(args, "permissions.py")
        if inventory is not None:
            return inventory
        raise AssertionError(args)

    monkeypatch.setattr(context, "run", fake_run)
    monkeypatch.setattr(context, "update_pr_checkout", lambda *_args: sha)
    monkeypatch.setattr(context, "update_related_repo", lambda *_args: "c" * 40)
    monkeypatch.setattr(context, "find_matches", lambda *_args: ["permissions.py:12:inventory.read_hosts"])
    monkeypatch.setattr(context, "fetch_doc_source", lambda url: (
        "# Doc\n", url.replace("/main/", f"/{'d' * 40}/"),
        {"repo": "org/docs", "sha": "d" * 40, "file": url.rsplit("/", 1)[-1]},
    ))
    result = context.build("insights-rbac", 42, sha, "b" * 40, tmp_path / "snapshots")
    assert len(result["docs"]) == 3
    assert all(Path(doc["path"]).suffix == ".txt" for doc in result["docs"])
    assert all(Path(doc["path"]).read_text() == "# Doc\n" for doc in result["docs"])
    assert result["related"][0]["sha"] == "c" * 40
    assert result["related"][0]["matches"] == ["permissions.py:12:inventory.read_hosts"]
    assert result["pr"]["checkout_path"].endswith("project-kessel__insights-rbac--42")
    assert result["pr"]["file_inventory"][0]["path"] == "permissions.py"
    assert Path(result["pr"]["diff_path"]).read_text().startswith("+permission")
    assert Path(result["manifest_path"]).is_file()


def test_build_rejects_changed_head_before_fetching_context(tmp_path, monkeypatch):
    (tmp_path / "project-repos.json").write_text(json.dumps({
        "insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"}
    }))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(context, "load_config", lambda: {"repositories": {}})
    monkeypatch.setattr(context, "run", lambda *_args, **_kwargs: json.dumps({"headRefOid": "b" * 40}))
    with pytest.raises(context.ContextError, match="PR head or base changed"):
        context.build("insights-rbac", 42, "a" * 40, "c" * 40, tmp_path / "snapshots")
    assert not (tmp_path / "snapshots").exists()


def test_build_uses_final_head_line_numbers_for_a_multi_commit_pr(tmp_path, monkeypatch):
    head, base = "a" * 40, "b" * 40
    (tmp_path / "project-repos.json").write_text(json.dumps({
        "insights-rbac": {"upstream": "https://github.com/project-kessel/insights-rbac.git"}
    }))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(context, "load_config", lambda: {"repositories": {}})
    intermediate = (
        "diff --git a/api.py b/api.py\n--- a/api.py\n+++ b/api.py\n"
        "@@ -1,2 +1,3 @@\n first\n+target_permission = True\n last\n"
    )
    consolidated = (
        "diff --git a/api.py b/api.py\n--- a/api.py\n+++ b/api.py\n"
        "@@ -1,2 +1,5 @@\n first\n+prefix_a = 1\n+prefix_b = 2\n+target_permission = True\n last\n"
    )

    def fake_run(args, **_kwargs):
        if args[:3] == ["gh", "api", "user"]:
            return json.dumps({"login": "platex-rehor-bot"})
        if len(args) > 4 and args[:2] == ["gh", "api"] and args[-2:] == ["--paginate", "--slurp"]:
            return json.dumps([[]])
        if args[:3] == ["gh", "pr", "view"]:
            return json.dumps({"headRefOid": head, "baseRefOid": base})
        if args[:3] == ["gh", "pr", "diff"]:
            return intermediate if "--patch" in args else consolidated
        inventory = git_inventory_result(args, "api.py")
        if inventory is not None:
            return inventory
        raise AssertionError(args)

    monkeypatch.setattr(context, "run", fake_run)
    monkeypatch.setattr(context, "update_pr_checkout", lambda *_args: head)
    result = context.build("insights-rbac", 42, head, base, tmp_path / "snapshots")
    lines = changed_lines(Path(result["pr"]["diff_path"]).read_text())
    assert [(line["line"], line["side"]) for line in lines if line["text"] == "target_permission = True"] == [
        (4, "added")
    ]


def test_participant_reply_carries_its_bot_finding_parent(monkeypatch):
    parent = {
        "id": 801,
        "user": {"login": "platex-rehor-bot", "type": "Bot"},
        "body": "Finding details\n\n<!-- dev-review-bot:fabric-access-finding:F1 -->",
    }
    reply = {
        "id": 802,
        "in_reply_to_id": 801,
        "user": {"login": "reviewer", "type": "User"},
        "body": "Rejected; the API has a compatibility requirement.",
        "created_at": "2026-12-07T12:00:00Z",
        "updated_at": "2026-12-07T12:00:00Z",
    }

    def comments(endpoint):
        return [parent, reply] if "/pulls/42/comments?" in endpoint else []

    monkeypatch.setattr(context, "gh_items", comments)
    result = context.participant_comments(
        "org/rbac", 42, {"login": "platex-rehor-bot"},
    )

    assert len(result) == 1
    assert result[0]["comment_key"] == "review-comment:802"
    assert result[0]["parent_finding_id"] == "F1"
