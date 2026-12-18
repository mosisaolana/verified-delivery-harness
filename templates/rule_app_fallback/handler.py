"""SAFE FALLBACK handler (written by the harness, not a model).

It only hands requests to people, once per ticket, using the world's own tools in this order:
  1. a hand-over tool (name says escalate / hand over / assign / transfer / route to staff), else
  2. an internal note on the ticket (note / comment tool) plus a ticket status that means "needs a person"
     (status tool; a value from its enum such as escalated / pending / open, else "escalated").
It never calls a refund, payment, charge, credit, billing, cancel, freeze, approval, reply or email tool, and does
nothing for approval events and scheduled jobs. handover_plan() is also used by the harness before release, so a
world with no way to hand over is reported loudly instead of silently doing nothing."""
from __future__ import annotations

import re

import rules

HANDOVER = re.compile(r"escalat|hand_?off|hand_?over|assign|transfer|route_to|to_(staff|human|person|agent)", re.I)
NOTE = re.compile(r"(^|_)(note|internal_note|comment|add_note|add_comment)s?($|_)", re.I)
STATUS = re.compile(r"(set|change|update)_?status|(^|_)status($|_)", re.I)
MONEY_OR_CUSTOMER = re.compile(r"refund|pay|charge|credit|bill|invoice|cancel|freeze|approv|reply|email|send|sms|"
                               r"delete|close", re.I)
NEEDS_PERSON = re.compile(r"escalat|staff|human|person|needs|pending|review|hold|open|waiting", re.I)
TEXT_FIELDS = re.compile(r"reason|note|summary|message|description|comment|text|body", re.I)
REASON = ("Automated handling is not available for this request yet (safe fallback); a team member needs to "
          "read and decide it.")


def _ok(name: str) -> bool:
    return not MONEY_OR_CUSTOMER.search(name)


def handover_plan(schemas: dict) -> list[tuple[str, str]]:
    """[(tool, "handover"|"note"|"status")] in call order; empty when the world offers no way to hand over."""
    names = sorted(schemas, key=len)
    h = [n for n in names if HANDOVER.search(n) and _ok(n.replace("escalat", "x"))]
    if h:
        return [(h[0], "handover")]
    plan = []
    note = [n for n in names if NOTE.search(n) and _ok(n)]
    status = [n for n in names if STATUS.search(n) and _ok(n) and not n.lower().startswith(("get", "read", "list"))]
    if note:
        plan.append((note[0], "note"))
    if status:
        plan.append((status[0], "status"))
    return plan


def entity_of(kind: str, payload: dict) -> str:
    for k in ("ticket_id", "case_id", "request_id", "id", "member_id", "customer_id"):
        if payload.get(k):
            return f"{k}:{payload[k]}"
    return kind


def _status_value(schema: dict, prop: str) -> str:
    enum = ((schema or {}).get("properties", {}).get(prop) or {}).get("enum") or []
    for v in enum:
        if isinstance(v, str) and NEEDS_PERSON.search(v):
            return v
    return "escalated"


def _args(schema: dict, payload: dict, reason: str, key: str, step: str = "handover") -> dict | None:
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    flat = dict(payload)
    for v in list(payload.values()):
        if isinstance(v, dict):
            flat = {**v, **flat}
    out = {}
    for p in props:
        if p in flat and flat[p] is not None and not isinstance(flat[p], (dict, list)):
            out[p] = flat[p]
        elif p == "idempotency_key":
            out[p] = f"{key}:{step}"
        elif step == "status" and re.fullmatch(r"(new_)?(status|state)", p, re.I):
            out[p] = _status_value(schema, p)
        elif TEXT_FIELDS.search(p):
            out[p] = reason
    return out if required <= set(out) else None


async def handle(kind: str, payload: dict, ctx) -> dict:
    d = rules.decide({"kind": kind, **{k: v for k, v in payload.items() if not isinstance(v, (dict, list))}},
                     ctx.config)
    if "approval" in kind or kind.startswith("schedule"):
        return {"status": "handled", "summary": f"safe fallback: no action for {kind} (nothing was automated)"}
    entity = entity_of(kind, payload)
    key = ctx.key("fallback-handover", entity)
    if ctx.state.get(f"done:{key}") is not None:  # the frame's per-entity lock makes check-then-mark safe
        return {"status": "handled", "summary": f"safe fallback: {entity} already handed to a person"}
    await ctx.world.load_schemas()
    if ctx.world.enabled and not ctx.world.schemas:
        # Larkspur run 2: Sim Hours answered 502 while the app listed the world's tools, and the fallback rejected
        # the first tickets as "no hand-over tool". An unreadable tool list is an outage: defer, retry later.
        from worldapi import WorldCallError
        raise WorldCallError("world tools unavailable (could not list them); retry later")
    done = []
    for tool, step in handover_plan(ctx.world.schemas):
        args = _args(ctx.world.schemas.get(tool), payload, REASON, key, step)
        if args is not None:
            await ctx.call(tool, **args)  # through ctx: the frame counts it as an action
            done.append(f"{step} via {tool}")
    if done:
        ctx.state.put(f"done:{key}", True)
        return {"status": "handled", "summary": f"{d['action']}: handed {entity} to a person ({'; '.join(done)})"}
    return {"status": "rejected", "summary": f"SAFE FALLBACK COULD NOT HAND OVER {entity}: the world has no "
                                             "hand-over, note or status tool this app can call; nothing was changed"}
