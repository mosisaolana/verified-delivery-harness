"""The shared required-field list: complete check inputs are never 'missing'; missing-field checks are covered."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.build_loop import derive_facts_spec  # noqa: E402

CALLS = [
    {"test": "test_R4_fee", "facts": {"kind": "ticket.created", "intent": "cancellation", "member_joined_on": "2024-01-15", "now": "2025-03-10"}},
    {"test": "test_R2_missing_join_date", "facts": {"kind": "ticket.created", "intent": "cancellation", "now": "2025-03-10"}},
    {"test": "test_R5_freeze", "facts": {"kind": "ticket.created", "intent": "freeze", "requested_start_date": "2025-04-01", "now": "2025-03-10"}},
    {"test": "test_R2_missing_freeze_start", "facts": {"kind": "ticket.created", "intent": "freeze", "requested_start_date": None, "now": "2025-03-10"}},
    {"test": "test_R10_approved", "facts": {"kind": "approval.decided", "approval_id": "a1", "refund_amount": 120.0}},
]


def test_spec_splits_by_intent_and_frame_reads_it(tmp_path, monkeypatch):
    spec = derive_facts_spec(CALLS, {"approval.decided": {"required": ["approval_id", "refund_amount", "member_id"]}})
    t = spec["ticket.created"]
    assert t["by"] == "intent"
    assert t["groups"]["cancellation"]["required"] == ["member_joined_on"]
    assert t["groups"]["freeze"]["required"] == ["requested_start_date"]
    # declared but never sent by any check -> not required (the app would escalate a complete input)
    assert spec["approval.decided"]["required"] == ["approval_id", "refund_amount"]

    (tmp_path / "facts_spec.json").write_text(json.dumps(spec))
    import importlib.util
    src = (ROOT / "templates" / "rule_app" / "frame_facts.py").read_text()
    (tmp_path / "frame_facts.py").write_text(src)
    sp = importlib.util.spec_from_file_location("frame_facts_t", tmp_path / "frame_facts.py")
    m = importlib.util.module_from_spec(sp)
    sp.loader.exec_module(m)
    for c in CALLS:
        missing = m.missing_required(c["facts"])
        assert bool(missing) == ("missing" in c["test"]), (c["test"], missing)
