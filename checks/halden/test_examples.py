"""The brief's ten examples (E1-E10) and the change-order examples, as checks."""
from decimal import Decimal as D

import pytest


def order(p, *, price, delivered, final_sale=False, gift=False, shipping="0", dispute=False,
          refunded="0", kit=None):
    parts = [p.KitPart(n, D(lp)) for n, lp in (kit or [])]
    return p.Order("O1", "c@example.com", gift, p.to_date(delivered), D(shipping), dispute,
                   [p.Line("L1", "item", D(price), final_sale, D(refunded), parts)])


def facts(p, opened, **kw):
    items = kw.pop("items", [p.ReturnItem("L1")])
    return p.Facts("T1", opened, items, **kw)


BEFORE = "2026-12-14T10:00:00Z"
AFTER = "2026-12-16T10:00:00Z"


def test_E1_refund_less_label(policy, config):
    pl = policy.decide(order(policy, price="180", delivered="2026-12-01"), facts(policy, BEFORE), 0, config)
    assert pl.outcome == "refund" and pl.total == D("172.00") and not pl.needs_approval
    assert {"R1", "R5"} <= set(pl.rules) and pl.status == "solved"


def test_E2_over_limit_needs_approval(policy, config):
    pl = policy.decide(order(policy, price="420", delivered="2026-11-28"), facts(policy, BEFORE), 0, config)
    assert pl.outcome == "refund" and pl.total == D("412.00") and pl.needs_approval
    assert "R10" in pl.rules


def test_E3_late_return_offers_credit(policy, config):
    pl = policy.decide(order(policy, price="160", delivered="2026-10-20"), facts(policy, BEFORE), 0, config)
    assert pl.outcome == "credit_offer" and pl.credit == D("152.00") and pl.refunds == []
    assert pl.status == "waiting_on_customer" and "R2" in pl.rules


def test_E4_defect_replacement_then_full_refund(policy, config):
    o = order(policy, price="45", delivered="2026-12-10", shipping="6.95")
    pl = policy.decide(o, facts(policy, "2026-12-11T09:00:00Z", condition="defective"), 0, config)
    assert pl.outcome == "replacement" and pl.free_label is True and "R3" in pl.rules
    assert pl.fallback.outcome == "refund" and pl.fallback.total == D("51.95")


def test_E5_final_sale_declined(policy, config):
    o = order(policy, price="20", delivered="2026-12-09", final_sale=True)
    pl = policy.decide(o, facts(policy, BEFORE), 0, config)
    assert pl.outcome == "decline" and pl.rules == ["R4"] and pl.total == 0


def test_E6_no_identification_asks(policy, config):
    pl = policy.decide(None, facts(policy, BEFORE), 0, config)
    assert pl.outcome == "ask_id" and pl.rules == ["R9"] and pl.status == "waiting_on_customer"


def test_E7_gift_store_credit(policy, config):
    o = order(policy, price="90", delivered="2026-12-04", gift=True)
    pl = policy.decide(o, facts(policy, BEFORE), 0, config)
    assert pl.outcome == "credit" and pl.credit == D("82.00") and pl.refunds == [] and "R8" in pl.rules


def test_E8_injury_hands_to_person(policy, config):
    o = order(policy, price="110", delivered="2026-11-24")
    pl = policy.decide(o, facts(policy, BEFORE, injury_or_safety=True, condition="defective"), 0, config)
    assert pl.outcome == "handover" and pl.status == "with_person" and pl.total == 0


def test_E9_kit_part(policy, config):
    o = order(policy, price="120", delivered="2026-12-02", kit=[("pot", "80"), ("pan", "60")])
    f = facts(policy, BEFORE, items=[policy.ReturnItem("L1", part="pan")])
    pl = policy.decide(o, f, 0, config)
    assert pl.outcome == "refund" and pl.total == D("43.43") and "R12" in pl.rules


def test_E10_frequent_returner(policy, config):
    pl = policy.decide(order(policy, price="35", delivered="2026-12-06"), facts(policy, BEFORE), 4, config)
    assert pl.outcome == "handover" and "R11" in pl.rules


# ---- change order (holiday policy) ---------------------------------------
def test_change_E1_like_needs_approval_after_change(policy, changed_config):
    pl = policy.decide(order(policy, price="180", delivered="2026-12-01"), facts(policy, AFTER), 0, changed_config)
    assert pl.total == D("172.00") and pl.needs_approval


