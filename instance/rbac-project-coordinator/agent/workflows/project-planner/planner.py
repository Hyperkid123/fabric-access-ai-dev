#!/usr/bin/env python3
"""Build and publish the plan requested on a coordinator control ticket."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
sys.path.insert(0, str(Path.cwd() / "presets" / "shared" / "preflight"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "project-coordinator"))
from actions import COMMAND_HELP_FOOTER  # noqa: E402
from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_helpers import (  # noqa: E402
    PLANNER_RECEIPT,
    comments,
    fabric_setting,
    key_of,
    labels,
    parent_key,
    planner_focus,
    planner_receipt,
    implementation_children,
    linked_issues,
    planner_ticket_snapshot,
    search_all,
    status_name,
    ticket_plan_digest,
    value,
)
from plan_contract import compatibility_assignments, load_plan, render_approval_sections, validate_plan  # noqa: E402

COMMENT_LIMIT = 100
REVIEW_AGENT = Path(__file__).resolve().parents[4] / "rbac-config-review" / "agent"
PARENT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")


def in_sandbox() -> bool:
    return os.environ.get("REHOR_INPUT_SOURCE", "").strip() == "sandbox"


def plain_text(value: object) -> str:
    """Read Jira Server text and Jira Cloud's Atlassian Document Format."""
    if isinstance(value, str):
        if value.lstrip().startswith("{"):
            try:
                parsed = json.loads(value)
            except ValueError:
                return value
            if isinstance(parsed, dict) and parsed.get("type") == "doc":
                return plain_text(parsed)
        return value
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind == "text":
        return value.get("text") or ""
    if kind == "hardBreak":
        return "\n"
    if kind in {"inlineCard", "blockCard"}:
        attrs = value.get("attrs")
        url = attrs.get("url") if isinstance(attrs, dict) else None
        return url if isinstance(url, str) else ""
    inner = "".join(plain_text(node) for node in value.get("content") or [])
    return inner + "\n" if kind in {"paragraph", "heading", "codeBlock", "listItem"} else inner


def call(tool: str, args: dict) -> dict:
    result = jira_call(tool, args, timeout=15)
    if not isinstance(result, dict) or result.get("isError") or result.get("success") is False:
        raise RuntimeError(f"{tool} failed for {args['issue_key']}; see the Jira MCP log")
    return result


def get_issue(key: str, *, comments: bool = False, fields: str = "*all") -> dict:
    issue = call("jira_get_issue", {
        "issue_key": key, "fields": fields, "comment_limit": COMMENT_LIMIT if comments else 0,
    })
    if key_of(issue) != key:
        raise RuntimeError(f"Jira response did not contain issue {key}")
    return issue


def issue_context(issue: dict) -> dict:
    assignee = value(issue, "assignee") or {}
    assignee_id = ""
    if isinstance(assignee, dict):
        assignee_id = str(assignee.get("accountId") or assignee.get("name") or assignee.get("key") or "")
    elif isinstance(assignee, str):
        assignee_id = assignee.strip()
    priority = value(issue, "priority") or {}
    issue_type = value(issue, "issuetype") or value(issue, "issue_type") or {}
    return {
        "key": key_of(issue),
        "summary": plain_text(value(issue, "summary")),
        "description": plain_text(value(issue, "description")),
        "repo_labels": sorted({
            label for label in labels(issue)
            if isinstance(label, str) and label.startswith("repo:")
        }),
        "labels": sorted(label for label in labels(issue) if isinstance(label, str)),
        "status": status_name(issue),
        "assignee": assignee_id,
        "priority": str(priority.get("name") or priority.get("id") or "") if isinstance(priority, dict) else str(priority),
        "issue_type": str(issue_type.get("name") or "") if isinstance(issue_type, dict) else str(issue_type),
        "blockers": sorted(linked_issues(issue)[0]),
        "related": sorted(linked_issues(issue)[1]),
    }


def load_jira_document(key: str) -> dict:
    issue = get_issue(key, fields="summary,description")
    return {**issue_context(issue), "url": issue.get("url")}


