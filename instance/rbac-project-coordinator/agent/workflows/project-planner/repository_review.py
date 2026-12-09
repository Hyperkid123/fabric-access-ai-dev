"""Validate and render the planner's early Jira ticket repository review."""

from __future__ import annotations

def validate_review(review: dict, manifest: dict) -> list[str]:
    entries = review.get("tickets") if isinstance(review, dict) else None
    if not isinstance(entries, list):
        return ["repository review must have a tickets list"]
    expected = {item["key"] for item in manifest.get("implementation_tickets", [])}
    repositories = set(manifest.get("available_repositories", []))
    seen: set[str] = set()
    errors: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("each repository review entry must be a mapping")
            continue
        key = entry.get("ticket_id")
        if not isinstance(key, str) or key not in expected or key in seen:
            errors.append(f"unknown or duplicate ticket: {key}")
            continue
        seen.add(key)
        if "repository" not in entry:
            errors.append(f"{key} must specify a repository or null")
        repository = entry.get("repository")
        if repository is not None and (not isinstance(repository, str) or repository not in repositories):
            errors.append(f"{key} repository must be configured or null")
        if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
            errors.append(f"{key} needs an evidence or clarification reason")
    if expected - seen:
        errors.append("repository review omits tickets: " + ", ".join(sorted(expected - seen)))
    return errors


def render_review(review: dict) -> str:
    entries = review["tickets"]
    if not entries:
        return "## Repository mapping\n\nNo existing tickets to map. Repositories for new work are chosen during planning."
    lines = ["## Repository mapping", "", "| # | Ticket | Repository | Evidence or question |", "|---|---|---|---|"]
    for number, item in enumerate(entries, start=1):
        reason = item["reason"].replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {number} | {item['ticket_id']} | {item.get('repository') or 'Needs human input'} | {reason} |")
    return "\n".join(lines)
