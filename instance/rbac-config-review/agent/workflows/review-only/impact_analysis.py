"""Derive candidate cross-repository impacts from a pinned review snapshot.

The report identifies changed identifiers and concrete references. It does not
claim that a reference is broken; that requires review and verification.
"""

from __future__ import annotations

import re
from pathlib import Path

IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_.:/-]{5,}")
MATCH = re.compile(r"^(?:HEAD:)?(.+?):(\d+):(.*)$")


def identifiers(line: str) -> set[str]:
    return {
        token for token in IDENTIFIER.findall(line)
        if len(token) <= 100 and any(char in token for char in "._/:-")
    }


def changed_lines(patch: str) -> list[dict]:
    """Parse changed lines with their old or new file line numbers."""
    result: list[dict] = []
    old_file = new_file = None
    old_line = new_line = None
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            old_file = new_file = None
            old_line = new_line = None
        elif line.startswith("--- a/"):
            old_file = line[6:]
        elif line.startswith("--- /dev/null"):
            old_file = None
        elif line.startswith("+++ b/"):
            new_file = line[6:]
        elif line.startswith("+++ /dev/null"):
            new_file = None
        elif line.startswith("@@ "):
            match = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if match:
                old_line, new_line = map(int, match.groups())
        elif old_line is not None and new_line is not None:
            if line.startswith("+") and new_file:
                result.append({"file": new_file, "line": new_line, "side": "added", "text": line[1:]})
                new_line += 1
            elif line.startswith("-") and old_file:
                result.append({"file": old_file, "line": old_line, "side": "removed", "text": line[1:]})
                old_line += 1
            elif line.startswith(" "):
                old_line += 1
                new_line += 1
    return result


def parse_file_inventory(raw_diff: str, numstat: str) -> list[dict]:
    """Parse NUL-delimited Git metadata, including renames, binaries, and modes."""
    records = [item for item in raw_diff.split("\0") if item]
    binary_paths: set[str] = set()
    stats = [item for item in numstat.split("\0") if item]
    index = 0
    while index < len(stats):
        fields = stats[index].split("\t", 2)
        index += 1
        if len(fields) != 3:
            raise ValueError("Git returned malformed numstat output")
        added, deleted, path = fields
        if not path:
            if index + 1 >= len(stats):
                raise ValueError("Git returned an incomplete renamed-file numstat entry")
            index += 1
            path = stats[index]
            index += 1
        if added == "-" and deleted == "-":
            binary_paths.add(path)

    inventory: list[dict] = []
    index = 0
    while index < len(records):
        header = records[index].split()
        index += 1
        if len(header) != 5 or not header[0].startswith(":"):
            raise ValueError("Git returned malformed raw diff output")
        old_mode, new_mode, _, _, status = header
        status_letter = status[:1]
        if status_letter in {"R", "C"}:
            if index + 1 >= len(records):
                raise ValueError("Git returned an incomplete rename/copy entry")
            old_path, new_path = records[index:index + 2]
            index += 2
        else:
            old_path = records[index]
            new_path = None if status_letter == "D" else old_path
            index += 1
        paths = list(dict.fromkeys(path for path in (old_path, new_path) if path))
        inventory.append({
            "status": status,
            "old_path": old_path,
            "path": new_path,
            "paths": paths,
            "old_mode": old_mode,
            "new_mode": new_mode,
            "mode_changed": old_mode != new_mode,
            "binary": any(path in binary_paths for path in paths),
        })
    return inventory


def make_impact_report(manifest: dict, patch: str, file_inventory: list[dict] | None = None) -> dict:
    lines = changed_lines(patch)
    added = set().union(*(identifiers(item["text"]) for item in lines if item["side"] == "added"))
    removed = set().union(*(identifiers(item["text"]) for item in lines if item["side"] == "removed"))
    changed = added | removed
    identifiers_changed = [
        {
            "identifier": token,
            "change": "retained" if token in added and token in removed else "added" if token in added else "removed",
            "locations": [
                {"file": item["file"], "line": item["line"], "side": item["side"]}
                for item in lines if token in identifiers(item["text"])
            ],
        }
        for token in sorted(changed)
    ]
    usages: list[dict] = []
    unavailable: list[dict] = []
    for related in manifest["related"]:
        if related.get("error"):
            unavailable.append({"id": related["id"], "error": related["error"]})
            continue
        for raw in related.get("matches", []):
            match = MATCH.match(raw)
            if not match:
                continue
            file, line, excerpt = match.groups()
            for token in sorted(changed & identifiers(excerpt)):
                usages.append({
                    "identifier": token,
                    "repo": related["repo"],
                    "sha": related["sha"],
                    "file": file,
                    "line": int(line),
                    "excerpt": excerpt[:300],
                    "status": "candidate",
                })
    for doc in manifest["docs"]:
        if doc.get("error"):
            unavailable.append({"id": doc["id"], "error": doc["error"]})
    inventory = file_inventory if isinstance(file_inventory, list) else []
    changed_files = {item["file"] for item in lines}
    for item in inventory:
        for path in item.get("paths", []):
            if isinstance(path, str) and path:
                changed_files.add(path)
    return {
        "pr": {key: manifest["pr"][key] for key in ("repo", "number", "head_sha", "base_sha")},
        "changed_files": sorted(changed_files),
        "file_inventory": inventory,
        "changed_identifiers": identifiers_changed,
        "consumer_usages": usages,
        "unavailable_sources": unavailable,
        "scope": "Candidates from changed identifiers and pinned related-repo search; not confirmed breakage.",
    }


def load_report(manifest: dict) -> dict:
    return make_impact_report(manifest, Path(manifest["pr"]["diff_path"]).read_text())
