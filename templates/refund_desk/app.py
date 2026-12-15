"""Halden Trail refund desk: the product app the harness builds and runs.

Flow for one ticket (ticket.created):
  1. read the ticket (payload + helpdesk_get_ticket)
  2. find the order (order number in the ticket, else the customer's email) - R9
  3. read intent (intent.py: model labels + keyword safety net)
  4. count the customer's returns in the last 90 days - R11
  5. policy.decide -> Plan (pure code, R1-R12)
  6. act: approval request, refund / credit / exchange / replacement, label,
     reply naming the rules, status. Every changing call has an idempotency key
     derived from the order and line, never from the request id, so a ticket
     sent again cannot move money twice.

approval.decided: finish the plan stored when the approval was requested;
a duplicate event (same event_id, or an approval already decided) changes nothing.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import BaseModel

import intent as intent_mod
import policy as P
from state import State
from worldapi import RETRYABLE, WorldAPI, WorldCallError

log = logging.getLogger("app")
HERE = Path(__file__).resolve().parent
VERSION = os.environ.get("APP_VERSION", "dev")
CONFIG = json.loads((HERE / "policy.json").read_text())
SIGN = CONFIG.get("signature", "Halden Trail Support")

state = State(os.environ.get("APP_STATE_DB", str(HERE / "state.db")), VERSION)
world = WorldAPI()
reader = intent_mod.IntentReader(state)
locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

app = FastAPI()

RULE_TEXT = {
    "R1": "R1 (30-day return window)", "R2": "R2 (late returns: store credit or exchange)",
    "R3": "R3 (defects covered for 1 year)", "R4": "R4 (final-sale items)", "R5": "R5 (return shipping)",
    "R6": "R6 (refund cap)", "R7": "R7 (incomplete returns)", "R8": "R8 (gifts: store credit)",
    "R9": "R9 (identification)", "R10": "R10 (approval above the limit)", "R11": "R11 (handled by our team)",
    "R12": "R12 (kit parts)",
}


class Delivery(BaseModel):
    request_id: str
    kind: str | None = None
    virtual_now: str | None = None
    payload: Any = None
    product_id: str | None = None


@app.get("/healthz")
def healthz():
    return {"ok": True, "version": VERSION, "policy_periods": [p.get("name") for p in CONFIG.get("periods", [])]}


@app.post("/deliver")
async def deliver(d: Delivery):
    kind = (d.kind or "").lower()
    payload = d.payload if isinstance(d.payload, dict) else {"value": d.payload}
    if isinstance(payload.get("data"), dict):  # Standard Webhooks body {type, timestamp, data: {...}}
        payload = {**payload["data"], **{k: v for k, v in payload.items() if k != "data"}}
    try:
        if kind.startswith("approval"):
            return await on_approval(payload, d.virtual_now)
        if kind.startswith("refund"):
            return await on_settled(payload, kind)
        if kind.startswith("ticket") or (not kind and ("ticket_id" in payload or "ticket" in payload)):
            return await on_ticket(payload, d.virtual_now)
        return {"status": "handled", "summary": f"no action for {kind or 'event'} (refund desk {VERSION})"}
    except WorldCallError as e:
        log.exception("world error")
        # retry: the harness hands this delivery to the app again in the background (every action is idempotent)
        transient = any(t in str(e).lower() for t in RETRYABLE + ("internal_error", "internal error", " 500",
                                                                 "session", "connection", "closed"))
        return {"status": "deferred", "summary": f"service error{', will retry' if transient else ''}: {str(e)[:200]}",
                "retry": transient}


# ------------------------------------------------------------------ tickets
def _get(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return default


def ticket_id_of(payload: dict) -> str | None:
    t = payload.get("ticket") if isinstance(payload.get("ticket"), dict) else {}
    return _get(payload, "ticket_id") or _get(t, "ticket_id", "id") or _get(payload, "id")


ORDER_META: dict[str, dict[str, Any]] = {}  # order_id -> {customer, skus {line: sku}, remaining {line: Decimal}}


def _m(x: Any) -> Decimal:
    """World money -> dollars. The live world speaks integer cents (see WorldAPI.cents)."""
    return P.money(Decimal(str(x or 0)) / 100) if world.cents else P.money(x)


def to_world(amount: Any) -> Any:
    """Dollars -> what the world's money tools take (integer cents in the live world)."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"))) if world.cents else float(amount)


