"""Frame for a generated app. The harness's builder writes rules.py and handler.py; this file is fixed.

The frame owns: health, the /deliver endpoint, duplicate events (same event_id, or same approval_id and decision
for approval events -> first result),
per-entity locks, retries on service errors, and the answer format. handler.handle decides.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

from ctx import Ctx, RuleQuarantined
from frame_handover import hand_to_person
from state import State
from worldapi import WorldAPI, WorldCallError

HERE = Path(__file__).resolve().parent
VERSION = os.environ.get("APP_VERSION", "dev")
CONFIG = json.loads((HERE / "config.json").read_text()) if (HERE / "config.json").exists() else {}
state = State(os.environ.get("APP_STATE_DB", str(HERE / "state.db")), VERSION)
world = WorldAPI()
try:  # approval events get the facts saved with the request (see ctx.merge_pending_into_decide)
    import rules as _rules
    from ctx import merge_pending_into_decide
    merge_pending_into_decide(_rules, state)  # before handler imports it, so `from rules import decide` is wrapped too
    from ctx import quarantine_decide
    _q = json.loads((HERE / "quarantine.json").read_text()) if (HERE / "quarantine.json").exists() else {}
    quarantine_decide(_rules, _q.get("rules") or [])
except ImportError:
    pass
import handler  # noqa: E402
locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
log = logging.getLogger("app")
app = FastAPI()


class Delivery(BaseModel):
    request_id: str
    kind: str | None = None
    virtual_now: str | None = None
    payload: Any = None
    product_id: str | None = None


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": VERSION}


@app.post("/deliver")
async def deliver(d: Delivery):
    payload = d.payload if isinstance(d.payload, dict) else {"value": d.payload}
    event_id = payload.get("event_id")
    if not event_id and payload.get("approval_id") and "approval" in (d.kind or ""):
        # One decision per approval: a re-sent approval event with a new id still changes nothing.
        event_id = f"{d.kind}:{payload.get('approval_id')}:{payload.get('decision') or payload.get('status') or ''}"
    if event_id:
        seen = state.seen_event(str(event_id))
        if seen:
            return {**seen, "summary": f"duplicate event {event_id}: nothing changed"}
    entity = str(handler.entity_of(d.kind or "", payload) if hasattr(handler, "entity_of") else d.request_id)
    ctx = Ctx(world, state, CONFIG, d.virtual_now, d.request_id)
    kind = d.kind or ""
    customer = not ("approval" in kind or kind.startswith("schedule"))
    async with locks[entity]:
        try:
            res = await handler.handle(kind, payload, ctx)
        except WorldCallError as e:
            log.exception("service error")
            return {"status": "deferred", "summary": f"service error, will retry: {str(e)[:200]}"}
        except (Exception, RuleQuarantined) as e:  # noqa: BLE001  a crash or quarantined rule must not drop a message
            log.exception("handler stopped")
            if not customer:
                raise
            res = {"status": "handled", "summary": f"{type(e).__name__}: {str(e)[:200]}"}
            crashed = True
        else:
            crashed = False
        if not isinstance(res, dict):
            res = {"status": "handled", "summary": str(res)[:500]}
        if ctx.writes and not crashed:
            state.put(f"acted:{entity}", True)
        if customer and (crashed or (not ctx.writes and res.get("status") != "deferred"
                                     and state.get(f"acted:{entity}") is None)):
            # Safety net (gym rehearsal 6): the handler finished a customer message without doing anything in the
            # world (it wanted a field the delivery does not carry). Hand it to a person instead of dropping it.
            reason = ("The app could not handle this request automatically (" + str(res.get("summary", ""))[:200] +
                      "); a team member needs to read and decide it.")
            try:
                done = await hand_to_person(ctx, kind, payload, reason, entity)
            except Exception as e:  # noqa: BLE001
                log.exception("hand-over failed")
                done = [f"hand-over failed: {e}"[:200]]
            if done:
                res = {"status": "handled", "summary": f"{res.get('summary', '')} -> handed to a person "
                                                       f"({'; '.join(done)})"}
            else:  # the world offers no way to hand over: say so loudly, keep the handler's own status
                res = {**res, "summary": f"{res.get('summary', '')} (NOT handed to a person: no hand-over tool)"}
    status = res.get("status") if res.get("status") in ("handled", "deferred", "rejected") else "handled"
    out = {"status": status, "summary": str(res.get("summary", ""))[:2000]}
    if event_id:
        state.record_event(str(event_id), out)
    return out
