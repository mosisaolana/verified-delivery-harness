"""Placeholder handler: the builder replaces this file."""
import rules


def entity_of(kind: str, payload: dict) -> str:
    return str(payload.get("id") or payload.get("ticket_id") or kind)


async def handle(kind: str, payload: dict, ctx) -> dict:
    d = rules.decide({"kind": kind, "payload": payload}, ctx.config)
    return {"status": "handled", "summary": f"{d['action']}: {d['reason']}"}