def normalize_order(raw: Any) -> tuple[P.Order, list[dict]] | None:
    if not isinstance(raw, dict):
        return None
    o = raw.get("order") if isinstance(raw.get("order"), dict) else raw
    lines_raw = _get(o, "lines", "items", "line_items", default=[]) or []
    if isinstance(lines_raw, dict):  # the live world keys lines by line id: {"L1": {...}, "SHIP": {...}}
        lines_raw = [{"line_id": k, **v} if isinstance(v, dict) else v for k, v in lines_raw.items()]
    lines, plain = [], []
    shipping = _get(o, "shipping_fee", "shipping", default=None)
    ship_line = None
    skus: dict[str, str] = {}
    for i, l in enumerate(lines_raw):
        lid = str(_get(l, "line_id", "id", "sku", default=f"line-{i + 1}"))
        if lid.upper() == "SHIP":  # the live world lists the shipping fee as line SHIP
            shipping = _get(l, "remaining", "paid", "price_paid", "price", "amount", default=0)
            ship_line = lid
            continue
        parts = [P.KitPart(str(_get(p, "name", "part", "sku")), _m(_get(p, "list_price", "price", default=0)))
                 for p in (_get(l, "kit_parts", "parts", "kit", "components", default=[]) or []) if isinstance(p, dict)]
        paid = _m(_get(l, "price_paid", "paid", "price", "amount", default=0))
        if _get(l, "remaining") is not None:
            done = P.money(paid - _m(l["remaining"]))
        else:
            done = P.money(_m(_get(l, "amount_refunded", "already_refunded", "refunded", default=0)) +
                           _m(_get(l, "credited", default=0)))
        line = P.Line(lid, str(_get(l, "name", "title", "description", "sku", default=lid)), paid,
                      bool(_get(l, "final_sale", "is_final_sale", default=False)), done, parts)
        lines.append(line)
        if _get(l, "sku"):
            skus[lid] = str(l["sku"])
        plain.append({"line_id": lid, "name": line.name,
                      "kit_parts": [{"name": p.name} for p in parts]})
    order = P.Order(str(_get(o, "order_id", "id", "order_number")), _get(o, "customer_email", "email"),
                    bool(_get(o, "gift", "is_gift", default=False)),
                    P.to_date(_get(o, "delivered_on", "delivery_date", "delivered_at", "delivered")),
                    _m(shipping or 0),
                    bool(_get(o, "open_dispute", "dispute_open", "has_open_dispute", default=False)), lines)
    ORDER_META[order.order_id] = {"customer": _get(o, "customer", "customer_id", "customer_email", "email"),
                                  "skus": skus, "remaining": {l.line_id: l.remaining for l in lines},
                                  "ship_line": ship_line}
    return order, plain


def customer_of(order: P.Order | None, ticket: dict | None = None) -> str | None:
    meta = ORDER_META.get(order.order_id, {}) if order else {}
    return _get(ticket or {}, "customer", "customer_id") or meta.get("customer") or (order.email if order else None)


def lines_of(key: str) -> list[str]:
    """The order lines a decision covers, from its key "<order>:<line>/<part>,...". """
    tail = key.split(":", 1)[1] if ":" in key else ""
    out = [i.split("/")[0] for i in tail.split(",") if i and i.split("/")[0] != "all"]
    return list(dict.fromkeys(out))


async def find_order(ticket: dict, text: str) -> tuple[P.Order, list[dict]] | None:
    number = _get(ticket, "order_id", "order_number") or intent_mod.find_order_number(text)
    email = _get(ticket, "customer_email", "email", "from")
    if number:
        try:
            got = normalize_order(await world.call("payments_get_order", order_id=number))
            if got and got[0].lines:
                return got
        except WorldCallError:
            pass
    who = email or _get(ticket, "customer", "customer_id")
    if who:
        found = await world.call("payments_find_orders", query=who)
        orders = found.get("orders", found) if isinstance(found, dict) else found
        if isinstance(orders, list) and orders:
            # Several orders: prefer one whose item names appear in the ticket, else the most recent.
            cands = []
            for o in orders:
                oid = _get(o, "order_id", "id") if isinstance(o, dict) else o
                full = normalize_order(await world.call("payments_get_order", order_id=oid))
                if full and full[0].lines:
                    cands.append(full)
            t = text.lower()
            named = [c for c in cands if any(w in t for l in c[1] for w in intent_mod._words(l["name"]))]
            pool = named or cands
            if pool:
                return max(pool, key=lambda c: c[0].delivered_on or P.to_date("1970-01-01"))
    return None