def current_request(
    control_key: str,
    comment_id: str,
    expected_parent: str | None = None,
) -> dict:
    if in_sandbox():
        if expected_parent is None:
            raise RuntimeError(
                f"{control_key}: sandbox planner builds must pass the preflight parent_key"
            )
        if not PARENT_KEY_RE.fullmatch(expected_parent):
            raise ValueError("Invalid parent issue key for the planner handoff")
    control = get_issue(control_key, comments=True)
    parent = parent_key(control)
    control_label = os.getenv("BOT_LABEL", "").strip()
    recorded_parent = expected_parent
    if (
        not control_label
        or control_label not in labels(control)
        or not parent
        or (recorded_parent and recorded_parent != parent)
    ):
        raise RuntimeError(f"{control_key}: the control label or parent changed after preflight")
    items = comments(control)
    matched = [item for item in items if str(item.get("id") or "") == comment_id]
    focus = planner_focus(matched[0]) if len(matched) == 1 else None
    if focus is None:
        raise RuntimeError(f"{control_key}: planner command comment was removed or changed")
    if any(planner_receipt(item) == comment_id for item in items):
        raise RuntimeError(f"{control_key}: that planner command already has a published plan")
    plan_version = 1 + sum(1 for item in items if planner_receipt(item))
    parent_issue = get_issue(parent, fields="summary,description,labels,priority,issuetype,issuelinks")
    parent_context = issue_context(parent_issue)
    control_context = issue_context(control)
    team_field_id = fabric_setting("TEAM_FIELD_ID")
    if in_sandbox() and not re.fullmatch(r"customfield_\d+", team_field_id):
        raise ValueError("FABRIC_TEAM_FIELD_ID must be a customfield_ number")
    implementation_tickets = []
    ticket_snapshot_hash = ""
    ticket_snapshot = {}
    if re.fullmatch(r"customfield_\d+", team_field_id):
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, team_field_id)
        implementation_tickets = [issue_context(item) for item in children]
        ticket_snapshot = planner_ticket_snapshot(children, team_field_id)
        ticket_snapshot_hash = ticket_plan_digest(ticket_snapshot)
    repo_catalog = json.loads((REVIEW_AGENT / "project-repos.json").read_text(encoding="utf-8"))
    data = {
        "control_key": control_key,
        "comment_id": comment_id,
        "plan_version": plan_version,
        "control": control_context,
        "parent": parent_context,
        "implementation_tickets": implementation_tickets,
        "ticket_snapshot": ticket_snapshot,
        "ticket_snapshot_hash": ticket_snapshot_hash,
        "available_repositories": sorted(repo_catalog),
        "focus": focus,
        "docs_base": os.getenv("BOT_PLANNER_DOCS_BASE_URL", "").strip(),
        "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
        "warnings": [],
    }
    request_id = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return {**data, "request_id": request_id}


