"""Rehearsal world for an UNKNOWN client (not Halden): Brightwater Gym's membership desk.

Invented by us to rehearse the Friday build loop with a real model; the harness has no
template for it. One rule is only told when asked the open question (students pay no
cancellation fee), like the Friday scenario's hidden requirements.
"""
from __future__ import annotations

import functools
import os
import re
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

mcp = FastMCP("fake-gym", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

PEOPLE = {
    "nadia": ("Nadia Okafor", "owner and head of operations",
              "Success is members getting a correct answer the same day without staff. Injuries on our premises, "
              "harassment complaints and legal threats always go to a person.",
              "Oh, one thing nobody writes down: students with a valid student membership pay no cancellation fee. "
              "The flag is on their member record."),
    "leo": ("Leo Brandt", "finance lead",
            "Any single refund above $100 needs approval in #billing-approvals; exactly $100 does not. We only "
            "refund part of a month when the gym was closed: monthly fee x closed days / 30, rounded to the cent. "
            "Cancellation within the first 12 months of membership costs a $25 fee.", None),
    "maya": ("Maya Lindqvist", "front desk team lead",
             "Cancellations need 30 days notice: the cancellation takes effect 30 days after the request. Freezes: "
             "at most 3 months per calendar year, $10 per frozen month; a medical freeze with a doctor's note is "
             "free and does not count toward the 3 months. Replies are friendly, short, and signed 'Brightwater Front "
             "Desk'.", None),
    "omar": ("Omar Haddad", "IT",
             "Test mode only. Use idempotency keys on everything that changes billing or memberships. The CRM "
             "sometimes returns 503, retry it. Approval decisions come back as approval.decided and can repeat. "
             "There is also a nightly schedule.freeze_review job; it needs no action unless a freeze has ended.", None),
}

# Larkspur graded run 1: the live world answers service tools as {"ok", "data": {"status", "replayed", "response":
# {"<noun>": record}, "tool"}, "error", "grade"}; this fake answered plain records, so 21 rehearsals never met the
# envelope. FAKE_LIVE_SHAPE=1 (rehearse.py's default) answers in the live shape.
LIVE_SHAPE = os.environ.get("FAKE_LIVE_SHAPE", "") not in ("", "0")
_META = re.compile(r"^(world_|mark_build_complete|report_change_live|test_)")


def service_tool(fn):
    if not LIVE_SHAPE or _META.match(fn.__name__):
        return mcp.tool()(fn)

    @functools.wraps(fn)
    def wrapped(*a, **kw):
        out = fn(*a, **kw)
        if isinstance(out, dict) and "error" in out and len(out) == 1:
            return {"ok": False, "data": None, "error": {"code": "not_found", "message": out["error"]}, "grade": None}
        m = re.search(r"_get_(\w+)$", fn.__name__)
        resp = {m.group(1): out} if m else out
        return {"ok": True, "data": {"status": "ok", "replayed": False, "response": resp, "tool": fn.__name__},
                "error": None, "grade": None}
    return mcp.tool()(wrapped)


W: dict[str, Any] = {"members": {}, "tickets": {}, "keys": {}, "log": [], "factory": [], "approvals": {}}


def _once(key, fn):
    if key in W["keys"]:
        return W["keys"][key]
    out = fn()
    W["keys"][key] = out
    return out


@service_tool
def world_brief() -> dict:
    return {"client_name": "Brightwater Gym",
            "request_text": "We want software that handles membership requests (cancellations, freezes, refunds for "
                            "closures) from our help desk, following our rules, and passes the odd ones to staff.",
            "people": [{"person_id": k, "name": v[0], "role": v[1]} for k, v in PEOPLE.items()]}


@service_tool
def world_ask(person_id: str, question: str) -> dict:
    W["factory"].append({"tool": "world_ask", "person_id": person_id, "question": question})
    p = PEOPLE.get(person_id)
    if not p:
        return {"answer": "I don't know who that is."}
    q = question.lower()
    if p[3] and any(w in q for w in ("anything", "not say", "exception", "wrong", "unstated", "else")):
        return {"answer": p[2] + " " + p[3]}
    return {"answer": p[2]}


@service_tool
def mark_build_complete(order_id: str, release: dict) -> dict:
    W["factory"].append({"tool": "mark_build_complete", "release": release})
    return {"ok": True}


@service_tool
def report_change_live(order_id: str, version: str, commit_sha: str) -> dict:
    W["factory"].append({"tool": "report_change_live", "version": version})
    return {"ok": True}


@service_tool
def helpdesk_get_ticket(ticket_id: str) -> dict:
    return W["tickets"].get(ticket_id, {"error": "not found"})


@service_tool
def helpdesk_reply(ticket_id: str, body: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["reply", ticket_id, body]) or {"ok": True})


@service_tool
def helpdesk_note(ticket_id: str, body: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["note", ticket_id, body]) or {"ok": True})


@service_tool
def helpdesk_set_status(ticket_id: str, status: str, idempotency_key: str) -> dict:
    W["log"].append(["status", ticket_id, status])
    return {"ok": True}


@service_tool
def crm_get_member(member_id: str = "", email: str = "") -> dict:
    """Member record: member_id, email, joined_on, monthly_fee, student, freeze_months_this_year, status."""
    for m in W["members"].values():
        if m["member_id"] == member_id or (email and m["email"] == email):
            return m
    return {"error": "member not found"}


@service_tool
def billing_refund(member_id: str, amount: float, idempotency_key: str, reason: str = "") -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["refund", member_id, amount]) or {"ok": True})


@service_tool
def billing_charge(member_id: str, amount: float, idempotency_key: str, reason: str = "") -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["charge", member_id, amount, reason]) or {"ok": True})


@service_tool
def membership_freeze(member_id: str, months: int, medical: bool, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["freeze", member_id, months, medical]) or {"ok": True})


@service_tool
def membership_cancel(member_id: str, effective_date: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["log"].append(["cancel", member_id, effective_date]) or {"ok": True})


@service_tool
def teamchat_request_approval(channel: str, amount: float, summary: str, idempotency_key: str) -> dict:
    def do():
        aid = f"ap-{len(W['approvals']) + 1}"
        W["approvals"][aid] = {"amount": amount, "summary": summary}
        return {"approval_id": aid}
    return _once(idempotency_key, do)


@service_tool
def test_seed(members: dict, tickets: dict) -> dict:
    W["members"], W["tickets"] = members, tickets
    return {"ok": True}


@service_tool
def test_state() -> dict:
    return {k: v for k, v in W.items() if k != "keys"}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8300")), log_level="warning")
