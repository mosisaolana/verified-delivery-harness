"""Fixed frame file: which facts each delivery kind must carry (facts_spec.json, written by the harness).

The harness builds facts_spec.json from the mold's facts_by_kind and from the examiner's own checks, so the builder
and the examiner share one list of required fields. rules.py must use missing_required() for any "missing
information" rule and must not keep its own list.

Spec shape: {"<kind>": {"required": [...], "optional": [...], "by": "intent",
                        "groups": {"<intent value>": {"required": [...]}}}}
"""
from __future__ import annotations

import json
from pathlib import Path

_SPEC_FILE = Path(__file__).resolve().parent / "facts_spec.json"
try:
    SPEC: dict = json.loads(_SPEC_FILE.read_text(encoding="utf-8"))
except (OSError, ValueError):
    SPEC = {}


def required_for(facts: dict) -> list[str]:
    k = SPEC.get(str(facts.get("kind", ""))) or {}
    if not isinstance(k, dict):
        return []
    req = list(k.get("required", []))
    by = k.get("by")
    if by:
        g = (k.get("groups") or {}).get(str(facts.get(by)))
        if isinstance(g, dict):
            req += [f for f in g.get("required", []) if f not in req]
    return req


def missing_required(facts: dict) -> list[str]:
    """Required fields for this kind (and its intent, where the spec splits by one) that are absent, None or empty."""
    return [f for f in required_for(facts)
            if facts.get(f) is None or (isinstance(facts.get(f), str) and not facts.get(f).strip())]
