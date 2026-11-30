#!/usr/bin/env python3
"""Move a verified Jira issue for a merged GitHub PR to Release Pending."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

RECONCILED_STATUSES = {"release pending", "done", "closed", "resolved"}


def jira_project() -> str:
    project = os.getenv("FABRIC_JIRA_PROJECT", "").strip()
    if os.getenv("REHOR_INPUT_SOURCE") != "sandbox":
        project = project or os.getenv("BOT_JIRA_PROJECT", "").strip() or "RHCLOUD"
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", project):
        raise ValueError("A valid PR label Jira project must be configured")
    return project


def has_pr_link(description: object, repo: str, number: int) -> bool:
    """Require the issue itself to identify this exact PR."""
    if not isinstance(description, str):
        return False
    for link in re.findall(r"https://[^\s<>()\[\]\"']+", description):
        parsed = urlsplit(link.rstrip(".,;"))
        if (
            parsed.netloc.casefold() == "github.com"
            and parsed.path.rstrip("/").casefold() == f"/{repo}/pull/{number}".casefold()
        ):
            return True
    return False


def issue_fields(issue: object, key: str) -> dict:
    if not isinstance(issue, dict) or (issue.get("key") or issue.get("issue_key")) != key:
        raise RuntimeError("Jira did not return the expected issue")
    fields = issue.get("fields", issue)
    if not isinstance(fields, dict):
        raise RuntimeError("Jira did not return issue fields")
    return fields


def status_name(status: object) -> str:
    name = status.get("name") if isinstance(status, dict) else status
    return name.casefold() if isinstance(name, str) else ""


def reconcile(repo: str, number: int, key: str, *, call, read_pr, configured_repos: dict) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or number < 1:
        raise ValueError("Invalid GitHub repository or PR number")
    upstream = f"https://github.com/{repo}".casefold()
    if not any(
        isinstance(item, dict) and str(item.get("upstream", "")).removesuffix(".git").rstrip("/").casefold() == upstream
        for item in configured_repos.values()
    ):
        raise ValueError("PR repository is not configured for this workflow")
    if not re.fullmatch(rf"{re.escape(jira_project())}-[1-9][0-9]*", key):
        raise ValueError("Jira issue is outside the configured project")
    if read_pr(repo, number).get("state") != "MERGED":
        raise ValueError("PR has not been merged")
    fields = issue_fields(call("jira_get_issue", {"issue_key": key, "fields": "description,status"}), key)
    if not has_pr_link(fields.get("description"), repo, number):
        raise ValueError("Jira issue description does not link to this exact GitHub PR")
    if status_name(fields.get("status")) in RECONCILED_STATUSES:
        return {"jira_key": key, "transitioned": False}
    result = call("jira_get_transitions", {"issue_key": key})
    transitions = result if isinstance(result, list) else result.get("transitions") if isinstance(result, dict) else None
    if isinstance(result, dict) and transitions is None and isinstance(result.get("data"), dict):
        transitions = result["data"].get("transitions")
    options = [
        str(item.get("id") or "") for item in transitions or []
        if isinstance(item, dict) and status_name(item.get("to") or item.get("name")) == "release pending"
    ]
    if len(options) != 1 or not options[0].isdigit():
        raise ValueError("Jira did not return a unique transition to Release Pending")
    result = call("jira_transition_issue", {"issue_key": key, "transition_id": options[0]})
    if isinstance(result, dict) and (result.get("isError") or result.get("success") is False):
        raise RuntimeError("Jira rejected the Release Pending transition")
    refreshed = issue_fields(call("jira_get_issue", {"issue_key": key, "fields": "status"}), key)
    if status_name(refreshed.get("status")) != "release pending":
        raise RuntimeError("Jira did not confirm Release Pending")
    return {"jira_key": key, "transitioned": True}


def read_pr(repo: str, number: int) -> dict:
    result = subprocess.run(
        ["gh", "pr", "view", str(number), "--repo", repo, "--json", "state"],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, required=True)
    parser.add_argument("--jira-key", required=True)
    args = parser.parse_args()
    root = Path.home() / "app"
    sys.path.insert(0, str(root / ".claude" / "skills"))
    sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
    from jira_mcp import jira_call, jira_cleanup

    try:
        repo_file = Path(__file__).resolve().parents[2] / "project-repos.json"
        print(json.dumps(reconcile(
            args.repo, args.pr, args.jira_key, call=jira_call, read_pr=read_pr,
            configured_repos=json.loads(repo_file.read_text(encoding="utf-8")),
        )))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Merge reconciliation blocked: {error}\n")
    finally:
        jira_cleanup()


if __name__ == "__main__":
    main()
