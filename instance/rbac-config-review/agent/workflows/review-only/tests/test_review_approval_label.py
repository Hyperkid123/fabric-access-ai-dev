"""Approval is withheld only when verified ledger entries remain open."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_approval_label as approval  # noqa: E402


def test_rejected_candidates_do_not_block_approval(monkeypatch, tmp_path):
    ledger = tmp_path / "ledger.json"
    ledger.write_text(json.dumps([{"status": "rejected"}, {"status": "addressed"}]))
    calls = []
    monkeypatch.setattr(approval, "_check_revision", lambda *_: calls.append("check"))
    monkeypatch.setattr(approval, "_ensure_label", lambda *_: calls.append("ensure"))
    monkeypatch.setattr(approval, "_add_label", lambda *_: calls.append("add"))
    monkeypatch.setattr(approval, "_remove_label", lambda *_: calls.append("remove") or True)
    result = approval.synchronize("org/demo", 1, "a" * 40, "b" * 40, "sync", ledger)
    assert result["action"] == "added"
    assert result["verified_findings"] == 1
    assert calls == ["check", "ensure", "add", "check"]

    ledger.write_text(json.dumps([{"status": "rejected"}, {"status": "open"}]))
    calls.clear()
    result = approval.synchronize("org/demo", 1, "a" * 40, "b" * 40, "sync", ledger)
    assert result["action"] == "removed"
    assert calls == ["check", "remove", "check"]
