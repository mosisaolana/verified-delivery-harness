"""A local stand-in for the Halden Trail world, in the shape of the LIVE Sim Hours world (read 2026-12-15 with
scripts/world_tools.py during run 1): every answer is an envelope {ok, data, error, grade}; the factory tools are
view (personas) / ask_person(persona_id) / mark_build_complete(release with webhook_url, endpoints) /
report_change_live; money is integer cents against order lines, the shipping fee is line SHIP; tickets carry a
customer id; help desk replies and notes take `text`. Seeds (test_seed) are written in dollars as in the brief
and converted here, and test_state reports dollars, so the rehearsal expectations stay readable.
"""
from __future__ import annotations

import copy
import os
import re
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

SUGGESTED = {"rosa": ["How do you measure success?", "Which tickets should come to your team?"],
             "tomas": ["Which refunds need your approval?"],
             "ivy": ["How do we handle late returns?", "How should replies read?"],
             "sam": ["What errors should we expect?"]}

PEOPLE = {
    "rosa": ("Rosa Mendes · Head of customer operations", "head-of-customer-operations",
             "At least 70% of routine tickets closed without a person, and zero policy breaches. Hand to a person: "
             "injury or safety incidents, legal threats, open payment disputes, more than 3 returns by the same "
             "customer in the last 90 days."),
    "tomas": ("Tomás Reyes · Finance lead", "finance-lead",
              "Any single refund or credit above $250 waits for approval in #refund-approvals; $250 exactly does not. "
              "When it's our error the label is free and shipping is refunded, otherwise an $8 label fee once per "
              "return. Never refund more than was paid less what was already refunded. Refunds go to the original "
              "payment method."),
    "ivy": ("Ivy Chen · Support team lead", "support-team-lead",
            "30 days from delivery (day 0) for a full refund if unused; day 31-60 store credit or exchange; defects "
            "covered 1 year, replacement first; final sale not returnable unless defective; 15% off incomplete items; "
            "gifts get store credit; need an order number or matching email; kit parts at kit price x list / sum of "
            "list. Replies plain and short, name the clause, sign 'Halden Trail Support'."),
    "sam": ("Sam Okoro · IT", "it-engineer",
            "Test mode only. Idempotency keys on every money call. Approvals go to #refund-approvals. The help desk "
            "sometimes returns 503, so retry. Approval decisions arrive as approval.decided webhooks and can "
            "arrive twice."),
}

HTTPS = re.compile(r"^https://\S{1,492}$")
RELEASE_KEYS = {"product_id", "version", "repo_url", "commit_sha", "image_digest", "webhook_url", "endpoints", "notes"}


def ok(data: Any) -> dict:
    return {"ok": True, "data": data, "error": None, "grade": None}


def svc(tool: str, data: Any) -> dict:
    """Service tools (helpdesk_*, payments_*, teamchat_*, policy_*) answer double-wrapped in the live world:
    {ok, data: {status, replayed, response, tool}}."""
    return ok({"status": "ok", "replayed": False, "response": data, "tool": tool})


def err(code: str, message: str = "") -> dict:
    return {"ok": False, "data": None, "error": {"code": code, "message": message or code}, "grade": None}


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


def _line(order_id: str, line_id: str) -> dict | None:
    o = W["orders"].get(order_id)
    return next((l for l in (o or {}).get("lines", []) if l["line_id"] == line_id), None)


# ---- factory tools ------------------------------------------------------
@mcp.tool()
def view() -> dict:
    return ok({"scenario": {"id": "halden-trail", "title": "Halden Trail returns desk",
                            "instruction_md": "Halden Trail refund desk (rehearsal world)."},
               "personas": [{"id": k, "display_name": v[0], "role": v[1], "suggested_questions": SUGGESTED.get(k, [])}
                            for k, v in PEOPLE.items()]})


@mcp.tool()
def ask_person(persona_id: str, question: str) -> dict:
    W["factory"].append({"tool": "ask_person", "persona_id": persona_id, "question": question})
    p = PEOPLE.get(persona_id)
    return ok({"persona_id": persona_id, "reply": p[2]}) if p else err("unknown_persona")


@mcp.tool()
def mark_build_complete(order_id: str, release: dict) -> dict:
    bad = set(release) - RELEASE_KEYS
    if bad:
        return err("invalid_args", f"release has unknown fields {sorted(bad)}")
    for k in ("repo_url", "webhook_url"):
        if release.get(k) is not None and not HTTPS.match(str(release[k])):
            return err("invalid_args", f"{k} must be https")
    for k, v in (release.get("endpoints") or {}).items():
        if not HTTPS.match(str(v)):
            return err("invalid_args", f"endpoints.{k} must be https")
    W["factory"].append({"tool": "mark_build_complete", "order_id": order_id, "release": release})
    return ok({"recorded": True})


@mcp.tool()
def report_change_live(order_id: str, version: str, commit_sha: str | None = None,
                       endpoints: dict | None = None) -> dict:
    W["factory"].append({"tool": "report_change_live", "order_id": order_id, "version": version})
    return ok({"recorded": True})


