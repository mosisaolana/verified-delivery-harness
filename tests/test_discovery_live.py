"""Discovery against personas that behave like the live Halden ones (run 2 debrief): one rule per question,
picked by keywords; small talk stamped "At 09:00:" or a deflection ("Ask me about ...") when nothing matches."""
import asyncio
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from harness.discovery import REFUND_DESK_TOPICS, discover  # noqa: E402
from harness.records import Records  # noqa: E402

PEOPLE = {
    "rosa": ("Head of customer operations", [
        (r"success|measure", "We measure success by routine tickets closed without a person: at least 70%."),
        (r"person|team|hand", "R11 Hand to a person. Injury, legal threat, open dispute, more than 3 returns in 90 days."),
    ], "At 09:00: Return requests went up this month.", "Ask me about success or what comes to a person."),
    "tomas": ("Finance lead", [
        (r"repeat refund|again", "R12 Repeat refunds. A second refund on the same order line needs approval."),
        (r"approv|limit", "R10 Approval. Any single refund or credit above $250 waits for approval in #refund-approvals."),
        (r"fee|shipping|label", "R5 Shipping. An $8 label fee unless it is our error."),
        (r"already refunded|cap|how much", "R6 Cap. Never more than was paid, less earlier refunds."),
    ], "At 09:00: A few refunds this month went out twice.", "Ask me about approvals, limits, fees or repeat refunds and I'll give you the exact rule."),
    "ivy": ("Support team lead", [
        (r"late", "R2 Late returns. Day 31 to 60: store credit or exchange."),
        (r"window|days", "Day of delivery is day 0. R1 Return window: 30 days."),
        (r"defect|damag", "R3 Defects covered 1 year."),
        (r"final", "R4 Final sale cannot be returned unless defective."),
        (r"gift", "R8 Gifts get store credit only."),
        (r"order number|email", "R9 Identification: ask for the order number."),
        (r"parts|accessor", "R7 Incomplete returns: 15% deduction."),
        (r"repl(y|ies)|signed", "Replies are plain and short and sign Halden Trail Support."),
    ], "At 09:00: Customers ask about gifts.", "Most tickets are simple returns inside the window."),
    "sam": ("IT", [
        (r"approval", "Approval decisions can arrive twice: act on the first, ignore the repeat (same approval id)."),
        (r"retr", "Retry a 503 with the same idempotency key, after a short wait."),
        (r"error", "The help desk sometimes returns 503 (service_unavailable)."),
        (r"system|test mode", "Test mode only: every payment call goes to the test payment system."),
        (r"idempot", "Put an idempotency key on every money call."),
    ], "At 09:00: The help desk had a short outage last week.", "Ask me about our systems, errors, approvals or retries."),
}


class World:
    def __init__(self):
        self.asked = []
        self.misses = {}

    async def call(self, tool, args):
        pid, q = args["person_id"], args["question"]
        self.asked.append((pid, q))
        role, rules, filler, deflect = PEOPLE[pid]
        for pat, ans in rules:
            if re.search(pat, q.lower()):
                return {"ok": True, "data": {"persona_id": pid, "reply": ans}}
        self.misses[pid] = self.misses.get(pid, 0) + 1
        return {"ok": True, "data": {"persona_id": pid, "reply": deflect if self.misses[pid] % 2 == 0 else filler}}


def test_discovery_finds_what_people_hold(tmp_path):
    w = World()
    brief = {"personas": [{"id": k, "name": k.title(), "role": v[0]} for k, v in PEOPLE.items()]}
    qa = asyncio.run(discover(w, Records(tmp_path), "p", "o", brief, topics=REFUND_DESK_TOPICS, run_id="r"))
    answers = " ".join(e["answer"] for e in qa)
    for tag in ("R1 ", "R2 ", "R3 ", "R4 ", "R5 ", "R6 ", "R7 ", "R8 ", "R9 ", "R10 ", "R11 ", "R12 "):
        assert tag in answers, tag
    assert "arrive twice" in answers and "same idempotency key" in answers  # Sam's approvals and retries
    assert len(w.asked) <= 60
    assert len(set(w.asked)) == len(w.asked)  # nothing asked twice
