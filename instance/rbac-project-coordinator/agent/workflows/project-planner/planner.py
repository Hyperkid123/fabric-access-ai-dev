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

import yaml

sys.path.insert(0, str(Path.cwd() / ".claude" / "skills"))
sys.path.insert(0, str(Path.cwd() / "presets" / "shared" / "preflight"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "project-coordinator"))
from actions import (  # noqa: E402
    COMMAND_HELP_FOOTER, bot_registry, coordinator_repositories, coordinator_trigger_label, implementation_bot,
)
from jira_mcp import jira_call, jira_cleanup  # noqa: E402
from coordinator_helpers import (  # noqa: E402
    PLANNER_RECEIPT,
    acceptance_criteria_fields,
    bot_team_config,
    comment_body,
    comments,
    is_bot_authored,
    key_of,
    labels,
    load_project_repos,
    parent_key,
    planner_focus,
    planner_coordination,
    planner_question_answer,
    planner_receipt,
    implementation_children,
    linked_issues,
    planner_ticket_snapshot,
    search_all,
    status_name,
    ticket_plan_digest,
    team_id,
    value,
)
from plan_contract import compatibility_assignments, load_plan, render_approval_sections, validate_plan  # noqa: E402
from repository_review import render_review, review_from_comment, validate_review  # noqa: E402

COMMENT_LIMIT = 100
REVIEW_AGENT = Path(__file__).resolve().parents[4] / "rbac-config-review" / "agent"
PARENT_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")


def in_sandbox() -> bool:
    return os.environ.get("REHOR_INPUT_SOURCE", "").strip() == "sandbox"


