"""Fixed frame file: hand a customer request to a person with the world's own tools (no model, no money).

Used by app.py as a safety net: a customer message that ends with no action at all (the handler wrote nothing to
the world, or raised) is handed to a person instead of being dropped. Same plan as the safe fallback:
  1. a hand-over tool (escalate / hand over / assign / transfer / route to staff), else
  2. an internal note (note / comment tool) plus a status that means "needs a person".
Never calls a refund, payment, charge, credit, billing, cancel, freeze, approval, reply or email tool."""
from __future__ import annotations

import re

HANDOVER = re.compile(r"escalat|hand_?off|hand_?over|assign|transfer|route_to|to_(staff|human|person|agent)", re.I)
NOTE = re.compile(r"(^|_)(note|internal_note|comment|add_note|add_comment)s?($|_)", re.I)
STATUS = re.compile(r"(set|change|update)_?status|(^|_)status($|_)", re.I)
MONEY_OR_CUSTOMER = re.compile(r"refund|pay|charge|credit|bill|invoice|cancel|freeze|approv|reply|email|send|sms|"
                               r"delete|close", re.I)
NEEDS_PERSON = re.compile(r"escalat|staff|human|person|needs|pending|review|hold|open|waiting", re.I)
TEXT_FIELDS = re.compile(r"reason|note|summary|message|description|comment|text|body", re.I)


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




async def hand_to_person(ctx, kind: str, payload: dict, reason: str, entity: str) -> list[str]:
    """Run the hand-over plan once per entity. Returns the steps done ([] when the world offers none)."""
    key = ctx.key("frame-handover", entity)
    if ctx.state.get(f"done:{key}") is not None:
        return ["already handed to a person by an earlier delivery of this same message"]
    await ctx.world.load_schemas()
    done = []
    for tool, step in handover_plan(ctx.world.schemas):
        args = _args(ctx.world.schemas.get(tool), payload, reason, key, step)
        if args is not None:
            await ctx.world.call(tool, **args)
            done.append(f"{step} via {tool}")
    if done:
        ctx.state.put(f"done:{key}", True)
    return done


REPLY = re.compile(r"(^|_)(reply|respond|respond_to|answer|send_message|message_customer|email_customer)($|_)", re.I)
_NOT_CUSTOMER = re.compile(r"note|internal|staff|team|slack|channel|approv", re.I)
HOLDING = "Thanks for your message. A member of our team will look at it and follow up with you shortly."


def replied(ctx) -> bool:
    """Did this delivery already send the customer a reply?"""
    return any(REPLY.search(t) and not _NOT_CUSTOMER.search(t) for t, _ in getattr(ctx, "write_calls", []))


def signed(ctx, text: str) -> str:
    """The client's sign-off from config (a parameter named like signature / sign_off), when the text lacks it."""
    for k, v in (ctx.config or {}).items():
        if re.search(r"sign", str(k), re.I) and isinstance(v, str) and 2 < len(v) < 80:
            sig = v.strip()
            return text if sig.lstrip("-— ").lower() in text.lower() else f"{text} {sig if sig[0] in '-—' else '— ' + sig}"
    return text


async def send_reply(ctx, payload: dict, text: str, entity: str) -> str | None:
    """Gym rehearsals 17-19: a hand-over or an approved refund left the customer without a word. The frame sends
    a short signed reply once per entity with the world's reply tool. Returns the tool used, or None."""
    key = ctx.key("frame-reply", entity)
    if ctx.state.get(f"done:{key}") is not None or replied(ctx):
        return None
    await ctx.world.load_schemas()
    for tool in sorted(ctx.world.schemas, key=len):
        if REPLY.search(tool) and not _NOT_CUSTOMER.search(tool):
            ids = {k: v for k, v in payload.items() if not TEXT_FIELDS.search(str(k)) and
                   not re.fullmatch(r"(status|state|decision)", str(k), re.I)}  # never echo the customer's text
            args = _args(ctx.world.schemas.get(tool), ids, signed(ctx, text), key, "reply")
            if args is not None:
                await ctx.world.call(tool, **args)
                ctx.state.put(f"done:{key}", True)
                return tool
    return None