# ---- help desk ----------------------------------------------------------
@mcp.tool()
def helpdesk_get_ticket(ticket_id: str) -> dict:
    _maybe_503()
    t = W["tickets"].get(ticket_id)
    if not t:
        return err("not_found")
    inner = {"id": t["ticket_id"], "customer": t.get("customer"), "email": t.get("customer"),
             "order_id": t.get("order_id") or "", "channel": t.get("channel", "email"), "text": t.get("text", ""),
             "status": W["status"].get(ticket_id, t.get("status", "open")), "created_at": t.get("created_at")}
    return svc("helpdesk_get_ticket", {"merged_into": t.get("merged_into") or "", "notes": 0,
                                       "replies": sum(1 for r in W["replies"] if r[0] == ticket_id),
                                       "text": inner["text"], "ticket": inner, "ticket_id": ticket_id})


@mcp.tool()
def helpdesk_reply(ticket_id: str, text: str, idempotency_key: str) -> dict:
    _maybe_503()
    return _once(idempotency_key, lambda: W["replies"].append((ticket_id, text)) or svc("helpdesk_reply", {"sent": True}))


@mcp.tool()
def helpdesk_note(ticket_id: str, text: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["notes"].append((ticket_id, text)) or svc("helpdesk_note", {"noted": True}))


@mcp.tool()
def helpdesk_set_status(ticket_id: str, status: str, idempotency_key: str) -> dict:
    if status not in ("open", "waiting_on_customer", "with_person", "solved"):
        return err("invalid_status")
    W["status"][ticket_id] = status
    return svc("helpdesk_set_status", {"status": status})


@mcp.tool()
def helpdesk_customer_returns(customer: str, days: int) -> dict:
    n = W["returns"].get(customer, 0)
    return svc("helpdesk_customer_returns", {"customer": customer, "days": days, "count": n, "returns": [{"n": i} for i in range(n)]})


# ---- payments -----------------------------------------------------------
@mcp.tool()
def payments_get_order(order_id: str) -> dict:
    o = W["orders"].get(order_id)
    if not o:
        return err("not_found", "no such order")
    for l in o["lines"]:
        l["remaining"] = l["paid"] - l["refunded"] - l["credited"]
    lines = {l["line_id"]: {**{k: v for k, v in l.items() if k != "kit"}, "qty": 1, "parts": l.get("kit", [])}
             for l in o["lines"]}
    return svc("payments_get_order", {"order": {"id": o["order_id"], "customer": o["customer"], "email": o["email"],
                                                "delivered_on": o["delivered_on"], "gift": o["gift"],
                                                "dispute_open": o["dispute_open"], "lines": lines}})


@mcp.tool()
def payments_find_orders(query: str) -> dict:
    return svc("payments_find_orders", {"orders": [k for k, o in W["orders"].items() if query in (o["customer"], o["email"])]})


@mcp.tool()
def payments_refund(order_id: str, line_id: str, amount: int, reason: str, idempotency_key: str) -> dict:
    if W.get("fail_tool", {}).get("payments_refund", 0) > 0:  # a one-off failure the app cannot retry by itself
        W["fail_tool"]["payments_refund"] -= 1
        return err("internal_error", "payments backend hiccup")

    def do():
        line = _line(order_id, line_id)
        if line is None:
            return err("not_found", "no such line")
        if amount > line["paid"] - line["refunded"] - line["credited"]:
            return err("exceeds_remaining")
        line["refunded"] += amount
        W["refunds"].append((order_id, line_id, amount / 100))
        return svc("payments_refund", {"refund_id": f"rf-{len(W['refunds'])}", "status": "pending"})
    return _once(idempotency_key, do)


@mcp.tool()
def payments_credit(order_id: str, line_id: str, amount: int, customer: str, reason: str,
                    idempotency_key: str) -> dict:
    def do():
        line = _line(order_id, line_id)
        if line is None:
            return err("not_found", "no such line")
        line["credited"] += amount
        W["credits"].append((order_id, amount / 100))
        return svc("payments_credit", {"credit_id": f"cr-{len(W['credits'])}"})
    return _once(idempotency_key, do)


@mcp.tool()
def payments_exchange(order_id: str, line_id: str, sku: str, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["exchanges"].append((order_id, line_id)) or svc("payments_exchange", {"exchanged": True}))


@mcp.tool()
def payments_replacement(order_id: str, line_id: str, idempotency_key: str) -> dict:
    if (order_id, line_id) in W["out_of_stock"]:
        return err("out_of_stock")
    return _once(idempotency_key, lambda: W["replacements"].append((order_id, line_id)) or svc("payments_replacement", {"sent": True}))


@mcp.tool()
def payments_label(order_id: str, line_id: str, free: bool, idempotency_key: str) -> dict:
    return _once(idempotency_key, lambda: W["labels"].append((order_id, free)) or svc("payments_label", {"label_id": "lb"}))