def validate_draft(manifest_path: Path, plan_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan = load_plan(plan_path.read_text(encoding="utf-8"))
    errors = validate_plan(plan, manifest)
    return {"status": "valid" if not errors else "invalid", "errors": errors}


def publish(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan_data = None
    if manifest.get("context_available"):
        plan_path = manifest_path.parent / f"plan.v{manifest.get('plan_version')}.yaml"
        if not plan_path.is_file():
            raise ValueError(f"save the versioned draft as {plan_path.name} beside the manifest")
        plan_text = plan_path.read_text(encoding="utf-8")
        if not plan_text.strip() or len(plan_text) > 24_000:
            raise ValueError("plan.vN.yaml must contain between 1 and 24,000 characters")
        plan_data = load_plan(plan_text)
        errors = validate_plan(plan_data, manifest)
        if errors:
            raise ValueError("Plan validation failed: " + "; ".join(errors))
        plan_body = render_approval_sections(plan_data)
        current_keys = {item["key"] for item in manifest.get("implementation_tickets", [])}
        plan_keys = {str(item.get("id") or "") for item in plan_data.get("tickets", [])}
        assignments = compatibility_assignments(plan_data, plan_keys)
        plan_body += "```planner-coordination\n" + json.dumps({
            "input_snapshot_hash": manifest.get("ticket_snapshot_hash"),
            "input_ticket_snapshot": manifest.get("ticket_snapshot", {}),
            "ticket_assignments": {
                key: {
                    "phase": assignments[key]["phase"],
                    "repository": assignments[key]["repository"],
                    "lane": assignments[key]["lane"],
                    "dependencies": item.get("dependencies", []),
                    "criterion_ids": item.get("criterion_ids", []),
                    "definition_of_done": item.get("definition_of_done", []),
                    "touched_modules": item.get("touched_modules", []),
                }
                for item in plan_data.get("tickets", [])
                for key in [str(item.get("id") or "")]
                if key in assignments
            },
            "plan_version": plan_data.get("plan_version"),
            "diff": plan_data.get("diff", []),
            "questions": plan_data.get("questions", []),
            "assumptions": plan_data.get("assumptions", []),
            "tickets": plan_data.get("tickets", []),
        }, sort_keys=True) + "\n```\n"
    control_key, comment_id = manifest["control_key"], manifest["comment_id"]
    manifest_parent = manifest.get("parent")
    expected_parent = manifest.get("parent_key")
    if not expected_parent and isinstance(manifest_parent, dict):
        expected_parent = manifest_parent.get("key")
    request = current_request(control_key, comment_id, expected_parent)
    if manifest["request_id"] != request["request_id"]:
        raise RuntimeError(f"{control_key}: the planner inputs changed after the plan was drafted")
    warnings = manifest["warnings"]
    parent = request["parent"]["key"]
    if not manifest.get("context_available"):
        control = request.get("control") or {}
        has_declarations = bool(
            re.search(r"(?im)^\s*project documentation\s*:", control.get("description") or "")
        )
        if not control.get("repo_labels") and not has_declarations:
            missing = "No repo: labels are set on the parent and no Project documentation is declared on the control ticket."
        else:
            missing = "No readable project documentation or repository context was available; see the context gaps below."
        body = f"PLANNER: Planner update - Context required for {parent}\n\n{missing}\n"
        body += "The planner did not create a technical plan. Add project documentation to the control ticket or resolve the listed context gaps, then post `PLANNER: /coord plan` again."
    else:
        body = f"PLANNER: Planner update - Technical plan for {parent}\n\n{plan_body}\n"
    if warnings:
        body += "**Context gaps**\n\n" + "".join(f"- {warning}\n" for warning in warnings) + "\n"
    if manifest.get("context_available"):
        body += (
            "### Possible next steps\n"
            "- Answer blocking questions and request `PLANNER: /coord plan` to publish the revised plan.\n"
            "- Approve all proposed changes with `COORDINATOR: approve all`, or approve selected diff IDs with `COORDINATOR: approve D1,D2`.\n"
            "- The coordinator writes approved changes to Jira and dispatches unblocked agent tickets.\n\n"
        )
    body += f"\n{COMMAND_HELP_FOOTER}\n\n{PLANNER_RECEIPT} {comment_id}"
    comment = call("jira_add_comment", {"issue_key": control_key, "comment": body})
    return {"status": "published", "control_key": control_key, "comment_id": comment.get("id"), "warnings": warnings}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    build = commands.add_parser("build")
    build.add_argument("control_key")
    build.add_argument("comment_id")
    build.add_argument("parent_key", nargs="?")
    post = commands.add_parser("publish")
    post.add_argument("manifest", type=Path)
    check = commands.add_parser("validate")
    check.add_argument("manifest", type=Path)
    check.add_argument("plan", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "build":
            from build_planner_context import build_context

            result = build_context(
                current_request(args.control_key, args.comment_id, args.parent_key),
                load_jira_document=load_jira_document,
            )
        elif args.action == "publish":
            result = publish(args.manifest)
        else:
            result = validate_draft(args.manifest, args.plan)
            if result["errors"]:
                print(json.dumps(result))
                raise SystemExit(2)
        print(json.dumps(result))
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        parser.exit(1, f"Planner: {exc}\n")
    finally:
        jira_cleanup()


if __name__ == "__main__":
    main()