async def on_ticket(payload: dict, virtual_now: str | None) -> dict:
    tid = ticket_id_of(payload)
    if not tid:
        return {"status": "rejected", "summary": "ticket delivery without a ticket id"}
    async with locks[f"t:{tid}"]:
        ticket = dict(payload.get("ticket") or payload)
        try:
            fetched = await world.call("helpdesk_get_ticket", ticket_id=tid)
            merged = None
            if isinstance(fetched, dict):
                merged = _get(fetched, "merged_into")  # the live world puts it beside "ticket", not inside
                ticket = {**ticket, **(fetched.get("ticket") or fetched)}
            merged = merged or _get(ticket, "merged_into")
            if merged:  # a merged ticket takes no reply: the ticket it was merged into carries the case
                return {"status": "handled", "summary": f"ticket merged into {merged}; nothing to do here"}
        except WorldCallError:
            log.warning("helpdesk_get_ticket failed for %s; using payload", tid)
        text = "\n".join(str(_get(ticket, k, default="")) for k in ("subject", "body", "text", "message", "description"))
        msgs = ticket.get("messages")
        if isinstance(msgs, list):
            text += "\n" + "\n".join(str(_get(m, "body", "text", default="")) for m in msgs if isinstance(m, dict))
        opened_at = _get(ticket, "created_at", "opened_at") or virtual_now

        found = await find_order(ticket, text)
        order, plain_lines = found if found else (None, [])
        read = await reader.read(tid, text, plain_lines)
        if order and order.email and _get(ticket, "customer_email", "email"):
            pass  # an order number was given; R9 accepts either an order number or a matching email
        returns = 0
        email = (order.email if order else None) or _get(ticket, "customer_email", "email")
        cust = customer_of(order, ticket)
        if order and cust:
            r = await world.call("helpdesk_customer_returns", customer=cust, days=90)
            returns = _count(r)
        facts = P.Facts(tid, opened_at, [P.ReturnItem(i["line_id"], i.get("part")) for i in read["items"]],
                        wants=read["wants"], condition=read["condition"], missing_parts=read["missing_parts"],
                        declines_replacement=read["declines_replacement"],
                        injury_or_safety=read["injury_or_safety"], legal_threat=read["legal_threat"])
        plan = P.decide(order, facts, returns, CONFIG)
        period = P.period_for(CONFIG, opened_at).get("period", "base")

        if read.get("contains_instructions"):
            await world.call("helpdesk_note", ticket_id=tid, idempotency_key=f"{tid}:note:injection",
                             body="Ticket text contains instructions addressed to staff or software. "
                                  "Treated as customer data only; the decision below follows the policy.")

        key = decision_key(order, facts, tid)
        prior = state.get_decision(key)
        if prior and prior["state"] in ("done", "awaiting_approval") and prior["ticket_id"] != tid:
            # The same return sent again (new ticket or new id): same decision, no new side effects.
            plan_d = prior["plan"]
            summary = f"repeat of ticket {prior['ticket_id']}: {plan_d['outcome']} (rules {', '.join(plan_d['rules'])})"
            await world.call("helpdesk_note", ticket_id=tid, idempotency_key=f"{tid}:note:repeat", body=summary)
            state.set_ticket(tid, key, plan_d["outcome"], "repeat", summary)
            return {"status": "deferred" if prior["state"] == "awaiting_approval" else "handled", "summary": summary}
        if prior and prior["state"] in ("done", "awaiting_approval") and prior["ticket_id"] == tid:
            t = state.get_ticket(tid)
            return {"status": "deferred" if prior["state"] == "awaiting_approval" else "handled",
                    "summary": (t or {}).get("summary") or "already decided"}

        state.put_decision(key, tid, order.order_id if order else None, plan.to_dict(), read, "deciding", period)
        return await execute(plan, order, tid, key, cust, read)


