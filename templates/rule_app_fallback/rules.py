"""SAFE FALLBACK rules: released only when the generated rules were refused by the gate.
Every request goes to a person; no money moves, nothing is approved, nothing is cancelled."""


def decide(facts: dict, config: dict) -> dict:
    return {"action": "handover", "amount": None, "rules": [], "needs_approval": False, "status": "escalated",
            "reason": "safe fallback: the automated rules were not released, a person decides"}