def plain_text(value: object) -> str:
    """Read Jira Server text and Jira Cloud's Atlassian Document Format."""
    if isinstance(value, list):
        return "\n".join(text for item in value if (text := plain_text(item)).strip())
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
        "acceptance_criteria": [
            {"field": item["field"], "text": text}
            for item in acceptance_criteria_fields(issue)
            if (text := plain_text(item["value"]).strip())
        ],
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
    if not PARENT_KEY_RE.fullmatch(control_key) or not re.fullmatch(r"[1-9][0-9]*", comment_id):
        raise ValueError("Invalid control ticket key or planner comment ID")
    if in_sandbox():
        if expected_parent is None:
            raise RuntimeError(
                f"{control_key}: sandbox planner builds must pass the preflight parent_key"
            )
        if not PARENT_KEY_RE.fullmatch(expected_parent):
            raise ValueError("Invalid parent issue key for the planner handoff")
    control = get_issue(control_key, comments=True)
    parent = parent_key(control)
    control_label = coordinator_trigger_label()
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
    command_index = items.index(matched[0])
    previous_plan_index = None
    previous_plan = {}
    for index in range(command_index - 1, -1, -1):
        candidate = planner_coordination(items[index])
        if candidate is not None:
            previous_plan_index = index
            previous_plan = candidate
            break
    prior_questions = []
    answers: dict[str, dict] = {}
    if previous_plan_index is not None:
        prior_questions = [
            item for item in previous_plan.get("questions", [])
            if isinstance(item, dict) and re.fullmatch(r"Q-[1-9][0-9]*", str(item.get("id") or ""))
        ]
        prior_question_ids = {item["id"] for item in prior_questions}
        for answer_comment in items[previous_plan_index + 1:command_index]:
            answer = planner_question_answer(answer_comment)
            if answer and answer["question_id"] in prior_question_ids:
                answers[answer["question_id"]] = {
                    **answer,
                    "comment_id": str(answer_comment.get("id") or ""),
                }
    plan_version = 1 + sum(1 for item in items if planner_receipt(item))
    parent_issue = get_issue(parent, fields="summary,description,labels,priority,issuetype,issuelinks")
    parent_context = issue_context(parent_issue)
    control_context = issue_context(control)
    team = bot_team_config("rbac-project-coordinator")
    team_field_id = team["jira_team_field_id"]
    if control_key.split("-", 1)[0] != team["jira-project"]:
        raise ValueError("Control ticket project differs from the bot catalog")
    if team_id(control, team_field_id) != team["jira_team_id"]:
        raise ValueError("Control ticket Team ID differs from the bot catalog")
    implementation_tickets = []
    ticket_snapshot_hash = ""
    ticket_snapshot = {}
    if re.fullmatch(r"customfield_\d+", team_field_id):
        siblings = search_all(f'parent = "{parent}" ORDER BY key ASC')
        children = implementation_children(siblings, control, team_field_id, control_label)
        implementation_tickets = [issue_context(item) for item in children]
        ticket_snapshot = planner_ticket_snapshot(children, team_field_id)
        ticket_snapshot_hash = ticket_plan_digest(ticket_snapshot)
    request_index = items.index(matched[0])
    previous_review = None
    for item in reversed(items[:request_index]):
        if not is_bot_authored(item):
            continue
        candidate = review_from_comment(comment_body(item))
        if not candidate or candidate.get("ticket_snapshot_hash") != ticket_snapshot_hash:
            continue
        expected = {ticket["key"] for ticket in implementation_tickets}
        entries = candidate.get("tickets")
        if isinstance(entries, list) and len(entries) == len(expected) and all(
            isinstance(entry, dict) and isinstance(entry.get("ticket_id"), str) for entry in entries
        ) and {
            entry.get("ticket_id") for entry in entries
        } == expected:
            previous_review = candidate
            break
    repo_catalog = json.loads((REVIEW_AGENT / "project-repos.json").read_text(encoding="utf-8"))
    context = yaml.safe_load((REVIEW_AGENT / "review-context.yaml").read_text(encoding="utf-8"))
    profiles = context.get("repositories") if isinstance(context, dict) else None
    if not isinstance(profiles, dict):
        raise ValueError("review-context.yaml must contain a repositories mapping")
    docs_base = (os.getenv("FABRIC_PLANNER_DOCS_BASE_URL", "").strip()
                 or os.getenv("BOT_PLANNER_DOCS_BASE_URL", "").strip())
    docs_repos = {
        url.strip() for url in os.getenv("BOT_PLANNER_DOCS_ALLOWED_REPOSITORIES", "").split(",")
        if url.strip()
    }
    for entry in repo_catalog.values():
        url = entry.get("upstream") if isinstance(entry, dict) else None
        if isinstance(url, str) and url.startswith(("https://github.com/", "https://gitlab.cee.redhat.com/")):
            docs_repos.add(url)
    repository_context = {}
    for name, profile in profiles.items():
        if name not in repo_catalog or not isinstance(profile, dict):
            continue
        repository_context[name] = {
            "related": profile.get("related") or [],
            "docs": profile.get("docs") or [],
        }
    implementation = implementation_bot()
    agent_name = next(name for name, agent in bot_registry()["agents"].items() if agent == implementation)
    available = sorted(set(load_project_repos()) & coordinator_repositories()
                       & {repo["name"] for repo in implementation["repositories"]})
    agent_routes = {
        name: {"agent": agent_name, "config_path": implementation["config_path"],
               "trigger": implementation["trigger"]}
        for name in available
    }
    data = {
        "control_key": control_key,
        "comment_id": comment_id,
        "plan_version": plan_version,
        "control": control_context,
        "parent": parent_context,
        "implementation_tickets": implementation_tickets,
        "ticket_snapshot": ticket_snapshot,
        "ticket_snapshot_hash": ticket_snapshot_hash,
        "available_repositories": available,
        "repository_context": repository_context,
        "previous_repository_review": previous_review,
        "team": team,
        "agent_routes": agent_routes,
        "focus": focus,
        "prior_questions": prior_questions,
        "answers": [answers[key] for key in sorted(answers)],
        "docs_base": docs_base,
        "docs_glob": os.getenv("BOT_PLANNER_DOCS_GLOB", "").strip() or "*.md",
        "docs_allowed_repositories": sorted(docs_repos),
        "warnings": [],
    }
    request_id = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return {**data, "request_id": request_id}


