"""Audit 2026-12-21: the gate must not release on checks that never ran, and app state must store dates."""
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "templates" / "rule_app"))
from harness.gate import run_gate  # noqa: E402
from harness.records import Records  # noqa: E402

ERRORING = '''import pytest


@pytest.fixture
def broken():
    raise RuntimeError("fixture broke")


def test_R1_refund_amount(broken):
    assert True
''' + "".join(f"\n\ndef test_other_{i}():\n    assert True\n" for i in range(12))


def test_money_check_that_errors_is_a_money_failure(tmp_path):
    suite = tmp_path / "checks"
    suite.mkdir()
    (suite / "test_x.py").write_text(ERRORING)
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", tmp_path, suite, 1, None, ["R1"], 0.9)
    assert res["passed"] is False, res
    assert res["money_failures"] == ["test_R1_refund_amount"]
    assert res["runs"][0]["failed"] == 1


def test_missing_suite_is_refused(tmp_path, monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_UNGATED", raising=False)
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", tmp_path, tmp_path / "nope", 1)
    assert res["passed"] is False and res["ungated"] is True
    line = json.loads((tmp_path / "rec" / "gate" / "p.jsonl").read_text().splitlines()[-1])
    assert line["passed"] is False


def test_missing_suite_can_be_allowed_explicitly(tmp_path, monkeypatch):
    monkeypatch.setenv("HARNESS_ALLOW_UNGATED", "1")
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", tmp_path, tmp_path / "nope", 1)
    assert res["passed"] is True and res["ungated"] is True


def test_state_stores_dates(tmp_path):
    from frame_dates import Day  # noqa: E402
    from state import State  # noqa: E402
    s = State(str(tmp_path / "s.db"))
    d = Day.fromisoformat("2026-12-19") if hasattr(Day, "fromisoformat") else date(2026, 12, 19)
    s.put("k", {"day": d, "plain": date(2026, 12, 20)})
    assert s.get("k") == {"day": "2026-12-19", "plain": "2026-12-20"}
    assert s.put_if_absent("k2", [d]) is True
    s.record_event("e1", {"when": d})
    assert s.seen_event("e1") == {"when": "2026-12-19"}
