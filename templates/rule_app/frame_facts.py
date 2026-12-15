"""Fixed frame file: which facts each delivery kind must carry (facts_spec.json, written by the harness).

The harness builds facts_spec.json from the mold's facts_by_kind AND the examiner's own check inputs, so the
builder and the examiner share one list of required fields. rules.py must use missing_required() for any
"missing information" rule and must not keep its own list.
"""
from __future__ import annotations

import json
from pathlib import Path

_SPEC_FILE = Path(__file__).resolve().parent / "facts_spec.json"
try:
    SPEC: dict = json.loads(_SPEC_FILE.read_text(encoding="utf-8"))
except (OSError, ValueError):
    SPEC = {}


def required_for(kind: str) -> list[str]:
    k = SPEC.get(kind) or {}
    return list(k.get("required", [])) if isinstance(k, dict) else []


def missing_required(facts: dict) -> list[str]:
    """Required fields of facts["kind"] that are absent, None or empty. Unknown kinds require nothing."""
    return [f for f in required_for(str(facts.get("kind", "")))
            if facts.get(f) is None or (isinstance(facts.get(f), str) and not facts.get(f).strip())]