def validate_draft(manifest_path: Path, plan_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan = load_plan(plan_path.read_text(encoding="utf-8"))
    errors = validate_plan(plan, manifest)
    return {"status": "valid" if not errors else "invalid", "errors": errors}


def current_manifest_request(manifest: dict) -> dict:
    parent = manifest.get("parent") or {}
    request = current_request(manifest["control_key"], manifest["comment_id"], manifest.get("parent_key") or parent.get("key"))
    if manifest["request_id"] != request["request_id"]:
        raise RuntimeError(f"{manifest['control_key']}: the planner inputs changed after the review was drafted")
    return request


def repository_label_hints(manifest: dict) -> set[str]:
    """Collect repository labels attached to the control, parent, or child tickets."""
    hints = {
        label for label in manifest.get("repository_label_hints", [])
        if isinstance(label, str) and label.startswith("repo:")
    }
    sources = [manifest.get("control"), manifest.get("parent")]
    sources.extend(manifest.get("implementation_tickets") or [])
    for source in sources:
        if isinstance(source, dict):
            hints.update(
                label for label in source.get("repo_labels", [])
                if isinstance(label, str) and label.startswith("repo:")
            )
    return hints


def publish_repository_review(manifest_path: Path, review_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    review = load_plan(review_path.read_text(encoding="utf-8"))
    errors = validate_review(review, manifest)
    if errors:
        raise ValueError("Repository review invalid: " + "; ".join(errors))
    request = current_manifest_request(manifest)
    selected = repository_label_hints(manifest)
    missing_labels = sorted({
        f"repo:{item['repository']}" for item in review["tickets"]
        if item.get("repository") and f"repo:{item['repository']}" not in selected
    })
    unresolved = [
        item["ticket_id"] for item in review["tickets"]
        if item.get("repository") is None or f"repo:{item['repository']}" in missing_labels
    ]
    payload = {"request_id": manifest["request_id"], "ticket_snapshot_hash": manifest["ticket_snapshot_hash"], "tickets": review["tickets"], "needs_info": unresolved}
    control = get_issue(manifest["control_key"], comments=True)
    marker = f"Repository review request: {manifest['comment_id']}"
    for item in comments(control):
        if not is_bot_authored(item):
            continue
        body = comment_body(item)
        if marker in body.splitlines():
            if review_from_comment(body) != payload:
                raise ValueError("A different repository review is already posted; request a new plan")
            return {"status": "needs_input" if unresolved else "ready", "unresolved": unresolved, "comment_id": item.get("id")}
    body = f"PLANNER: Planner update - Repository mapping for {request['parent']['key']}\n\n"
    body += render_review(review) + "\n\n"
    body += "```planner-repository-review\n" + json.dumps(payload, sort_keys=True) + "\n```\n\n"
    body += marker + "\n"
    if unresolved:
        if any(item.get("repository") is None for item in review["tickets"]):
            body += (
                "\nSome ticket repositories remain unknown. The planner will still draft a plan, "
                "keep those tickets human-routed, and include repository ownership as a blocking question.\n"
            )
        if missing_labels:
            body += (
                "\nRepository context is not loaded for these mappings: " + ", ".join(missing_labels) + ". "
                "Add each label to the control ticket, parent Epic, or affected child ticket where it best "
                "describes the work. Planning will continue with the available evidence.\n"
            )
    else:
        body += "\nRepository mapping is complete; the planner will continue with the plan."
    result = call("jira_add_comment", {"issue_key": manifest["control_key"], "comment": body})
    return {"status": "needs_input" if unresolved else "ready", "unresolved": unresolved, "comment_id": result.get("id")}


def require_repository_review(manifest: dict, plan: dict | None) -> None:
    control = get_issue(manifest["control_key"], comments=True)
    marker = f"Repository review request: {manifest['comment_id']}"
    found = [
        review_from_comment(comment_body(item)) for item in comments(control)
        if is_bot_authored(item) and marker in comment_body(item).splitlines()
    ]
    if len(found) != 1 or not isinstance(found[0], dict):
        raise ValueError("Publish the repository review before publishing the plan")
    review = found[0]
    if review.get("request_id") != manifest["request_id"] or review.get("ticket_snapshot_hash") != manifest["ticket_snapshot_hash"]:
        raise ValueError("Repository review does not match the current planner inputs")
    errors = validate_review(review, manifest)
    if errors:
        raise ValueError("Repository review invalid: " + "; ".join(errors))
    if plan is None:
        return
    mappings = {item["ticket_id"]: item["repository"] for item in review["tickets"]}
    selected = repository_label_hints(manifest)
    unresolved = {
        ticket_id for ticket_id, repository in mappings.items()
        if repository is None or f"repo:{repository}" not in selected
    }
    needs_info = review.get("needs_info", [])
    if not isinstance(needs_info, list) or any(not isinstance(item, str) for item in needs_info):
        raise ValueError("Repository review needs_info must be a list of ticket keys")
    if set(needs_info) != unresolved:
        raise ValueError("Repository review needs_info does not match its ticket mappings")
    plan_questions = plan.get("questions") if isinstance(plan.get("questions"), list) else []
    question_tickets = {
        ticket_id
        for question in plan_questions
        if isinstance(question, dict)
        for ticket_id in (question.get("ticket_ids") if isinstance(question.get("ticket_ids"), list) else [])
        if isinstance(ticket_id, str)
    }
    plan_tickets = {
        ticket.get("id"): ticket for ticket in plan.get("tickets", [])
        if isinstance(ticket, dict)
    }
    for ticket_id, repository in mappings.items():
        ticket = plan_tickets.get(ticket_id)
        if not ticket:
            raise ValueError(f"Plan omits repository-reviewed ticket {ticket_id}")
        routing = ticket.get("routing") or {}
        if repository is not None and routing.get("repository") != repository:
            raise ValueError(f"{ticket_id} repository differs from the published repository review; request a new plan")
        if ticket_id in unresolved and (
            routing.get("lane") != "human" or ticket_id not in question_tickets
        ):
            raise ValueError(f"{ticket_id} has unresolved repository context and needs a human-routed blocking question")
    for ticket in plan.get("tickets", []):
        if not isinstance(ticket, dict) or ticket.get("action") == "remove_from_epic":
            continue
        key = ticket.get("id")
        if key in mappings and mappings[key] is None and (ticket.get("routing") or {}).get("repository") is not None:
            raise ValueError(f"{key} has no confirmed repository and must leave routing.repository unset")


def publish(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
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
                "touched_paths": item.get("touched_paths", []),
            }
            for item in plan_data.get("tickets", [])
            for key in [str(item.get("id") or "")]
            if key in assignments
        },
        "plan_version": plan_data.get("plan_version"),
        "diff": plan_data.get("diff", []),
        "questions": plan_data.get("questions", []),
        "question_resolutions": plan_data.get("question_resolutions", []),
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
    require_repository_review(manifest, plan_data)
    warnings = manifest["warnings"]
    parent = request["parent"]["key"]
    body = f"PLANNER: Planner update - Technical plan for {parent}\n\n{plan_body}\n"
    if warnings:
        body += "**Context gaps**\n\n" + "".join(f"- {warning}\n" for warning in warnings) + "\n"
    body += "### Possible next steps\n"
    if plan_data.get("questions"):
        body += "- Answer blocking questions with `answer Q-1: <answer>`, then request `/coord plan` to publish the revised plan.\n"
    if plan_data.get("diff"):
        body += (
            "- After all blocking questions are resolved, approve all proposed changes with `approve all`, "
            "or approve selected diff IDs with `approve D1,D2`.\n"
            "- The coordinator applies approved changes and dispatches unblocked agent tickets.\n"
        )
    elif not plan_data.get("questions"):
        body += "- No Jira changes are proposed; provide project scope and request `/coord plan` again.\n"
    body += "\n"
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
    review = commands.add_parser("review-repositories")
    review.add_argument("manifest", type=Path)
    review.add_argument("review", type=Path)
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
        elif args.action == "review-repositories":
            result = publish_repository_review(args.manifest, args.review)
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
