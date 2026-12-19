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
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

from ctx import Ctx, RuleQuarantined
from frame_handover import hand_to_person, send_reply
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
    quarantine_decide(_rules, _q.get("rules") or [], _q.get("cases") or [])
    from ctx import track_decisions
    track_decisions(_rules)  # outermost: the frame sees the decision the handler acted on
except ImportError:
    pass
import handler  # noqa: E402

# Customer messages (the frame's safety net applies to them): the same kinds the build's smoke deliveries use.
CUSTOMER_KIND = re.compile(r"ticket|message|email|chat|request|case|inquiry|enquiry|complaint|contact", re.I)
_ID_KEYS = ("ticket_id", "message_id", "email_id", "chat_id", "case_id", "request_id", "conversation_id", "id")


def _delivery_key(kind: str, payload: dict, request_id: str) -> str:
    """What one customer message is: its own id (ticket/message/email...), else the delivery's request id. The
    safety net's markers use it, so one message's action never hides another message's lack of one."""
    for k in _ID_KEYS:
        if payload.get(k) not in (None, ""):
            return f"{kind}:{k}:{payload[k]}"
    for k, v in payload.items():
        if str(k).endswith("_id") and v not in (None, "") and not isinstance(v, (dict, list)):
            return f"{kind}:{k}:{v}"
    return f"{kind}:request:{request_id}"


async def _holding_reply(ctx, payload: dict, dkey: str, res: dict) -> None:
    """After the frame handed a customer message over: a short signed holding reply, unless one was sent."""
    from frame_handover import HOLDING
    try:
        tool = await send_reply(ctx, payload, HOLDING, "holding:" + dkey)
        if tool:
            res["summary"] = f"{res.get('summary', '')}; holding reply via {tool}"
    except Exception:  # noqa: BLE001  the hand-over is what matters; the reply is a courtesy
        log.exception("holding reply failed")


def _not_event_own(payload: dict) -> dict:
    """An approval event's fields minus its own status/decision/ids and empty values: what may stand beside the
    request's saved facts when the frame writes to the customer's ticket."""
    return {k: v for k, v in payload.items() if v not in (None, "") and not re.fullmatch(
        r"(status|state|decision|approval_id|event_id|note|comment|reason|approver)", str(k), re.I)}


def _gives_up(decision: dict) -> bool:
    from ctx import _TO_PERSON
    act = str(decision.get("action", "")) if isinstance(decision, dict) else ""
    return bool(act) and (bool(_TO_PERSON.search(act)) or "escalat" in act.lower()) and \
        not re.search(r"duplicate|ignore|no_?op|noop", act, re.I)


