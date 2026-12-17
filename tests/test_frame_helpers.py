"""Frame helpers added after gym rehearsal 3 (2026-12-17): text_of / pick for unknown record shapes, and
on_or_after for change orders (date vs timestamp)."""
import sys
from pathlib import Path

FRAME = Path(__file__).resolve().parents[1] / "templates" / "rule_app"
sys.path.insert(0, str(FRAME))

import frame_dates as dates  # noqa: E402
from ctx import pick, text_of  # noqa: E402


def test_text_of_finds_the_message_whatever_the_field_is_called():
    gym = {"ticket_id": "G1", "member_id": "M1", "customer_email": "ana@x.com",
           "created_at": "2026-12-18T09:00:00Z", "body": "Hi, I want to cancel."}
    assert text_of(gym) == "Hi, I want to cancel."
    assert text_of({"ok": True, "data": {"response": {"ticket": {"id": "T1", "text": "refund please"}}}}) == "refund please"
    assert text_of({"id": "T1", "odd_name": "please freeze my account"}) == "please freeze my account"
    assert text_of({"id": "T1", "email": "a@x.com", "created_at": "2026-12-18"}) == ""


def test_pick_tries_spellings_and_one_level_down():
    assert pick({"member_id": "M1", "status": "frozen"}, "member_status", "status") == "frozen"
    assert pick({"ticket": {"Member_ID": "M2"}}, "member_id") == "M2"
    assert pick({}, "x", default=0) == 0


def test_on_or_after_compares_days_when_one_side_is_a_date():
    eff = "2026-12-18T12:00:00Z"
    assert dates.on_or_after("2026-12-18", eff)            # bare date on the change day: new rule
    assert not dates.on_or_after("2026-12-17", eff)
    assert not dates.on_or_after("2026-12-18T09:00:00Z", eff)  # two timestamps: exact
    assert dates.on_or_after("2026-12-18T12:00:00Z", eff)
    assert dates.on_or_after(dates.iso("2026-12-19"), eff)
    assert not dates.on_or_after("2026-12-19", None) and not dates.on_or_after("2026-12-19", "")


def test_smoke_flags_a_handler_that_guesses_the_text_field(tmp_path):
    from harness.build_loop import BuildLoop
    import shutil
    for f in FRAME.iterdir():
        if f.is_file():
            shutil.copy(f, tmp_path / f.name)
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "rules.py").write_text("def decide(facts, config):\n    return {}\n")
    (tmp_path / "handler.py").write_text(
        "def entity_of(kind, payload):\n    return 'x'\n\n"
        "async def handle(kind, payload, ctx):\n"
        "    t = payload.get('message_text')\n    return {'status': 'handled', 'summary': 'staff'}\n")
    mold = {"delivery_kinds": [{"kind": "ticket.created", "payload_fields": ["ticket_id"]}]}
    probs = BuildLoop(None, None, tmp_path).handler_smoke(tmp_path, mold)
    assert any("ctx.text_of" in p for p in probs), probs
    (tmp_path / "handler.py").write_text((tmp_path / "handler.py").read_text().replace(
        "payload.get('message_text')", "ctx.text_of(payload)"))
    assert BuildLoop(None, None, tmp_path).handler_smoke(tmp_path, mold) == []


def test_pick_matches_a_field_with_the_same_words():
    member = {"member_id": "M3", "student": True, "status": "active"}
    assert pick(member, "student_flag", "is_student") is True     # gym rehearsal 4: student was charged
    assert pick({"medicalNote": True}, "medical_note_present") is True
    assert pick(member, "closure_days") is None


def test_pending_saved_under_own_key_is_found_by_the_worlds_approval_id(tmp_path):
    import asyncio
    from ctx import Ctx
    from state import State

    class World:
        async def call(self, tool, **args):
            return {"ok": True, "data": {"approval_id": "ap-1"}} if tool == "teamchat_request_approval" else {}

    async def go():
        ctx = Ctx(World(), State(str(tmp_path / "s.db"), "t"), {}, "2026-12-18", "r1")
        ctx.save_pending("approval:G4:M4", {"amount": 125.0}, {"action": "request_approval"})
        await ctx.call("teamchat_request_approval", channel="#b", amount=125.0)
        ctx2 = Ctx(World(), State(str(tmp_path / "s.db"), "t"), {}, "2026-12-18", "r2")
        assert ctx2.pending("ap-1")["facts"]["amount"] == 125.0
        # the other order: request first, save after
        ctx3 = Ctx(World(), State(str(tmp_path / "s.db"), "t"), {}, "2026-12-18", "r3")
        await ctx3.call("teamchat_request_approval", channel="#b", amount=7.0)
        ctx3.save_pending("mine", {"amount": 7.0})
        assert ctx3.pending("ap-1")["facts"]["amount"] == 7.0
    asyncio.run(go())


def test_approval_event_decide_gets_the_saved_request_facts(tmp_path):
    import types
    from ctx import merge_pending_into_decide
    from state import State
    st = State(str(tmp_path / "s.db"), "t")
    st.put("pending:ap-1", {"facts": {"member_id": "M4", "ticket_id": "G4", "decision": "x"},
                            "decision": {"action": "request_approval", "amount": 125.0}})
    seen = {}
    mod = types.SimpleNamespace(decide=lambda f, c: seen.update(f) or {"action": "ok"})
    merge_pending_into_decide(mod, st)
    mod.decide({"kind": "approval.decided", "approval_id": "ap-1", "decision": "approved", "amount": None}, {})
    assert seen["amount"] == 125.0 and seen["member_id"] == "M4" and seen["decision"] == "approved"
    assert "action" not in seen


def test_day_accepts_a_string_or_a_date():
    from datetime import date
    assert dates.Day("2025-03-01") == "2025-03-01"
    assert dates.Day(date(2025, 3, 1)) == dates.Day(2025, 3, 1)
    assert dates.iso(dates.add_days(dates.Day("2025-03-01"), 30)) == "2025-03-31"
