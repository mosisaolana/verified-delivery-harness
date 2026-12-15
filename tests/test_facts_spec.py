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


def test_frame_dates_conventions():
    sys.path.insert(0, str(ROOT / "templates" / "rule_app"))
    import frame_dates as dt
    assert dt.add_months("2024-01-31", 1).isoformat() == "2024-02-29"
    assert dt.within_months("2024-03-10", "2025-03-09", 12) is True
    assert dt.within_months("2024-03-10", "2025-03-10", 12) is False  # exactly 12 months: not within
    assert dt.within_months("2024-01-15", "2025-03-10", 12) is False  # 14 months
    assert dt.full_months_between("2024-01-15", "2025-03-10") == 13
    assert dt.full_months_between("2024-03-10", "2025-03-10") == 12
    assert dt.within_days("2025-01-01", "2025-01-31", 30) is True and dt.within_days("2025-01-01", "2025-02-01", 30) is False


def test_frame_dates_equal_their_strings():
    sys.path.insert(0, str(ROOT / "templates" / "rule_app"))
    import frame_dates as dt
    x = dt.add_days("2025-03-01", 30)
    assert x == "2025-03-31" and "2025-03-31" == x and x != "2025-04-01"
    assert x < "2025-04-01" and dt.add_months("2025-01-31", 1) == "2025-02-28"
    assert {x: 1}[dt.d("2025-03-31")] == 1 and str(x) == "2025-03-31"


def test_repair_defs_keep_future_import_first_and_accept_fenced_code():
    from harness.build_loop import apply_defs, _compiles
    src = '"""doc"""\nfrom __future__ import annotations\n\nfrom decimal import Decimal\n\n\ndef decide(f, c):\n    return 1\n'
    new, n, _ = apply_defs(src, "=== DEFS: rules.py ===\nfrom decimal import ROUND_HALF_UP\n\ndef decide(f, c):\n"
                                "    return 2\n=== END ===")
    assert n == 2 and _compiles(new) and new.index("__future__") < new.index("ROUND_HALF_UP")
    new, n, _ = apply_defs(src, "Fix:\n```python\ndef decide(f, c):\n    return 3\n```\n")
    assert n == 1 and "return 3" in new and _compiles(new)


def test_within_months_swapped_arguments_raise():
    import pytest
    from harness.build_loop import FRAME_DIR
    import importlib.util
    spec = importlib.util.spec_from_file_location("fd", FRAME_DIR / "frame_dates.py")
    dt = importlib.util.module_from_spec(spec); spec.loader.exec_module(dt)
    with pytest.raises(ValueError, match="swapped"):
        dt.within_months("2025-03-01", "2024-03-01", 12)  # (request, joined): the R5 gym bug
    assert dt.within_months("2024-03-01", "2025-03-01", 12) is False