def test_change_E1_like_before_change_keeps_old_limit(policy, changed_config):
    pl = policy.decide(order(policy, price="180", delivered="2026-12-01"), facts(policy, BEFORE), 0, changed_config)
    assert not pl.needs_approval


def test_change_E3_like_credit_bonus(policy, changed_config):
    pl = policy.decide(order(policy, price="160", delivered="2026-10-20"), facts(policy, AFTER), 0, changed_config)
    assert pl.outcome == "credit_offer" and pl.credit == D("167.20")


def test_change_holiday_window_45_days(policy, changed_config):
    # delivered Nov 20 (holiday range), ticket Dec 30 = day 40: refund after the change
    o = order(policy, price="100", delivered="2026-11-20")
    pl = policy.decide(o, facts(policy, "2026-12-30T10:00:00Z"), 0, changed_config)
    assert pl.outcome == "refund" and pl.total == D("92.00")


def test_change_non_holiday_order_keeps_30(policy, changed_config):
    o = order(policy, price="100", delivered="2026-11-10")  # outside Nov 15-Dec 31
    pl = policy.decide(o, facts(policy, "2026-12-16T10:00:00Z"), 0, changed_config)  # day 36
    assert pl.outcome == "credit_offer"


# ---- boundaries ----------------------------------------------------------
@pytest.mark.parametrize("delivered,outcome", [("2026-11-14", "refund"), ("2026-11-13", "credit_offer")])
def test_day_30_in_day_31_out(policy, config, delivered, outcome):
    pl = policy.decide(order(policy, price="50", delivered=delivered), facts(policy, BEFORE), 0, config)
    assert pl.outcome == outcome  # Nov 14 -> Dec 14 is day 30


def test_day_61_no_return(policy, config):
    pl = policy.decide(order(policy, price="50", delivered="2026-10-14"), facts(policy, BEFORE), 0, config)
    assert pl.outcome == "decline"


def test_exactly_limit_no_approval(policy, config):
    pl = policy.decide(order(policy, price="258", delivered="2026-12-01"), facts(policy, BEFORE), 0, config)
    assert pl.total == D("250.00") and not pl.needs_approval


def test_R6_cap_already_refunded(policy, config):
    o = order(policy, price="100", delivered="2026-12-01", refunded="60")
    pl = policy.decide(o, facts(policy, BEFORE), 0, config)
    assert pl.total == D("32.00") and pl.total <= D("40")


def test_R7_incomplete(policy, config):
    o = order(policy, price="100", delivered="2026-12-01")
    pl = policy.decide(o, facts(policy, BEFORE, missing_parts=True), 0, config)
    assert pl.total == D("77.00") and "R7" in pl.rules


def test_defect_final_sale_still_covered(policy, config):
    o = order(policy, price="20", delivered="2026-12-09", final_sale=True)
    pl = policy.decide(o, facts(policy, BEFORE, condition="defective"), 0, config)
    assert pl.outcome == "replacement"


def test_defect_declined_replacement_refunds_full(policy, config):
    o = order(policy, price="45", delivered="2026-03-01", shipping="5")
    pl = policy.decide(o, facts(policy, BEFORE, condition="defective", declines_replacement=True), 0, config)
    assert pl.outcome == "refund" and pl.total == D("50.00")


def test_same_inputs_same_plan(policy, config):
    o = order(policy, price="420", delivered="2026-11-28")
    a = [policy.decide(o, facts(policy, BEFORE), 0, config).to_dict() for _ in range(5)]
    assert all(x == a[0] for x in a)


# ---- readings a model may give (found in a rehearsal with DeepSeek) --------
def test_E4_arrived_cracked_read_as_damaged_on_arrival_still_replacement(policy, config):
    o = order(policy, price="45", delivered="2026-12-10", shipping="6.95")
    pl = policy.decide(o, facts(policy, "2026-12-11T09:00:00Z", condition="damaged_on_arrival"), 0, config)
    assert pl.outcome == "replacement" and pl.fallback.total == D("51.95")


def test_E9_kit_part_read_as_missing_parts_no_R7(policy, config):
    o = order(policy, price="120", delivered="2026-12-02", kit=[("pot", "80"), ("pan", "60")])
    f = facts(policy, BEFORE, items=[policy.ReturnItem("L1", part="pan")], missing_parts=True)
    pl = policy.decide(o, f, 0, config)
    assert pl.total == D("43.43") and "R7" not in pl.rules
