"""SAFE FALLBACK handler (written by the harness, not a model).

The only world call it ever makes is a hand-over to people (a tool whose name says escalate / hand over /
assign / transfer), once per ticket. It never calls a money, approval, cancel or reply tool. If the world has no
such tool, it records the request as handled and needing a person, and does nothing else."""
from __future__ import annotations

import re

import rules

HANDOVER = re.compile(r"escalat|hand_?off|hand_?over|handover|assign|transfer|route_to|to_(staff|human|person)", re.I)
NEVER = re.compile(r"refund|pay|charge|credit|cancel|freeze|approv|reply|send|email|message|update|delete", re.I)
TEXT_FIELDS = re.compile(r"reason|note|summary|message|description|comment|text|body", re.I)


def entity_of(kind: str, payload: dict) -> str:
    for k in ("ticket_id", "case_id", "request_id", "id", "member_id", "customer_id"):
        if payload.get(k):
            return f"{k}:{payload[k]}"
    return kind


def _pick_tool(schemas: dict) -> str | None:
    names = [n for n in schemas if HANDOVER.search(n) and not NEVER.search(n.replace("escalat", ""))]
    return sorted(names, key=len)[0] if names else None


def _args(schema: dict, payload: dict, reason: str, key: str) -> dict | None:
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    flat = dict(payload)
    for v in list(payload.values()):
        if isinstance(v, dict):
            flat = {**v, **flat}
    out = {}
    for p in props:
        if p in flat and flat[p] is not None:
            out[p] = flat[p]
        elif p == "idempotency_key":
            out[p] = key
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
    tool = _pick_tool(ctx.world.schemas)
    reason = "Automated handling is not available for this request yet; a team member needs to decide it."
    if tool:
        args = _args(ctx.world.schemas.get(tool), payload, reason, key)
        if args is not None:
            await ctx.world.call(tool, **args)
            ctx.state.put(f"done:{key}", True)
            return {"status": "handled", "summary": f"{d['action']}: handed {entity} to a person via {tool}"}
    ctx.state.put(f"done:{key}", True)
    return {"status": "handled", "summary": f"{d['action']}: {entity} needs a person (no hand-over tool found); "
                                            "nothing was changed"}
