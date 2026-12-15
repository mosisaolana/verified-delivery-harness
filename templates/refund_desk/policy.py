"""Halden Trail returns policy, R1-R12, as plain deterministic code.

No model is called here. Given the order (from payments_get_order), the facts read
from the ticket, the customer's recent returns and the policy config, `decide`
returns a Plan: what to do, which amounts, which rules it rests on. The same
inputs always give the same Plan.

Money is Decimal, rounded half-up to the cent. Day 0 is the day of delivery.

The config (policy.json) holds every number a policy change can touch, in
"periods": the period whose effective_from is the latest one at or before the
ticket's opening time applies. A change order adds a period; nothing is edited
in place, so tickets opened before the change keep the old rules.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

CENT = Decimal("0.01")


def money(x: Any) -> Decimal:
    return Decimal(str(x or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def to_date(s: Any) -> date | None:
    if s is None or s == "":
        return None
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).date()


def to_dt(s: Any) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


# ---------------------------------------------------------------- inputs
@dataclass
class KitPart:
    name: str
    list_price: Decimal


@dataclass
class Line:
    line_id: str
    name: str
    price_paid: Decimal
    final_sale: bool = False
    already_refunded: Decimal = Decimal("0")
    kit_parts: list[KitPart] = field(default_factory=list)

    @property
    def remaining(self) -> Decimal:
        return money(self.price_paid - self.already_refunded)


@dataclass
class Order:
    order_id: str
    email: str | None
    gift: bool
    delivered_on: date | None
    shipping_fee: Decimal
    open_dispute: bool
    lines: list[Line]


@dataclass
class ReturnItem:
    line_id: str
    part: str | None = None  # kit part name when only a part of a kit comes back


@dataclass
class Facts:
    """What the ticket says, read by intent.py (model or keyword fallback). Never amounts."""
    ticket_id: str
    opened_at: str                      # virtual time the ticket was opened
    items: list[ReturnItem]             # which lines/parts come back; empty = whole order
    wants: str = "refund"               # refund | credit | exchange | replacement | unknown
    condition: str = "unused"           # unused | used | defective | damaged_on_arrival | wrong_item
    missing_parts: bool = False
    declines_replacement: bool = False
    injury_or_safety: bool = False
    legal_threat: bool = False


# ---------------------------------------------------------------- output
@dataclass
class Plan:
    outcome: str        # refund | credit | credit_offer | exchange | replacement | decline | ask_id | handover
    rules: list[str]
    status: str         # solved | waiting_on_customer | with_person
    refunds: list[tuple[str, Decimal]] = field(default_factory=list)   # (line_id, amount) one call each
    credit: Decimal = Decimal("0")
    free_label: bool | None = None      # None = no label needed
    replacement_lines: list[str] = field(default_factory=list)
    exchange_lines: list[str] = field(default_factory=list)
    fallback: "Plan | None" = None      # R3: what to do if the replacement is out of stock / declined
    needs_approval: bool = False
    approval_amount: Decimal = Decimal("0")
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome, "rules": self.rules, "status": self.status,
            "refunds": [[l, str(a)] for l, a in self.refunds], "credit": str(self.credit),
            "free_label": self.free_label, "replacement_lines": self.replacement_lines,
            "exchange_lines": self.exchange_lines, "needs_approval": self.needs_approval,
            "approval_amount": str(self.approval_amount), "reason": self.reason,
            "fallback": self.fallback.to_dict() if self.fallback else None,
        }

    @property
    def total(self) -> Decimal:
        return money(sum((a for _, a in self.refunds), Decimal("0")) + self.credit)


# ---------------------------------------------------------------- config
def period_for(config: dict[str, Any], opened_at: str) -> dict[str, Any]:
    """Merge the base config with every period effective at or before opened_at."""
    opened = to_dt(opened_at)
    merged = {k: v for k, v in config.items() if k != "periods"}
    for p in sorted(config.get("periods", []), key=lambda p: p.get("effective_from") or ""):
        eff = to_dt(p.get("effective_from"))
        if eff is None or (opened is not None and opened >= eff):
            merged.update({k: v for k, v in p.items() if k != "effective_from"})
            merged["period"] = p.get("name", p.get("effective_from") or "base")
    return merged


def refund_window_days(cfg: dict[str, Any], delivered_on: date | None) -> int:
    w = int(cfg["refund_window_days"])
    hol = cfg.get("holiday")
    if hol and delivered_on and to_date(hol["delivered_from"]) <= delivered_on <= to_date(hol["delivered_to"]):
        w = int(hol["window_days"])
    return w


# ---------------------------------------------------------------- decide
def decide(order: Order | None, facts: Facts, returns_last_90: int, config: dict[str, Any]) -> Plan:
    cfg = period_for(config, facts.opened_at)
    label_fee = money(cfg["label_fee"])
    limit = money(cfg["approval_limit"])

    # R11 (safety / legal) needs no order: a person takes it.
    if facts.injury_or_safety or facts.legal_threat:
        why = "injury or safety incident" if facts.injury_or_safety else "legal threat"
        return Plan("handover", ["R11"], "with_person", reason=why)

    # R9: no order number and no matching email -> ask, nothing else.
    if order is None:
        return Plan("ask_id", ["R9"], "waiting_on_customer", reason="no order number or matching email")

    # R11 (dispute / frequent returns)
    if order.open_dispute:
        return Plan("handover", ["R11"], "with_person", reason="open payment dispute")
    if returns_last_90 > int(cfg["max_returns_90d"]):
        return Plan("handover", ["R11"], "with_person",
                    reason=f"{returns_last_90} returns in the last 90 days")

    lines = {l.line_id: l for l in order.lines}
    items = facts.items or [ReturnItem(l.line_id) for l in order.lines]
    items = [i for i in items if i.line_id in lines]
    if not items:
        return Plan("handover", ["R11"], "with_person", reason="could not tell which item is returned")

    opened = to_date(facts.opened_at)
    day = (opened - order.delivered_on).days if (opened and order.delivered_on) else 0
    window = refund_window_days(cfg, order.delivered_on)
    late_until = int(cfg["late_until_day"])
    halden_error = facts.condition in ("defective", "damaged_on_arrival", "wrong_item")
    # "Arrived cracked/broken" is a defect for R3 (the brief's E4: replacement first, free label).
    defective = facts.condition in ("defective", "damaged_on_arrival")

    # R3: defects are covered for a year, worn or not, final sale or not. Replacement first.
    if defective:
        if day > int(cfg["defect_cover_days"]):
            return Plan("decline", ["R3"], "solved", reason=f"defect reported on day {day}, past the 1-year cover")
        fallback = _money_plan(order, items, lines, facts, cfg, ["R3", "R5"], halden_error=True,
                               as_credit=order.gift, limit=limit, label_fee=label_fee)
        if facts.declines_replacement:
            return fallback
        return Plan("replacement", ["R3", "R5"], "solved",
                    free_label=True, replacement_lines=[i.line_id for i in items], fallback=fallback,
                    reason="defective: replacement first")

    # R4: final sale cannot be returned unless defective.
    if any(lines[i.line_id].final_sale for i in items):
        return Plan("decline", ["R4"], "solved", reason="final-sale item")

    # Not Halden's error and not unused -> R1/R2 do not apply.
    if not halden_error and facts.condition == "used":
        return Plan("decline", ["R1"], "solved", reason="item is used; only unused items can be returned")

    if day <= window:
        rules = ["R1", "R5"]
        if order.gift:  # R8: a gift recipient gets store credit only
            return _money_plan(order, items, lines, facts, cfg, ["R8", "R5"], halden_error, as_credit=True,
                               limit=limit, label_fee=label_fee)
        if facts.wants == "exchange":
            return Plan("exchange", rules, "solved", free_label=halden_error,
                        exchange_lines=[i.line_id for i in items], reason=f"day {day}, inside {window}-day window")
        return _money_plan(order, items, lines, facts, cfg, rules, halden_error, as_credit=facts.wants == "credit",
                           limit=limit, label_fee=label_fee)

    if day <= late_until:
        # R2: store credit or exchange, not a refund.
        if facts.wants == "exchange":
            return Plan("exchange", ["R2", "R5"], "solved", free_label=halden_error,
                        exchange_lines=[i.line_id for i in items], reason=f"day {day}: late return")
        plan = _money_plan(order, items, lines, facts, cfg, ["R2", "R5"], halden_error, as_credit=True,
                           limit=limit, label_fee=label_fee, bonus_pct=Decimal(str(cfg.get("credit_bonus_pct", 0))))
        if facts.wants == "credit" or order.gift:
            return plan
        # The customer asked for money: offer credit or exchange and wait for their answer.
        plan.outcome, plan.status, plan.needs_approval = "credit_offer", "waiting_on_customer", False
        plan.reason = f"day {day}: past the {window}-day refund window; offer store credit or exchange"
        return plan

    return Plan("decline", ["R2"], "solved", reason=f"day {day}: past day {late_until}, no return")


def _item_value(line: Line, item: ReturnItem) -> Decimal:
    """R12: a kit part is worth kit price x part list price / sum of the kit's list prices."""
    if item.part and line.kit_parts:
        total_list = sum((p.list_price for p in line.kit_parts), Decimal("0"))
        part = next((p for p in line.kit_parts if p.name.lower() == item.part.lower()), None)
        if part is not None and total_list > 0:
            return money(line.price_paid * part.list_price / total_list)
    return money(line.price_paid)