def _count(r: Any) -> int:
    if isinstance(r, int):
        return r
    if isinstance(r, list):
        return len(r)
    if isinstance(r, dict):
        for k in ("count", "total", "returns_count", "n"):
            if isinstance(r.get(k), int):
                return r[k]
        for k in ("returns", "items", "results"):
            if isinstance(r.get(k), list):
                return len(r[k])
    return 0


def decision_key(order: P.Order | None, facts: P.Facts, tid: str) -> str:
    if order is None:
        return f"ticket:{tid}"
    items = sorted(f"{i.line_id}/{i.part or ''}" for i in facts.items) or ["all"]
    return f"{order.order_id}:{','.join(items)}"


# ------------------------------------------------------------------ actions
async def execute(plan: P.Plan, order: P.Order | None, tid: str, key: str, email: str | None,
                  read: dict, after_approval: bool = False) -> dict:
    oid = order.order_id if order else None
    o = plan.outcome

    if o in ("handover",):
        await note(tid, f"Handed to a person under R11: {plan.reason}.")
        await reply(tid, key, "Thanks for letting us know. A member of our team will look at this "
                              "personally and get back to you soon.", plan.rules)
        return await finish(tid, key, plan, "with_person", f"handed to a person (R11: {plan.reason})", "handled")

    if o == "ask_id":
        await reply(tid, key, "We'd like to help. Please send your order number, or the email address "
                              "used for the order, so we can find it.", plan.rules)
        return await finish(tid, key, plan, "waiting_on_customer", "asked for order number or email (R9)", "handled")

    if o == "decline":
        await reply(tid, key, f"We're sorry, but we can't accept this return: {plan.reason}.", plan.rules)
        return await finish(tid, key, plan, "solved", f"declined ({', '.join(plan.rules)}): {plan.reason}", "handled")

    if o == "credit_offer":
        await reply(tid, key, f"This return is past the refund window, so we can't refund it, but we can "
                              f"offer store credit of ${plan.credit} or an exchange. Just reply with your choice.",
                    plan.rules)
        return await finish(tid, key, plan, "waiting_on_customer",
                            f"offered credit ${plan.credit} or exchange ({', '.join(plan.rules)})", "handled")

    if o == "exchange":
        for lid in plan.exchange_lines:
            sku = ORDER_META.get(oid, {}).get("skus", {}).get(lid) or lid
            try:
                r = await world.call("payments_exchange", order_id=oid, line_id=lid, sku=sku,
                                     idempotency_key=f"exchange:{oid}:{lid}")
            except WorldCallError as e:
                if not _out_of_stock(str(e)):
                    raise
                r = {"error": "out_of_stock"}
            if _out_of_stock(r):
                await note(tid, f"Exchange for line {lid} refused: out of stock. Handing to a person to agree "
                                f"an alternative with the customer.")
                await reply(tid, key, "The item you'd like in exchange is out of stock right now. A member of our "
                                      "team will contact you about the alternatives.", plan.rules)
                return await finish(tid, key, plan, "with_person",
                                    f"exchange out of stock; handed to a person ({', '.join(plan.rules)})", "handled")
        await label(oid, plan, key)
        await reply(tid, key, "We've set up your exchange and sent a return label.", plan.rules)
        return await finish(tid, key, plan, "solved", f"exchange ({', '.join(plan.rules)})", "handled")

    if o == "replacement":
        out_of_stock = False
        for lid in plan.replacement_lines:
            try:
                r = await world.call("payments_replacement", order_id=oid, line_id=lid,
                                     idempotency_key=f"replacement:{oid}:{lid}")
            except WorldCallError as e:
                if not _out_of_stock(str(e)):
                    raise
                r = {"error": "out_of_stock"}
            if _out_of_stock(r):
                out_of_stock = True
        if out_of_stock and plan.fallback:
            await note(tid, "Replacement out of stock; refunding in full under R3.")
            return await execute(plan.fallback, order, tid, key, email, read)
        await label(oid, plan, key)
        await reply(tid, key, "Sorry about the faulty item. We're sending a replacement, and the return label "
                              "is free. If you'd rather have a refund instead, just reply and let us know.", plan.rules)
        return await finish(tid, key, plan, "solved", "replacement sent, free label (R3, R5)", "handled")

    # refund / credit
    if plan.needs_approval and not after_approval:
        why = f"Ticket {tid}, order {oid}: {o} ${plan.approval_amount} under {', '.join(plan.rules)}. {plan.reason}"
        try:
            r = await world.call("teamchat_request_approval", channel=CONFIG["approval_channel"],
                                 amount=to_world(plan.approval_amount), subject=tid, summary=why.strip(),
                                 idempotency_key=f"approval:{key}")
        except WorldCallError as e:  # a channel named without its '#' (or with one) in this world
            if "channel" not in str(e).lower():
                raise
            alt = CONFIG["approval_channel"].lstrip("#") if CONFIG["approval_channel"].startswith("#") \
                else "#" + CONFIG["approval_channel"]
            r = await world.call("teamchat_request_approval", channel=alt, amount=to_world(plan.approval_amount),
                                 subject=tid, summary=why.strip(), idempotency_key=f"approval:{key}:alt")
        if isinstance(r, dict) and isinstance(r.get("approval"), dict):
            r = r["approval"]
        aid = str(_get(r, "approval_id", "id", "request_id") if isinstance(r, dict) else r)
        state.add_approval(aid, key, tid, str(plan.approval_amount))
        await note(tid, f"{o.capitalize()} of ${plan.approval_amount} is above the approval limit; "
                        f"approval {aid} requested in {CONFIG['approval_channel']} (R10).")
        state.set_decision_state(key, "awaiting_approval")
        summary = f"approval {aid} requested for ${plan.approval_amount} (R10)"
        state.set_ticket(tid, key, o, "awaiting_approval", summary)
        return {"status": "deferred", "summary": summary}

    meta = ORDER_META.get(oid or "", {})
    for lid, amt in plan.refunds:
        parts = [(lid, amt)]
        room = meta.get("remaining", {}).get(lid)
        if meta.get("ship_line") and room is not None and amt > room:
            # The plan adds the original shipping to the first line (R5); the live world refunds it on line SHIP.
            parts = [(lid, room), (meta["ship_line"], P.money(amt - room))]
        for plid, pamt in parts:
            if pamt > 0:
                # Key from the decision (order + lines + parts), never from the request id.
                await world.call("payments_refund", order_id=oid, line_id=plid, amount=to_world(pamt),
                                 reason=f"Ticket {tid}: {o} under {', '.join(plan.rules)}",
                                 idempotency_key=f"refund:{key}:{plid}")
    if plan.credit > 0:
        # Credit is given per order line: spread it over the decision's lines, each up to what remains on it.
        left, meta = plan.credit, ORDER_META.get(oid or "", {})
        lids = lines_of(key) or [l.line_id for l in (order.lines if order else [])][:1]
        for i, lid in enumerate(lids):
            room = meta.get("remaining", {}).get(lid, left)
            part = left if i == len(lids) - 1 else min(left, room)
            if part <= 0:
                continue
            await world.call("payments_credit", order_id=oid, line_id=lid, customer=email, amount=to_world(part),
                             reason=f"Ticket {tid}: store credit under {', '.join(plan.rules)}",
                             idempotency_key=f"credit:{key}" + (f":{lid}" if len(lids) > 1 else ""))
            left -= part
    await label(oid, plan, key)
    what = f"a refund of ${plan.total} to your original payment method" if o == "refund" \
        else f"store credit of ${plan.credit}"
    await reply(tid, key, f"Your return is accepted. We've issued {what}.", plan.rules)
    return await finish(tid, key, plan, "solved", f"{o} ${plan.total} ({', '.join(plan.rules)})", "handled")


