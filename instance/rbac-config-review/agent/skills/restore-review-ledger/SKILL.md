---
name: restore-review-ledger
description: Materialize validated review state from the review task's Bot Memory document.
---

# Restore the review task document

For selected tracked review, resume, verification, or feedback work with
`work.ledger_restore = "runner"`, run from `$HOME/app`. In a sandbox, use
`$HOME/app/instance/rbac-config-review/agent/workflows/review-only`; the legacy
runner uses `data/remote-config/instance/rbac-config-review/agent/workflows/review-only`.
Do not depend on `REHOR_SCRIPT_DIR` or assume remote config exists in a sandbox.

Use the immutable task reference from preflight:

```sh
python3 "<review-workflow-dir>/restore_review_ledger.py" \
  --repo '<work.repo>' --pr '<work.number>' \
  --head-sha '<work.head_sha>' --base-sha '<work.base_sha>' \
  --review-id '<work.status_review_id>' --task-key '<work.task_key>'
```

The helper reads `review-ledger-v1` from that Bot Memory task, validates its
JSON Schema and semantic invariants, checks instance ownership and the live PR
revisions, then writes a temporary local ledger for this run. The task document
is authoritative. GitHub status reviews contain readable summaries and a
revision marker only; never restore state from a comment body or a legacy local
ledger path.

Append `--pending` only for a preflight-marked retry of a pending publication
on the exact head/base pair. The helper checks the saved publication and its
validated artifacts against the task document, then materializes those retry
artifacts into a fresh local directory. Use the returned paths as-is; do not
rebuild review results or advance the review counter. A malformed or missing
task document, a mismatched publication, or any missing required artifact
blocks the work item.

If the task document is missing but preflight marked an approved explicit
re-review with `--allow-missing-state`, initialize an empty ledger at count
zero. This is a new review history; do not recover finding IDs or decisions
from historical comments. Otherwise stop and ask for the documented fresh
re-review request. The helper does not write to GitHub or Bot Memory.
