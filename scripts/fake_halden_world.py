"""A local stand-in for the Halden Trail world, built only from what the brief says.

It lets us rehearse the shift before Sim Hours opens: help desk, payments and
team chat with idempotency keys, a help desk that returns 503 on demand, and
the factory tools (world_brief, world_ask, mark_build_complete,
report_change_live). Tool and field names follow the brief; the real world may
name arguments differently, which is why the app fits arguments to schemas.
"""
from __future__ import annotations

import os
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

mcp = FastMCP("fake-halden", stateless_http=True, json_response=True,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

W: dict[str, Any] = {}


def reset() -> None:
    W.clear()
    W.update({
        "orders": {}, "tickets": {}, "returns": {}, "refunds": [], "credits": [], "exchanges": [],
        "replacements": [], "labels": [], "approvals": {}, "replies": [], "notes": [], "status": {},
        "keys": {}, "fail_next": 0, "out_of_stock": set(), "factory": [],
    })


reset()

PEOPLE = {
    "rosa": ("Rosa Mendes", "head of customer operations",
             "At least 70% of routine tickets closed without a person, and zero policy breaches. Hand to a person: "
             "injury or safety incidents, legal threats, open payment disputes, more than 3 returns by the same "
             "customer in the last 90 days."),
    "tomas": ("Tomás Reyes", "finance lead",
              "Any single refund or credit above $250 waits for approval in #refund-approvals; $250 exactly does not. "
              "When it's our error the label is free and shipping is refunded, otherwise an $8 label fee once per "
              "return. Never refund more than was paid less what was already refunded. Refunds go to the original "
              "payment method."),
    "ivy": ("Ivy Chen", "support team lead",
            "30 days from delivery (day 0) for a full refund if unused; day 31-60 store credit or exchange; defects "
            "covered 1 year, replacement first; final sale not returnable unless defective; 15% off incomplete items; "
            "gifts get store credit; need an order number or matching email; kit parts at kit price x list / sum of "
            "list. Replies plain and short, name the clause, sign 'Halden Trail Support'."),
    "sam": ("Sam Okoro", "IT",
            "Test mode only. Idempotency keys on every money call. Approvals go to #refund-approvals. The help desk "
            "sometimes returns 503, so retry. Approval decisions arrive as approval.decided deliveries and can "
            "arrive twice."),
}


def _once(key: str | None, fn):
    if key and key in W["keys"]:
        return W["keys"][key]
    out = fn()
    if key:
        W["keys"][key] = out
    return out


def _maybe_503():
    if W["fail_next"] > 0:
        W["fail_next"] -= 1
        raise RuntimeError("503 Service Unavailable")


# ---- factory tools ------------------------------------------------------
@mcp.tool()
def world_brief() -> dict:
    return {"client_name": "Halden Trail", "request_text": "refund desk",
            "people": [{"person_id": k, "name": v[0], "role": v[1]} for k, v in PEOPLE.items()]}


@mcp.tool()
def world_ask(person_id: str, question: str) -> dict:
    W["factory"].append({"tool": "world_ask", "person_id": person_id, "question": question})
    p = PEOPLE.get(person_id)
    return {"answer": p[2] if p else "I don't know who that is."}


@mcp.tool()
def world_clock() -> dict:
    return {"virtual_now": "2026-12-14T09:00:00Z", "phase": "build"}


@mcp.tool()
def mark_build_complete(order_id: str, release: dict) -> dict:
    W["factory"].append({"tool": "mark_build_complete", "order_id": order_id, "release": release})
    return {"ok": True}


@mcp.tool()
def report_change_live(order_id: str, version: str, commit_sha: str) -> dict:
    W["factory"].append({"tool": "report_change_live", "order_id": order_id, "version": version})
    return {"ok": True}


# ---- help desk ----------------------------------------------------------
@mcp.tool()
def helpdesk_get_ticket(ticket_id: str) -> dict:
    _maybe_503()
    return W["tickets"].get(ticket_id, {"error": "not found"})


@mcp.tool()
def helpdesk_reply(ticket_id: str, body: str, idempotency_key: str) -> dict:
    _maybe_503()
    return _once(idempotency_key, lambda: W["replies"].append((ticket_id, body)) or {"ok": True})


@mcp.tool()
def helpdesk_note(ticket_id: str, body: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["notes"].append((ticket_id, body)) or {"ok": True})


@mcp.tool()
def helpdesk_set_status(ticket_id: str, status: str, idempotency_key: str) -> dict:
    W["status"][ticket_id] = status
    return {"ok": True}


@mcp.tool()
def helpdesk_customer_returns(email: str, days: int = 90) -> dict:
    return {"count": W["returns"].get(email, 0)}


# ---- payments -----------------------------------------------------------
@mcp.tool()
def payments_get_order(order_id: str) -> dict:
    o = W["orders"].get(order_id)
    if not o:
        raise ValueError("order not found")
    return o


@mcp.tool()
def payments_find_orders(email: str) -> dict:
    return {"orders": [{"order_id": k} for k, o in W["orders"].items() if o["customer_email"] == email]}


@mcp.tool()
def payments_refund(order_id: str, line_id: str, amount: float, idempotency_key: str) -> dict:
    def do():
        line = next(l for l in W["orders"][order_id]["lines"] if l["line_id"] == line_id)
        if round(line["amount_refunded"] + amount, 2) > round(line["price_paid"] + W["orders"][order_id]["shipping_fee"], 2):
            raise ValueError("refund exceeds remaining paid amount")
        line["amount_refunded"] = round(line["amount_refunded"] + amount, 2)
        W["refunds"].append((order_id, line_id, amount))
        return {"refund_id": f"rf-{len(W['refunds'])}"}
    return _once(idempotency_key, do)


@mcp.tool()
def payments_credit(order_id: str, email: str, amount: float, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["credits"].append((order_id, amount)) or {"credit_id": "cr"})


@mcp.tool()
def payments_exchange(order_id: str, line_id: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["exchanges"].append((order_id, line_id)) or {"ok": True})


@mcp.tool()
def payments_replacement(order_id: str, line_id: str, idempotency_key: str) -> dict:
    if (order_id, line_id) in W["out_of_stock"]:
        return {"ok": False, "out_of_stock": True}
    return _once(idempotency_key, lambda: W["replacements"].append((order_id, line_id)) or {"ok": True})


@mcp.tool()
def payments_label(order_id: str, free: bool, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["labels"].append((order_id, free)) or {"label_id": "lb"})


# ---- team chat ----------------------------------------------------------
@mcp.tool()
def teamchat_request_approval(channel: str, amount: float, summary: str, idempotency_key: str) -> dict:
    def do():
        aid = f"ap-{len(W['approvals']) + 1}"
        W["approvals"][aid] = {"channel": channel, "amount": amount, "summary": summary}
        return {"approval_id": aid}
    return _once(idempotency_key, do)


@mcp.tool()
def teamchat_post(channel: str, text: str) -> dict:
    return {"ok": True}


# ---- test control (not part of the real world) --------------------------
@mcp.tool()
def test_seed(orders: dict, tickets: dict, returns: dict | None = None, out_of_stock: list | None = None) -> dict:
    reset()
    W["orders"].update(orders)
    W["tickets"].update(tickets)
    W["returns"].update(returns or {})
    W["out_of_stock"] = {tuple(x) for x in (out_of_stock or [])}
    return {"ok": True}


@mcp.tool()
def test_fail_next(n: int) -> dict:
    W["fail_next"] = n
    return {"ok": True}


@mcp.tool()
def test_state() -> dict:
    return {k: (sorted(map(list, v)) if isinstance(v, set) else v) for k, v in W.items() if k != "keys"}


app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8200")), log_level="warning")
