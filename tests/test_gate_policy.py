"""Release policy: a money check failing only on its final rule citation is not a money failure."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harness.build_loop import CONFTEST, FRAME_DIR  # noqa: E402
from harness.gate import run_gate  # noqa: E402
from harness.records import Records  # noqa: E402

TESTS = '''from conftest import decide, CONFIG


def test_R4_no_fee_cites_rule():
    d = decide({"kind": "t", "months": 14}, CONFIG)
    assert round(d["amount"], 2) == 0.0
    assert "R4" in d["rules"]


def test_R5_fee_amount():
    d = decide({"kind": "t", "months": 3}, CONFIG)
    assert "R5" in d["rules"]
    assert round(d["amount"], 2) == 25.0
''' + "".join(f"\n\ndef test_R1_ok_{i}():\n    assert decide({{'kind': 't', 'months': 1}}, CONFIG)['ok']\n" for i in range(20))


def _setup(tmp_path, rules_src):
    suite = tmp_path / "checks"
    suite.mkdir()
    (suite / "conftest.py").write_text(CONFTEST.replace("@FRAME_DIR@", str(FRAME_DIR)))
    (suite / "test_rules.py").write_text(TESTS)
    prod = tmp_path / "prod"
    prod.mkdir()
    (prod / "config.json").write_text("{}")
    (prod / "rules.py").write_text(rules_src)
    return suite, prod


def test_citation_only_money_failure_is_released(tmp_path):
    suite, prod = _setup(tmp_path, "def decide(f, c):\n    return {'ok': True, 'rules': ['R3', 'R5'], "
                                   "'amount': 0.0 if f['months'] > 12 else 25.0}\n")
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", prod, suite, 2, None, ["R4", "R5"], 0.9)
    assert res["passed"] is True, json.dumps(res)[:800]
    assert res["citation_only"] == ["test_R4_no_fee_cites_rule"]


def test_wrong_amount_is_refused(tmp_path):
    suite, prod = _setup(tmp_path, "def decide(f, c):\n    return {'ok': True, 'rules': ['R4', 'R5'], 'amount': 10.0}\n")
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", prod, suite, 1, None, ["R4", "R5"], 0.9)
    assert res["passed"] is False and set(res["money_failures"]) == {"test_R4_no_fee_cites_rule", "test_R5_fee_amount"}


def test_restated_rule_counts_as_cited(tmp_path):
    suite, prod = _setup(tmp_path, "def decide(f, c):\n    return {'ok': True, 'rules': ['R4', 'R5'], "
                                   "'amount': 0.0 if f['months'] > 12 else 25.0}\n")
    (suite / "test_rules.py").write_text("from conftest import decide, CONFIG\n\n\ndef test_R19_cites_restated():\n"
                                         "    assert 'R19' in decide({'kind': 't', 'months': 14}, CONFIG)['rules']\n")
    (prod / "mold.json").write_text(json.dumps({"rules": [{"id": "R4"}, {"id": "R19", "refines": "R4"}]}))
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", prod, suite, 1)
    assert res["passed"] is True, json.dumps(res)[:600]


def test_money_action_without_amount_reads_as_zero(tmp_path):
    suite, prod = _setup(tmp_path, "def decide(f, c):\n    return {'action': 'apply_cancel', 'amount': None, 'rules': ['R2']}\n")
    (suite / "test_rules.py").write_text("from conftest import decide, CONFIG\n\n\ndef test_R2_student_no_fee():\n"
                                         "    assert decide({'kind': 't'}, CONFIG)['amount'] == 0\n")
    res = run_gate(Records(tmp_path / "rec"), "p", "v1", prod, suite, 1)
    assert res["passed"] is True, json.dumps(res)[:600]