def _money_plan(order: Order, items: list[ReturnItem], lines: dict[str, Line], facts: Facts,
                cfg: dict[str, Any], rules: list[str], halden_error: bool, as_credit: bool,
                limit: Decimal, label_fee: Decimal, bonus_pct: Decimal = Decimal("0")) -> Plan:
    rules = list(rules)
    amounts: list[tuple[str, Decimal]] = []
    for it in items:
        line = lines[it.line_id]
        value = _item_value(line, it)
        if it.part and line.kit_parts and "R12" not in rules:
            rules.append("R12")
        # R7: 15% off an item returned without parts it was sold with. Returning one part of a kit on
        # purpose is R12, not an incomplete return.
        if facts.missing_parts and not halden_error and not it.part:
            value = money(value * (Decimal(100) - Decimal(str(cfg["incomplete_deduction_pct"]))) / 100)
            if "R7" not in rules:
                rules.append("R7")
        cap = line.remaining if not it.part else min(value, line.remaining)  # R6
        amounts.append((it.line_id, min(value, cap)))

    merged: dict[str, Decimal] = {}
    for lid, a in amounts:
        merged[lid] = money(merged.get(lid, Decimal("0")) + a)
    amounts = list(merged.items())

    if halden_error:
        # R5: free label, original shipping refunded (once, on the first line).
        lid, a = amounts[0]
        amounts[0] = (lid, money(a + order.shipping_fee))
    else:
        # R5: $8 label fee deducted once per return.
        lid, a = amounts[0]
        amounts[0] = (lid, money(max(Decimal("0"), a - label_fee)))
    if "R6" not in rules and any(lines[l].already_refunded > 0 for l, _ in amounts):
        rules.append("R6")

    if as_credit:
        credit = money(sum((a for _, a in amounts), Decimal("0")))
        if bonus_pct:
            credit = money(credit * (Decimal(100) + bonus_pct) / 100)  # bonus after the label fee
        plan = Plan("credit", rules, "solved", credit=credit, free_label=halden_error)
        biggest = credit
    else:
        plan = Plan("refund", rules, "solved", refunds=amounts, free_label=halden_error)
        biggest = max((a for _, a in amounts), default=Decimal("0"))

    # R10: any single refund or credit above the limit waits for approval; exactly the limit does not.
    if biggest > limit:
        plan.needs_approval = True
        plan.approval_amount = plan.total
        plan.rules.append("R10")
    return plan