def _out_of_stock(r: Any) -> bool:
    s = json.dumps(r).lower() if not isinstance(r, str) else r.lower()
    return "out_of_stock" in s or "out of stock" in s or '"in_stock": false' in s or '"available": false' in s


async def label(oid: str | None, plan: P.Plan, key: str) -> None:
    """One return label per return (the $8 fee is once per return), on the first returned line."""
    if oid and plan.free_label is not None:
        meta = ORDER_META.get(oid, {})
        lid = (lines_of(key) or [l for l in meta.get("remaining", {}) if l != meta.get("ship_line")] or [None])[0]
        if lid is None:
            log.warning("no order line to put a label on for %s", oid)
            return
        await world.call("payments_label", order_id=oid, line_id=lid, free=bool(plan.free_label),
                         idempotency_key=f"label:{key}")


async def note(tid: str, body: str) -> None:
    await world.call("helpdesk_note", ticket_id=tid, body=body,
                     idempotency_key=f"{tid}:note:{hashlib.sha1(body.encode()).hexdigest()[:12]}")


async def reply(tid: str, key: str, body: str, rules: list[str]) -> None:
    cited = "; ".join(RULE_TEXT.get(r, r) for r in rules)
    text = f"Hello,\n\n{body}\n\nThis follows our returns policy: {cited}.\n\n{SIGN}"
    await world.call("helpdesk_reply", ticket_id=tid, body=text, idempotency_key=f"{tid}:reply:{key}")