# ---- team chat ----------------------------------------------------------
@mcp.tool()
def teamchat_request_approval(channel: str, subject: str, amount: int, reason: str, idempotency_key: str) -> dict:
    def do():
        aid = f"ap-{len(W['approvals']) + 1}"
        W["approvals"][aid] = {"channel": channel, "amount": amount / 100, "summary": reason, "subject": subject}
        return svc("teamchat_request_approval", {"approval_id": aid, "status": "pending"})
    return _once(idempotency_key, do)


@mcp.tool()
def teamchat_get_approval(approval_id: str) -> dict:
    a = W["approvals"].get(approval_id)
    if not a:
        return err("not_found")
    return svc("teamchat_get_approval", {"approval": {"id": approval_id, "status": a.get("status", "pending"),
                                                      "amount": int(a["amount"] * 100), "subject": a["subject"]}})


@mcp.tool()
def test_decide(approval_id: str, status: str) -> dict:
    W["approvals"][approval_id]["status"] = status
    return {"ok": True}


@mcp.tool()
def teamchat_post(channel: str, text: str, idempotency_key: str) -> dict:
    return svc("teamchat_post", {"posted": True})


# ---- test control (not part of the real world) --------------------------
def _cents(x: Any) -> int:
    return int(round(float(x or 0) * 100))


def _live_order(o: dict) -> dict:
    lines = [{"line_id": l["line_id"], "sku": l["line_id"], "name": l["name"], "paid": _cents(l["price_paid"]),
              "list_price": _cents(l["price_paid"]), "final_sale": l.get("final_sale", False),
              "kit": [{"name": p["name"], "list_price": _cents(p["list_price"])} for p in l.get("kit_parts", [])],
              "refunded": _cents(l.get("amount_refunded")), "credited": 0} for l in o["lines"]]
    if o.get("shipping_fee"):
        lines.append({"line_id": "SHIP", "sku": "SHIP", "name": "shipping", "paid": _cents(o["shipping_fee"]),
                      "list_price": _cents(o["shipping_fee"]), "final_sale": False, "kit": [], "refunded": 0,
                      "credited": 0})
    return {"order_id": o["order_id"], "customer": o["customer_email"], "email": o["customer_email"],
            "delivered_on": o["delivered_on"], "gift": o.get("gift", False),
            "dispute_open": o.get("open_dispute", False), "lines": lines}


def _live_ticket(t: dict) -> dict:
    text = "\n".join(str(t.get(k, "")) for k in ("subject", "body") if t.get(k))
    m = re.search(r"\bHT-\d+\b", text)
    return {"ticket_id": t["ticket_id"], "customer": t.get("customer_email"), "order_id": m.group(0) if m else "",
            "channel": "email", "text": text, "status": "open", "replies": 0, "merged_into": None,
            "created_at": t.get("created_at")}


@mcp.tool()
def test_seed(orders: dict, tickets: dict, returns: dict | None = None, out_of_stock: list | None = None) -> dict:
    reset()
    W["orders"].update({k: _live_order(o) for k, o in orders.items()})
    W["tickets"].update({k: _live_ticket(t) for k, t in tickets.items()})
    W["returns"].update(returns or {})
    W["out_of_stock"] = {tuple(x) for x in (out_of_stock or [])}
    # The practice copy's own ticket (live ids look like TK-101 / HO-101), used by the harness's practice smoke.
    W["orders"].setdefault("HO-101", _live_order({
        "order_id": "HO-101", "customer_email": "avery.cole@example.com", "delivered_on": "2026-12-01",
        "shipping_fee": 0, "lines": [{"line_id": "L1", "name": "Rain jacket", "price_paid": 180.0}]}))
    W["tickets"].setdefault("TK-101", {
        "ticket_id": "TK-101", "customer": "avery.cole@example.com", "order_id": "HO-101", "channel": "email",
        "text": "Hi, the rain jacket from order HO-101 is too big. The tags are still on. I'd like my money back please.",
        "status": "open", "replies": 0, "merged_into": None, "created_at": "2026-12-14T08:20:00-05:00"})
    W["snapshot"] = copy.deepcopy({k: v for k, v in W.items() if k not in ("factory", "snapshot")})
    return {"ok": True}


@mcp.tool()
def practice_reset(instance: str | None = None) -> dict:
    if instance not in (None, "practice"):
        return err("invalid_args", "only the practice instance can be reset")
    W["factory"].append({"tool": "practice_reset"})
    snap = W.get("snapshot")
    if snap:
        W.update(copy.deepcopy(snap))
    return ok({"reset": True})


@mcp.tool()
def test_fail_tool(tool: str, n: int) -> dict:
    W.setdefault("fail_tool", {})[tool] = n
    return {"ok": True}


@mcp.tool()
def test_merge(ticket_id: str, into: str) -> dict:
    W["tickets"][ticket_id]["merged_into"] = into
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
