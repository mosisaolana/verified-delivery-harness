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