def _transient(e: BaseException) -> bool:
    """A world/transport outage (connection, timeout, MCP task group), not a bug in the handler: retry later."""
    seen = 0
    while e is not None and seen < 6:
        if isinstance(e, (WorldCallError, OSError, TimeoutError, asyncio.TimeoutError, ConnectionError)):
            return True
        mod = type(e).__module__ or ""
        if mod.startswith(("httpx", "httpcore", "anyio", "mcp")) or type(e).__name__ in ("ExceptionGroup",
                                                                                          "BaseExceptionGroup"):
            subs = getattr(e, "exceptions", None)
            return True if subs is None else any(_transient(x) for x in subs)
        e = e.__cause__ or e.__context__
        seen += 1
    return False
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
    customer = bool(CUSTOMER_KIND.search(kind)) and "approval" not in kind
    dkey = _delivery_key(kind, payload, d.request_id)
    handed = False
    ctx.kind = kind
    if "approval" in kind and payload.get("approval_id") not in (None, ""):
        p = ctx.pending(str(payload["approval_id"])) or {}
        facts = p.get("facts") if isinstance(p.get("facts"), dict) else {}
        tid = next((facts[k] for k in ("ticket_id", "message_id", "email_id", "chat_id", "case_id", "conversation_id")
                    if facts.get(k) not in (None, "")), None)
        if tid is not None and str(tid) != str(payload["approval_id"]):
            ctx.id_fix = {str(payload["approval_id"]): str(tid)}
        ctx.pending_facts = dict(facts)
        ctx.seen.clear()  # pending() above was the frame's own look, not the handler's
    async with locks[entity]:
        # Larkspur run 5: a delivery cut by the 20 s defer had already paid; its retry ran the handler again, which
        # said "duplicate, no action", and the unpaid-money net then handed the paid ticket to a person.
        acted_before = state.get(f"acted:{dkey}") is not None
        try:
            res = await handler.handle(kind, payload, ctx)
        except WorldCallError as e:
            log.exception("service error")
            return {"status": "deferred", "summary": f"service error, will retry: {str(e)[:200]}"}
        except (Exception, RuleQuarantined) as e:  # noqa: BLE001  a crash or quarantined rule must not drop a message
            if not isinstance(e, RuleQuarantined) and _transient(e):
                log.exception("world unreachable")
                return {"status": "deferred", "summary": f"world unreachable, will retry: {str(e)[:200]}"}
            log.exception("handler stopped")
            if isinstance(e, RuleQuarantined) and "approval" in kind:
                # an approval for a quarantined rule: a person decides; hand over the request it belongs to
                p = ctx.pending(str(payload.get("approval_id", ""))) or {}
                target = {**(p.get("facts") or {}), **_not_event_own(payload)}
                try:
                    done = await hand_to_person(ctx, kind, target, f"Approval {payload.get('approval_id')} was "
                                                f"decided, but {e}. A team member needs to finish it.", dkey)
                except Exception as e2:  # noqa: BLE001
                    log.exception("hand-over failed")
                    return {"status": "deferred", "summary": f"hand-over failed, will retry: {str(e2)[:200]}"}
                out = {"status": "handled", "summary": f"{e} -> " + ("handed to a person (" + "; ".join(done) + ")"
                                                                       if done else "NOT handed over: no tool")}
                if event_id:
                    state.record_event(str(event_id), out)
                return out
            if not customer:
                raise
            res = {"status": "handled", "summary": f"{type(e).__name__}: {str(e)[:200]}"}
            crashed = True
        else:
            crashed = False
        if not isinstance(res, dict):
            res = {"status": "handled", "summary": str(res)[:500]}
        if ctx.writes and not crashed:
            state.put(f"acted:{dkey}", True)
        if customer and (crashed or (not ctx.writes and res.get("status") != "deferred"
                                     and state.get(f"acted:{dkey}") is None)):
            # Safety net (gym rehearsal 6): the handler finished a customer message without doing anything in the
            # world (it wanted a field the delivery does not carry). Hand it to a person instead of dropping it.
            reason = ("The app could not handle this request automatically (" + str(res.get("summary", ""))[:200] +
                      "); a team member needs to read and decide it.")
            _due = state.get(f"unpaid_due:{dkey}")
            if isinstance(_due, dict):
                reason += (f" An earlier attempt decided {_due.get('action')} with ${_due.get('amount')} that was "
                           f"never moved.")
            try:
                done = await hand_to_person(ctx, kind, payload, reason, dkey)
            except Exception as e:  # noqa: BLE001  not handed over: let the delivery come again (event not recorded)
                log.exception("hand-over failed")
                return {"status": "deferred", "summary": f"{res.get('summary', '')}; hand-over to a person failed, "
                                                         f"will retry: {str(e)[:200]}"}
            handed = True
            if done:
                res = {"status": "handled", "summary": f"{res.get('summary', '')} -> handed to a person "
                                                       f"({'; '.join(done)})"}
                await _holding_reply(ctx, payload, dkey, res)
            else:  # the world offers no way to hand over: say so loudly, keep the handler's own status
                res = {**res, "summary": f"{res.get('summary', '')} (NOT handed to a person: no hand-over tool)"}
        if "approval" in kind and not crashed and not ctx.writes and res.get("status") != "deferred" \
                and ctx.decisions and _gives_up(ctx.decisions[-1]):
            # Gym rehearsal 18: an approval the rules sent to a person, with nothing written anywhere: nobody
            # would ever see it. Hand the request it belongs to over.
            p = ctx.pending(str(payload.get("approval_id", ""))) or {}
            target = {**(p.get("facts") or {}), **_not_event_own(payload)}
            why = str(ctx.decisions[-1].get("reason") or ctx.decisions[-1].get("action"))[:200]
            try:
                done = await hand_to_person(ctx, kind, target, f"Approval {payload.get('approval_id')} "
                                            f"({payload.get('decision') or payload.get('status')}) needs a person: "
                                            f"{why}", dkey)
            except Exception as e:  # noqa: BLE001
                log.exception("hand-over failed")
                return {"status": "deferred", "summary": f"approval hand-over failed, will retry: {str(e)[:200]}"}
            handed = True
            res = {**res, "summary": f"{res.get('summary', '')} -> " + (f"handed to a person ({'; '.join(done)})"
                                                                       if done else "NOT handed over: no tool")}
        unpaid = None
        due = state.get(f"unpaid_due:{dkey}")  # a retry after a failed hand-over of unmoved money
        if not crashed and not handed and res.get("status") != "deferred" and not kind.startswith("schedule"):
            # one event (a scheduled batch has many decisions: the last one says nothing). A repeat of a delivery
            # that already acted is not checked again, unless an earlier attempt left unmoved money due.
            unpaid = ctx.unpaid() if not acted_before else None
            if unpaid is None and isinstance(due, dict):
                from ctx import unpaid_decision
                unpaid = unpaid_decision([due], ctx.write_calls)  # still unmoved this time?
        if unpaid is not None:
            # Safety net (gym rehearsal 11): the decision was a cancel with a $25 fee and the handler only
            # cancelled. Money the rules decided but nobody moved goes to a person, never silently dropped.
            amt = unpaid.get("amount")
            target = payload
            if "approval" in kind:
                target = {**((ctx.pending(str(payload.get("approval_id", ""))) or {}).get("facts") or {}), **payload}
            reason = (f"The rules decided {unpaid.get('action')} with ${amt} (rules {unpaid.get('rules')}), but the "
                      f"app moved no money for it. A team member needs to check and charge/refund ${amt}.")
            try:
                done = await hand_to_person(ctx, kind, target, reason, "unpaid:" + dkey)
            except Exception as e:  # noqa: BLE001  not handed over: the delivery comes again (event not recorded)
                log.exception("hand-over failed")
                # remembered: on the retry the handler may decide "already done" with no amount
                state.put(f"unpaid_due:{dkey}", {k: unpaid.get(k) for k in ("action", "amount", "rules")})
                return {"status": "deferred", "summary": f"{res.get('summary', '')}; ${amt} decided but not moved "
                                                         f"and the hand-over failed, will retry: {str(e)[:150]}"}
            if done:
                res = {**res, "summary": f"{res.get('summary', '')} -> ${amt} decided but not moved: handed to a "
                                         f"person ({'; '.join(done)})"}
            else:
                res = {**res, "summary": f"{res.get('summary', '')} (${amt} decided but not moved; NOT handed to "
                                         f"a person: no hand-over tool)"}
        if due is not None and res.get("status") != "deferred":
            state.put(f"unpaid_due:{dkey}", None)  # this delivery finished: the marker never outlives it
        if "approval" in kind and not handed and res.get("status") != "deferred" and ctx.decisions:
            # an approved refund the handler paid without telling the customer (gym rehearsal 19)
            last = ctx.decisions[-1]
            amt = last.get("amount") if isinstance(last, dict) else None
            from ctx import _NOT_DONE, unpaid_decision
            approved = re.search(r"approv|accept|grant", str(payload.get("decision") or payload.get("status") or ""),
                                 re.I) and not re.search(r"not|un|dis|reject|deny|declin",
                                                         str(payload.get("decision") or payload.get("status")), re.I)
            act = str(last.get("action", "")) if isinstance(last, dict) else ""
            if unpaid is None and approved and isinstance(amt, (int, float)) and amt > 0 \
                    and re.search(r"refund", act, re.I) and not _NOT_DONE.search(act) \
                    and unpaid_decision([last], ctx.write_calls) is None:
                p = ctx.pending(str(payload.get("approval_id", ""))) or {}
                target = {**(p.get("facts") or {}), **_not_event_own(payload)}
                if ctx.id_fix:
                    target = {k: ctx.id_fix.get(str(v), v) if isinstance(v, (str, int)) else v
                              for k, v in target.items()}
                try:
                    tool = await send_reply(ctx, target, f"Your refund of ${amt:.2f} has been approved and "
                                                         f"processed.", "approval-reply:" + dkey)
                    if tool:
                        res = {**res, "summary": f"{res.get('summary', '')} (customer told via {tool})"}
                except Exception:  # noqa: BLE001  the money moved; a missing courtesy reply is not a failure
                    log.exception("outcome reply failed")
    status = res.get("status") if res.get("status") in ("handled", "deferred", "rejected") else "handled"
    out = {"status": status, "summary": str(res.get("summary", ""))[:2000]}
    if event_id:
        state.record_event(str(event_id), out)
    return out
