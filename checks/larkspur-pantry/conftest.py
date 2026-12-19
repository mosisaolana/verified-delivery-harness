"""Load the product's rules from PRODUCT_DIR (set by the gate). Written by the harness, not the examiner."""
import importlib.util
import json
import re
import os
import sys
from pathlib import Path

PRODUCT_DIR = Path(os.environ["PRODUCT_DIR"])
sys.path.insert(0, str(PRODUCT_DIR))  # rules.py imports the frame's frame_facts
CONFIG = json.loads((PRODUCT_DIR / "config.json").read_text())
_spec = importlib.util.spec_from_file_location("product_rules", PRODUCT_DIR / "rules.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["product_rules"] = _mod
_spec.loader.exec_module(_mod)
_real_decide = _mod.decide
try:  # rules that restate another rule ("refines" in the mold) count as cited when the rule they restate is
    _MOLD = json.loads((PRODUCT_DIR / "mold.json").read_text())
    _ALIAS = {r["id"]: r["refines"] for r in _MOLD.get("rules", []) if isinstance(r, dict) and r.get("refines")}
except (OSError, ValueError, KeyError, TypeError):
    _ALIAS = {}
try:
    import frame_dates as dates  # the frame's date helpers (harness-owned, same file the app uses)
except ImportError:  # a product built before the helpers existed
    sys.path.append(r"C:\Users\Dude\github\verified-delivery-harness\templates\rule_app")
    import frame_dates as dates  # noqa: F401
_LOG = os.environ.get("DECIDE_LOG")
_MONEYISH = re.compile(r"refund|credit|charge|fee|pay|bill|freeze|cancel|waive|compensat", re.I)


def decide(facts, config):
    """Calls the product's decide() and, for the gate, records the input and the output per test (never the
    expected value) so the builder can be told what its code returned for which input."""
    try:
        out = _real_decide(facts, config)
    except Exception as e:  # a crash is a bug report too: the builder sees the error and the input, not the answer
        if _LOG:
            import traceback
            test = os.environ.get("PYTEST_CURRENT_TEST", "?").split("::")[-1].split(" ")[0]
            where = [f"rules.py line {fr.lineno}: {fr.line}" for fr in traceback.extract_tb(e.__traceback__)
                     if fr.filename.endswith("rules.py")][-1:]
            with open(_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps({"test": test, "facts": facts,
                                    "returned": {"raised": f"{type(e).__name__}: {e}", "at": where}}, default=str) + "\n")
        raise
    if isinstance(out, dict) and out.get("amount") is None and _MONEYISH.search(str(out.get("action", ""))):
        # frame convention: a money action that charges nothing has amount 0.0. Only money-ish actions: Larkspur
        # run 2's gate refused v1 on 9 checks asserting amount is None for apply_change (a skip moves no money).
        out = {**out, "amount": 0.0}
    if _ALIAS and isinstance(out, dict) and isinstance(out.get("rules"), list):
        cited = set(out["rules"])
        extra = [a for a, b in _ALIAS.items() if (b in cited or a in cited) and a not in cited] +                 [b for a, b in _ALIAS.items() if a in cited and b not in cited]
        if extra:
            out = {**out, "rules": list(out["rules"]) + sorted(set(extra))}
    if _LOG:
        test = os.environ.get("PYTEST_CURRENT_TEST", "?").split("::")[-1].split(" ")[0]
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"test": test, "facts": facts, "returned": out}, default=str) + "\n")
    return out
