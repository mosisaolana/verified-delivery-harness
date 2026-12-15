"""Change-order wording variants for the refund desk (parse_refund_change)."""
import pytest

from harness.discovery import parse_refund_change

CASES = [
    ("Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days for a "
     "full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the credit amount, after "
     "the label fee. And finance wants to see more of the refunds: the approval limit drops to $150. Everything "
     "else stays the same.",
     {"holiday": {"delivered_from": "2026-11-15", "delivered_to": "2026-12-31", "window_days": 45},
      "credit_bonus_pct": 10, "approval_limit": "150.00"}),
    ("Starting today, orders delivered between 15 November and 31 December have a 45-day return window instead of "
     "30. Late-return store credit gets a 10% bonus. Refunds above $150 now need approval.",
     {"holiday": {"delivered_from": "2026-11-15", "delivered_to": "2026-12-31", "window_days": 45},
      "credit_bonus_pct": 10, "approval_limit": "150.00"}),
    ("Late returns (31 to 60 days) get store credit instead of a full refund.", {"late_until_day": 60}),
    ("Refunds over $150 now need approval (it used to be $250).", {"approval_limit": "150.00"}),
    ("Refunds over $500 currently need approval; we are raising that to $750.", {"approval_limit": "750.00"}),
    ("Approval limit: $500 -> $750.", {"approval_limit": "750.00"}),
    ("Finance: approvals now kick in at $150 instead of $250, and the label fee drops to $5.",
     {"approval_limit": "150.00", "label_fee": "5.00"}),
    ("Customers now get a full refund within 45 days, and store credit after that.", {"refund_window_days": 45}),
    ("The return window goes from 30 days to 45 days.", {"refund_window_days": 45}),
]


@pytest.mark.parametrize("text,want", CASES)
def test_change_wording(text, want):
    period, unparsed = parse_refund_change(text, "2026-12-14T17:00:00Z", "change")
    got = {k: v for k, v in period.items() if k not in ("name", "effective_from")}
    assert got == want and not unparsed, (got, unparsed)
