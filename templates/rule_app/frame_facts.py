"""Fixed frame file: which facts each delivery kind must carry (facts_spec.json, written by the harness).

The harness builds facts_spec.json from the mold's facts_by_kind and from the examiner's own checks, so the builder
and the examiner share one list of required fields. rules.py must use missing_required() for any "missing
information" rule and must not keep its own list.

Spec shape: {"<kind>": {"required": [...], "optional": [...], "by": "intent",
                        "groups": {"<intent value>": {"required": [...]}}}}
"""
from __future__ import annotations

import contextvars
import json
import re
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


def _absent(facts: dict, f: str) -> bool:
    return facts.get(f) is None or (isinstance(facts.get(f), str) and not facts.get(f).strip())


def missing_required(facts: dict) -> list[str]:
    """Required fields for this kind (and its intent, where the spec splits by one) that are absent, None or empty.
    Live, a field the handler left empty is first filled (in place) from the records it read, when one matches."""
    out = []
    for f in required_for(facts):
        if _absent(facts, f):
            v = fill_from_seen(f)
            if v is None and SEEN.get() is not None and _TARGET.search(f):
                # Gym rehearsal 18: an approved $125 refund escalated for a missing "target" (refund target,
                # member/payment id) that no record names. Money goes back to the customer it came from.
                v = next((facts.get(k) for k in _OWNER if facts.get(k) not in (None, "")), None)
                if v is None:
                    v = next((x for x in (fill_from_seen(k) for k in _OWNER) if x not in (None, "")), None)
            if v is not None:
                facts[f] = v
                continue
            out.append(f)
    return out


_TARGET = re.compile(r"^(refund_|payment_|money_)?(target|destination|payee|recipient|refund_to|pay_to)(_id)?$", re.I)
_OWNER = ("member_id", "customer_id", "account_id", "user_id", "client_id")


# Records the app read from the world during the current delivery (ctx.call appends them). Live only: the gate's
# checks call decide() directly, so there this is empty and missing_required() behaves as before.
SEEN: contextvars.ContextVar[list | None] = contextvars.ContextVar("frame_seen_records", default=None)
_NO_SUFFIX = {"id", "ids", "status", "type", "date", "at", "on", "name", "code", "key", "flag", "count", "number", "no"}
_GENERIC = {"is", "has", "flag", "present", "value"}
# Last-word matching only for contact details, where a different prefix names the same thing (requester_email,
# customer_email). Never for quantities, money, dates or ids: contract_months is not requested_months.
_CONTACT = {"email", "phone", "mobile"}


def _words(name: str) -> list[str]:
    return re.findall(r"[a-z]+|\d+", re.sub(r"([a-z])([A-Z])", r"\1_\2", str(name)).lower())


def _flat(rec, depth=0, out=None):
    out = [] if out is None else out
    if isinstance(rec, dict) and depth < 4:
        for k, v in rec.items():
            if isinstance(v, (dict, list)):
                _flat(v, depth + 1, out)
            elif v is not None and v != "":
                out.append((str(k), v))
    elif isinstance(rec, list) and depth < 4:
        for v in rec[:20]:
            _flat(v, depth + 1, out)
    return out


def match_in(record: dict, field: str):
    """`field` in one record (and the records directly inside it), matched as fill_from_seen() does."""
    return _match([kv for kv in _flat(record, 2)], field)


def _match(pairs: list, field: str):
    fw = _words(field)
    core = {w for w in fw if w not in _GENERIC}
    for match in (lambda k: k.lower() == field.lower(),
                  lambda k: core and {w for w in _words(k) if w not in _GENERIC} == core,
                  lambda k: fw and fw[-1] in _CONTACT and _words(k)[-1:] == fw[-1:]):
        vals = [v for k, v in pairs if match(k)]
        if vals:
            return vals[0] if all(v == vals[0] for v in vals) else None
    return None


def fill_from_seen(field: str):
    """A value for `field` from the records read in this delivery, matched by name: the same name, the same words
    apart from generic ones (student_flag ~ student), or the same last word for a contact field (email/phone) when every such field holds the
    same value (requester_email ~ customer_email = email; gym rehearsal 9 sent every ticket to staff for a missing
    requester_email the ticket held as customer_email). None when nothing matches or the matches disagree."""
    recs = SEEN.get()
    if not recs:
        return None
    return _match([kv for r in recs for kv in _flat(r)], field)


_CASE_KEY = re.compile(r"(^|_)(intent|request_type|type|category|topic|reason_code|case_type)$", re.I)


def quarantine_cases(failing_calls: dict, rules: list[str]) -> list[dict]:
    """From the gate's failing money checks ({test: [{"facts": ..., "returned": ...}]}), the kinds of request a
    quarantined rule covers: {"kind": k, "<intent key>": value}, or {"kind": k} when the facts carry no intent."""
    out: list[dict] = []
    for test, calls in (failing_calls or {}).items():
        if not any(str(test).startswith(f"test_{r}_") for r in rules):
            continue
        for c in calls or []:
            f = c.get("facts") if isinstance(c, dict) else None
            if not isinstance(f, dict):
                continue
            case = {"kind": str(f.get("kind", ""))}
            for k, v in f.items():
                if _CASE_KEY.search(str(k)) and k != "kind" and isinstance(v, str) and v:
                    case[k] = v
            if case not in out:
                out.append(case)
    return out