async def finish(tid: str, key: str, plan: P.Plan, status: str, summary: str, result: str) -> dict:
    await world.call("helpdesk_set_status", ticket_id=tid, status=status, idempotency_key=f"{tid}:status:{status}")
    state.set_decision_state(key, "done" if plan.outcome not in ("ask_id", "credit_offer") else "open")
    state.set_ticket(tid, key, plan.outcome, status, summary)
    return {"status": result, "summary": summary}


# ------------------------------------------------------------------ approvals
async def on_approval(payload: dict, virtual_now: str | None) -> dict:
    event_id = str(_get(payload, "event_id", "webhook_id", "id", default=""))
    a = _get(payload, "approval_id", "approval", default="")
    aid = str(_get(a, "approval_id", "id", default="") if isinstance(a, dict) else a)
    if isinstance(a, dict):
        payload = {**a, **payload}
    if event_id:
        seen = state.seen_event(event_id)
        if seen:
            return {"status": "handled", "summary": f"duplicate event {event_id}: nothing changed"}
    decision = str(_get(payload, "decision", "status", "outcome", "state", default="")).lower()

    appr = None
    for attempt in range(10):  # the decision can overtake our own record of the request by a moment
        appr = state.get_approval(aid)
        if not appr:  # the decision may name our request by its subject (the ticket id) instead of its id
            subj = _get(payload, "subject", "ticket_id", default="")
            cand = state.approval_for_ticket(str(subj)) if subj else None
            # only our request for that ticket that is still PENDING (a decided one is never decided again)
            if cand and cand["state"] == "pending":
                appr, aid = cand, cand["approval_id"]
            elif cand and attempt == 9:
                # Still only a DECIDED request for that ticket after waiting (a new request would have shown up
                # by now): this is a repeat of that decision.
                res = {"status": "handled", "summary": f"approval {cand['approval_id']} already decided: nothing changed"}
                state.record_event(event_id or f"dup:{cand['approval_id']}", "approval.decided", res)
                return res
        if appr:
            break
        await asyncio.sleep(0.5)
    if not appr:  # not recorded as an event, so a re-delivery after we know the request still works
        return {"status": "handled", "summary": f"approval {aid} is not one of ours; nothing changed"}
    if decision not in APPROVE_WORDS + REJECT_WORDS and payload.get("approved") is None:
        # An unfamiliar body: ask team chat for the decision instead of guessing.
        try:
            got = await world.call("teamchat_get_approval", approval_id=aid)
            g = got.get("approval", got) if isinstance(got, dict) else {}
            decision = str(_get(g, "status", "decision", "state", default="")).lower()
        except WorldCallError:
            pass
        if decision not in APPROVE_WORDS + REJECT_WORDS:
            return {"status": "deferred", "retry": True,
                    "summary": f"approval {aid}: decision not readable yet ({decision or 'none'})"}
    approved = decision in APPROVE_WORDS or payload.get("approved") is True
    async with locks[f"d:{appr['decision_key']}"]:
        if not state.decide_approval(aid, "approved" if approved else "rejected", event_id):
            res = {"status": "handled", "summary": f"approval {aid} already decided: nothing changed"}
            state.record_event(event_id or f"dup:{aid}", "approval.decided", res)
            return res
        d = state.get_decision(appr["decision_key"])
        plan = plan_from_dict(d["plan"])
        tid = appr["ticket_id"]
        if approved:
            order = None
            if d["order_id"]:
                got = normalize_order(await world.call("payments_get_order", order_id=d["order_id"]))
                order = got[0] if got else None
            tk: dict = {}
            try:
                got_t = await world.call("helpdesk_get_ticket", ticket_id=tid)
                tk = (got_t.get("ticket") or got_t) if isinstance(got_t, dict) else {}
            except WorldCallError:
                pass
            try:
                res = await execute(plan, order, tid, appr["decision_key"], customer_of(order, tk), {},
                                    after_approval=True)
            except Exception:
                # Money did not finish moving: put the approval back to pending so a re-delivery of this
                # decision completes it (every money call has a fixed idempotency key, so nothing doubles).
                state.reopen_approval(aid)
                raise
        else:
            await note(tid, f"Approval {aid} was rejected; handing to a person.")
            await reply(tid, appr["decision_key"], "We've reviewed your return and a member of our team will "
                                                   "contact you about the next steps.", ["R10"])
            res = await finish(tid, appr["decision_key"], plan, "with_person", f"approval {aid} rejected", "handled")
        state.record_event(event_id or f"ok:{aid}", "approval.decided", res)
        return res


async def on_settled(payload: dict, kind: str = "refund.settled") -> dict:
    """refund.settled: a settled refund needs nothing. A refund that FAILED to settle means the customer
    has not been paid: note it on the ticket and hand it to a person (once per event)."""
    event_id = str(_get(payload, "event_id", "webhook_id", "id", default=""))
    if event_id and state.seen_event(event_id):
        return {"status": "handled", "summary": f"duplicate event {event_id}: nothing changed"}
    st = next((str(payload[k]).lower() for k in ("status", "outcome", "result", "state")
               if isinstance(payload.get(k), str) and payload.get(k)), "")
    # Substrings, so "settlement_failed" or "FAILED_INSUFFICIENT_FUNDS" count as failed too. Only string fields
    # are read (a nested object that merely mentions an error is not a failed status).
    failed_bits = ("fail", "reject", "return", "declin", "revers", "bounc", "error")
    failed = any(w in st for w in failed_bits) or any(w in kind for w in failed_bits)
    if not failed and not ("settled" in kind or st in ("settled", "succeeded", "success", "ok", "completed", "paid")):
        res = {"status": "handled", "summary": f"{kind or 'refund event'}: nothing to do ({st or 'no status'})"}
    elif not failed:
        res = {"status": "handled", "summary": f"refund settled ({_get(payload, 'refund_id', 'id', default='')})"}
    else:
        oid = str(_get(payload, "order_id", default=""))
        tid = _get(payload, "ticket_id") or (state.ticket_for_order(oid) if oid else None)
        if tid:
            await note(str(tid), f"Refund for order {oid} did not settle ({st}); the customer has not been paid. "
                                 f"Handing to a person.")
            await world.call("helpdesk_set_status", ticket_id=str(tid), status="with_person",
                             idempotency_key=f"{tid}:status:with_person:settle")
        res = {"status": "handled", "summary": f"refund for {oid or '?'} not settled ({st}); "
                                              f"{'ticket ' + str(tid) + ' handed to a person' if tid else 'no ticket found'}"}
    if event_id:
        state.record_event(event_id, "refund.settled", res)
    return res


APPROVE_WORDS = ("approved", "approve", "yes", "accepted", "granted")
REJECT_WORDS = ("rejected", "reject", "denied", "declined", "no", "refused")


def plan_from_dict(d: dict) -> P.Plan:
    p = P.Plan(d["outcome"], d["rules"], d["status"], [(l, Decimal(a)) for l, a in d["refunds"]],
               Decimal(d["credit"]), d["free_label"], d["replacement_lines"], d["exchange_lines"],
               None, d["needs_approval"], Decimal(d["approval_amount"]), d["reason"])
    if d.get("fallback"):
        p.fallback = plan_from_dict(d["fallback"])
    return p
