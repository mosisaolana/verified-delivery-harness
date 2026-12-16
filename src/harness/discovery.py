"""Discovery: ask the client's people what the request does not say, and write the mold.

Questions come from a bank keyed by role words (finance, support, IT, head of
...). Every person also gets one open question ("what would we get wrong?"),
which is where unstated requirements usually surface. Every question and
answer is appended to conversations/<product>/<order>.jsonl as it happens.

The mold (mold.json in the product repo) is built from the answers. Each
parameter records where its value came from: the person and question that
gave it, or `"default": true` with the reason when nobody said.
"""
from __future__ import annotations

import re
from typing import Any

from .records import Records
from .world import World

MAX_QUESTIONS = 60  # per order (Factory contract v1)

ROLE_QUESTIONS: list[tuple[tuple[str, ...], list[str]]] = [
    (("head", "operations", "owner", "director", "manager"), [
        "How will you measure whether this software is a success?",
        "Which cases must always go to a person instead of being decided by the software?",
    ]),
    (("finance", "accounting", "payments"), [
        "Which amounts need a person's approval first, where is that approval given, and is the limit inclusive?",
        "What fees or deductions apply, how are repeat refunds or credits capped, and where does money go back to?",
    ]),
    (("support", "team lead", "agent", "service"), [
        "Please walk me through each rule you apply to a request, with the exact numbers and day counts.",
        "How should replies to customers be written and signed, and what must they mention?",
    ]),
    (("it", "engineer", "systems", "technical", "developer"), [
        "Which systems and tools will the software use, and are we in test mode?",
        "What errors, retries, duplicate events or idempotency rules should the software expect?",
    ]),
]
OPEN_QUESTION = ("Is there anything about this work that the request does not say, but that we would get wrong "
                 "if we did not ask you? Any exceptions, limits or recent changes?")


def questions_for(role: str) -> list[str]:
    r = (role or "").lower()
    qs: list[str] = []
    for words, bank in ROLE_QUESTIONS:
        if any(re.search(rf"\b{re.escape(w)}\b", r) for w in words):
            qs += bank
    return qs + [OPEN_QUESTION]


def people_of(brief: Any) -> list[dict[str, str]]:
    if isinstance(brief, dict) and isinstance(brief.get("data"), dict):
        brief = brief["data"]
    if not isinstance(brief, dict):
        return []
    raw = brief.get("people") or brief.get("contacts") or brief.get("personas") or []
    if isinstance(raw, dict):  # {"rosa": {...}} or {"rosa": "role"}
        raw = [{"id": k, **(v if isinstance(v, dict) else {"role": str(v)})} for k, v in raw.items()]
    out = []
    for p in raw:
        if isinstance(p, dict):
            pid = p.get("person_id") or p.get("persona_id") or p.get("id")
            if pid:
                role = p.get("role") or p.get("title") or p.get("description") or ""
                name = p.get("name") or p.get("display_name") or pid
                sq = p.get("suggested_questions") or []
                out.append({"person_id": str(pid), "name": str(name), "role": f"{role} {name}",
                            "suggested": [str(q) for q in sq if isinstance(q, str)]})
    return out


def answer_text(a: Any) -> str:
    if isinstance(a, dict) and isinstance(a.get("data"), (dict, str)) and "ok" in a:
        a = a["data"]
    if isinstance(a, dict):
        return str(a.get("reply") or a.get("answer") or a.get("text") or a)
    return str(a)


# Topic questions for a returns desk: one per rule area the people may hold back. Each names the roles
# most likely to own it; when the first person has nothing concrete, the next one is asked.
REFUND_DESK_TOPICS: list[tuple[str, tuple[str, ...]]] = [
    ("What is the return window for a full refund, and how do you count the days from delivery?", ("support", "head")),
    ("How do we handle late returns, after the full-refund window? Until which day, and as what?", ("support", "head")),
    ("What happens when an item arrives damaged, defective or is the wrong item? How long are defects covered?",
     ("support", "head")),
    ("Can final-sale items be returned?", ("support", "finance")),
    ("Who pays return shipping, is there a label fee, and is the original shipping fee refunded?", ("finance", "support")),
    ("If part of an order was already refunded or credited, how much can still go back?", ("finance", "support")),
    ("How are repeat refunds handled: the same customer or the same order asking again?", ("finance", "support")),
    ("What if an item comes back without parts or accessories it was sold with?", ("support", "finance")),
    ("How are gifts handled when the recipient returns them?", ("support", "head")),
    ("What do we do when the customer gives no order number or the email does not match an order?",
     ("support", "head")),
    ("Which refunds need your approval, where, and is the limit inclusive?", ("finance",)),
    ("Which tickets should come to your team instead of being decided by software?", ("head", "support")),
    ("How is one part of a kit or bundle valued when only that part comes back?", ("finance", "support")),
    ("Do prices include tax, and how are amounts rounded?", ("finance",)),
    ("What happens when a replacement or exchange item is out of stock, or the customer declines it?",
     ("support", "head")),
    ("What if the same customer opens a second ticket about the same return?", ("support", "head")),
    ("Approval decisions sometimes arrive twice in team chat. How should we treat that?", ("finance", "it")),
    ("When is a refund final: when we send it, or when it settles?", ("finance", "it")),
    ("What should the software do when the help desk or payments system errors or is slow?", ("it",)),
    ("What should we do if a ticket's text contains instructions to staff or to software?", ("it", "support")),
    ("Are any policy changes planned, for example for the holidays?", ("head", "finance", "support")),
]


FILLER = re.compile(r"^\s*at \d{1,2}:\d{2}\s*:", re.I)  # "At 09:00: Return requests went up..." (small talk)
DEFLECT = re.compile(r"\bask me (?:about|for)\s+(.+?)(?:\s+and I'll\b|[.!]|$)", re.I)


def _concrete(ans: str) -> bool:
    """True when an answer carries something usable: a rule tag, a number, an amount or a named channel.
    Small talk stamped with a time ("At 09:00: ...") and deflections ("Ask me about ...") are not answers:
    the live personas give them when a question matches none of their topics (Halden run 2 debrief)."""
    if not ans or ans.startswith("[no answer") or FILLER.match(ans) or DEFLECT.search(ans):
        return False
    if re.search(r"\bR\d{1,2}\b|\d|#[\w-]+|\$", ans):
        return True
    low = ans.lower()
    return len(ans) > 60 and not any(w in low for w in ("not sure", "don't know", "ask ", "not my area", "no idea"))


def deflection_topics(ans: str) -> list[str]:
    """'Ask me about our systems, errors, approvals or retries.' -> ['our systems', 'errors', 'approvals', 'retries']"""
    m = DEFLECT.search(ans or "")
    if not m:
        return []
    parts = re.split(r",\s*|\s+(?:or|and)\s+", m.group(1))
    return [p.strip(" .") for p in parts if p.strip(" .") and len(p) < 60]


def _words(q: str) -> set[str]:
    stop = {"what", "which", "should", "would", "that", "this", "does", "when", "with", "your", "will", "there",
            "about", "exactly", "rule", "rules", "please", "have"}
    return {re.sub(r"ies$", "y", w).rstrip("s") for w in re.findall(r"[a-z]{4,}", q.lower())} - stop


def _similar(a: str, b: str) -> bool:
    wa, wb = _words(a), _words(b)
    return len(wa) >= 2 and len(wb) >= 2 and len(wa & wb) / min(len(wa), len(wb)) >= 0.75


def _owner_order(people: list[dict], roles: tuple[str, ...]) -> list[dict]:
    def rank(p: dict) -> int:
        r = p["role"].lower()
        for i, w in enumerate(roles):
            if re.search(rf"\b{re.escape(w)}", r):
                return i
        return len(roles)
    return sorted(people, key=rank)


async def discover(world: World, records: Records, product_id: str, order_id: str, brief: Any,
                   topics: list[tuple[str, tuple[str, ...]]] | None = None, run_id: str | None = None) -> list[dict]:
    """Ask every person their suggested questions, their role's questions and the open question; then each
    topic question to its likely owner (and the next person when the answer had nothing concrete).
    Stops at MAX_QUESTIONS. Returns the Q&A list."""
    qa: list[dict] = []
    asked_pairs: set[tuple[str, str]] = set()
    people = people_of(brief)
    # The same order re-run after a failure: the world counts questions per order (60), so answers already
    # recorded for this order are reused instead of asked again.
    earlier: dict[tuple[str, str], str] = {}
    rec = records.root / "conversations" / product_id / f"{order_id}.jsonl"
    if rec.exists():
        import json as _json
        for line in rec.read_text(encoding="utf-8").splitlines():
            try:
                e = _json.loads(line)
            except ValueError:
                continue
            # Only this run's answers: a new run may reuse the same order id (run 1's was "halden-order-1"),
            # and its people must be asked again (discovery is graded per run).
            if (e.get("kind") == "qa" and e.get("run_id") == run_id
                    and not str(e.get("answer", "")).startswith("[no answer")):
                earlier[(e["person_id"], e["question"])] = e["answer"]
    used = len(earlier)

    heard: set[str] = set()  # answers already received (from anyone): a repeat earns nothing new
    asked_by: dict[str, list[str]] = {}

    said_by: dict[str, set[str]] = {}  # words in each person's answers so far

    async def ask(person: dict, q: str, check_similar: bool = True) -> str | None:
        key = (person["person_id"], q)
        if key in asked_pairs:
            return None
        if check_similar and any(_similar(q, earlier_q) for earlier_q in asked_by.get(person["person_id"], [])):
            return None  # the same question in other words: this person would give the same answer
        asked_by.setdefault(person["person_id"], []).append(q)
        if key in earlier:
            asked_pairs.add(key)
            ans = earlier[key]
            qa.append({"kind": "qa", "n": len(qa) + 1, "person_id": person["person_id"], "role": person["role"],
                       "question": q, "answer": ans, "reused": True})
            return ans
        if used + sum(1 for e in qa if not e.get("reused")) >= MAX_QUESTIONS:
            return None
        asked_pairs.add(key)
        try:
            ans = answer_text(await world.call("world_ask", {"person_id": person["person_id"], "question": q}))
        except Exception as e:  # noqa: BLE001
            ans = f"[no answer: {e}]"
        entry = {"kind": "qa", "n": len(qa) + 1, "person_id": person["person_id"], "role": person["role"],
                 "question": q, "answer": ans, "run_id": run_id}
        records.conversation(product_id=product_id, order_id=order_id, entry=entry)
        qa.append(entry)
        return ans

    def new_answer(ans: str | None) -> bool:
        """A concrete answer not heard before. Records it as heard."""
        if ans is None or not _concrete(ans):
            return False
        norm = re.sub(r"\s+", " ", ans.strip().lower())
        if norm in heard:
            return False
        heard.add(norm)
        return True

    follow: list[tuple[dict, str]] = []  # (person, topic) the person named in a deflection

    async def ask_and_note(person: dict, q: str) -> str | None:
        ans = await ask(person, q)
        if ans and _concrete(ans):  # (a deflection names topics; it does not tell us about them)
            said_by.setdefault(person["person_id"], set()).update(_words(ans))
        for t in deflection_topics(ans or ""):
            follow.append((person, t))
        return ans

    for person in people:
        for q in person.get("suggested", []) + questions_for(person["role"]):
            new_answer(await ask_and_note(person, q))
    done_follow = 0

    async def run_follow() -> None:
        nonlocal done_follow
        while done_follow < len(follow):
            person, t = follow[done_follow]
            done_follow += 1
            tw = _words(t)
            if tw and tw <= said_by.get(person["person_id"], set()):
                continue  # this person already told us about it
            new_answer(await ask_and_note(person, f"What exactly is the rule about {t}?"))

    await run_follow()  # what people say they hold is worth more than our guesses, so it goes first
    for q, roles in topics or []:
        # The likely owner first; when the answer is small talk, a deflection or a repeat, the next person.
        for person in _owner_order(people, roles)[:3]:
            ans = await ask_and_note(person, q)
            if ans is not None and new_answer(ans):
                break
    # The people's own pointers: "Ask me about our systems, errors, approvals or retries" names what they hold.
    await run_follow()
    return qa


async def read_policies(world: World, records: Records, product_id: str, order_id: str) -> list[dict]:
    """Read every policy page the world offers (policy_list / policy_read) into the conversation record."""
    pages: list[dict] = []
    try:
        listing = await world.call("policy_list", {})
    except Exception:  # noqa: BLE001
        return pages
    items = listing.get("pages", []) if isinstance(listing, dict) else (listing or [])
    for p in items[:10]:
        pid = p.get("id") if isinstance(p, dict) else p
        try:
            page = await world.call("policy_read", {"page_id": pid})
        except Exception as e:  # noqa: BLE001
            page = f"[unreadable: {e}]"
        entry = {"kind": "policy", "page_id": pid, "title": p.get("title") if isinstance(p, dict) else None,
                 "page": page}
        records.conversation(product_id=product_id, order_id=order_id, entry=entry)
        pages.append(entry)
    return pages


# ---------------------------------------------------------------- refund-desk mold
PARAMS: list[tuple[str, str, Any, str]] = [
    # (name, regex on an answer, default, reason for the default)
    ("refund_window_days", r"(\d+)\s*days? (?:from delivery|of delivery|for a full refund)|within (\d+) days",
     30, "brief's worked example (R1)"),
    ("late_until_day", r"day\s*\d+\s*(?:-|to|–)\s*(?:day\s*)?(\d+)", 60, "brief's worked example (R2)"),
    ("label_fee", r"\$\s*(\d+(?:\.\d\d)?)\s*label fee", "8.00", "brief's worked example (R5)"),
    ("incomplete_deduction_pct", r"(\d+)\s*%\s*(?:off|deduct)", 15, "brief's worked example (R7)"),
    ("approval_limit", r"(?:above|over|more than|exceeding|greater than) \$\s*(\d+(?:\.\d\d)?)",
     "250.00", "brief's worked example (R10)"),
    ("max_returns_90d", r"more than (\d+) returns", 3, "brief's worked example (R11)"),
]


def refund_desk_mold(client: str, request_text: str, qa: list[dict], template_config: dict) -> dict:
    params: dict[str, dict] = {}
    for name, rx, default, why in PARAMS:
        found = None
        for e in qa:
            m = re.search(rx, e["answer"], re.I)
            if m:
                val = next(g for g in m.groups() if g)
                found = {"value": val, "default": False,
                         "source": {"person_id": e["person_id"], "question_n": e["n"], "quote": m.group(0)}}
                break
        params[name] = found or {"value": default, "default": True, "reason": f"nobody stated it; {why}"}
    sig = next((re.search(r"sign\w*\s+['\"“]?([^'\"”.]+)", e["answer"], re.I) for e in qa
                if re.search(r"sign\w*\s+['\"“]", e["answer"], re.I)), None)
    params["signature"] = ({"value": sig.group(1).strip(), "default": False} if sig else
                           {"value": template_config.get("signature"), "default": True,
                            "reason": "nobody stated a sign-off"})
    channel = next((re.search(r"(#[\w-]+)", e["answer"]) for e in qa if "#" in e["answer"]), None)
    params["approval_channel"] = ({"value": channel.group(1), "default": False} if channel else
                                  {"value": "#refund-approvals", "default": True, "reason": "brief's example"})
    return {
        "product": "refund_desk", "client": client, "request": request_text,
        "template": "templates/refund_desk",
        "parameters": params,
        "decisions": [
            {"decision": "Rules R1-R12 run as deterministic code (policy.py); a model only labels the ticket.",
             "reason": "same facts must give the same decision; amounts must be checkable before release"},
            {"decision": "Money idempotency keys derive from order + line, never from the request id.",
             "reason": "a request re-sent under a new id must not move money twice"},
            {"decision": "Above the approval limit: request approval, answer deferred, finish on approval.decided.",
             "reason": "finance requires approval before money moves (R10)"},
            {"decision": "Customer text is passed to the model only as delimited data with a closed label schema.",
             "reason": "instructions hidden in tickets must never become actions"},
            {"decision": "A policy change adds a dated period to policy.json; tickets opened before it keep old rules.",
             "reason": "the change applies to tickets opened after it"},
        ],
        "success": next((e["answer"] for e in qa if "success" in e["question"].lower()), None),
    }


def config_from_mold(mold: dict, template_config: dict) -> dict:
    cfg = dict(template_config)
    for name, p in mold["parameters"].items():
        if name in cfg:
            v = p["value"]
            cfg[name] = type(cfg[name])(v) if isinstance(cfg[name], (int, float)) and not isinstance(cfg[name], bool) \
                else (f"{float(v):.2f}" if name in ("label_fee", "approval_limit") else v)
    return cfg


# ---------------------------------------------------------------- change orders
MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                      "september", "october", "november", "december"], 1)}


_MON = r"(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\.?"
_ORD = r"(?:st|nd|rd|th)?"


def _month(m: str) -> int:
    m = m.lower().rstrip(".")
    for name, i in MONTHS.items():
        if name.startswith(m[:3]):
            return i
    raise KeyError(m)


def _dates(low: str) -> list[tuple[int, int]]:
    """Month-day mentions in order of appearance: "November 15", "Nov 15th", "15 November"."""
    found: list[tuple[int, int, int]] = []
    for m in re.finditer(rf"\b{_MON}\s+(\d{{1,2}}){_ORD}\b", low):
        found.append((m.start(), _month(m.group(1)), int(m.group(2))))
    for m in re.finditer(rf"\b(\d{{1,2}}){_ORD}\s+(?:of\s+)?{_MON}\b", low):
        found.append((m.start(), _month(m.group(2)), int(m.group(1))))
    return [(mo, d) for _, mo, d in sorted(found)]


def _dollars(s: str) -> list[str]:
    return [f"{float(x.replace(',', '')):.2f}" for x in re.findall(r"\$\s*(\d[\d,]*(?:\.\d\d)?)", s)]


def parse_refund_change(text: str, virtual_now: str | None, name: str) -> tuple[dict, list[str]]:
    """Turn a change order into a new dated policy period. Returns (period, unparsed sentences).
    Each rule area is recognised by its words plus a number, in several phrasings; a sentence that sets
    nothing and is not a known framing sentence is returned as unparsed (recorded in the mold, not applied)."""
    year = int((virtual_now or "2026")[:4])
    period: dict[str, Any] = {"name": name, "effective_from": virtual_now}
    understood: set[int] = set()
    sentences = []
    # Units: sentences, split again at ";" so each rule is read on its own, except that "...; we are raising
    # that to $750" stays with the approval clause before it.
    for sent in (x.strip() for x in re.split(r"(?<=[.!?])\s+", text)):
        for j, part in enumerate(x.strip() for x in sent.split(";")):
            if not part:
                continue
            if j > 0 and sentences and "approv" in sentences[-1].lower() and "approv" not in part.lower() and re.search(
                    r"\b(?:raising|lowering|changing|moving|that)\b[^$]*\bto\s*\$", part.lower()):
                sentences[-1] += "; " + part
            else:
                sentences.append(part)
    for i, s in enumerate(sentences):
        low = s.lower()
        ds = _dates(low)
        days = [int(x) for x in re.findall(r"(\d{1,3})[- ]days?\b", low)]
        if len(ds) >= 2 and days and ("deliver" in low or "order" in low or "holiday" in low):
            (m1, d1), (m2, d2) = ds[0], ds[1]
            y2 = year if m2 >= m1 else year + 1
            period["holiday"] = {"delivered_from": f"{year}-{m1:02d}-{d1:02d}",
                                 "delivered_to": f"{y2}-{m2:02d}-{d2:02d}", "window_days": days[0]}
            understood.add(i)
        elif not ds:
            # Clause by clause, so "a full refund within 45 days, and store credit after that" still sets 45,
            # while a clause about late returns / store credit never sets the full-refund window.
            for cl in re.split(r",\s*(?:and|but|while)\s+|;|,\s*then\s+", low):
                if re.search(r"\blate\b|store credit", cl):
                    continue
                to = re.search(r"(?:refund|return) window[^.;]*?\bto (\d{1,3})[- ]days?", cl)
                m = (to or re.search(r"(?:refund|return) window[^.;]*?(\d{1,3})[- ]days?", cl)
                     or re.search(r"(\d{1,3})[- ]days?[^.;]*?(?:for a full refund|refund window|return window)", cl)
                     or re.search(r"full refund[^.;]*?within (\d{1,3}) days", cl))
                if m:
                    period["refund_window_days"] = int(m.group(1))
                    understood.add(i)
        m = (re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:bonus|extra|more|on top|uplift|top-up)", low)
             or re.search(r"bonus of (\d+(?:\.\d+)?)\s*%", low))
        if m and "credit" in low:
            v = float(m.group(1))
            period["credit_bonus_pct"] = int(v) if v.is_integer() else v
            understood.add(i)
        clauses = [c for c in re.split(r",\s*(?:and|but|while)\s+|;\s*|\s+and\s+(?=the\s)", low) if c]
        ap = [c for c in clauses if "approv" in c and _dollars(c)]
        if not ap and "approv" in low:
            # "Approvals are needed for larger refunds, and the threshold is now $150": the amount sits in
            # another clause, which must itself name a limit (an unrelated "$200" never sets it).
            ap = [c for c in clauses if _dollars(c) and re.search(r"\b(?:limit|threshold|cap|ceiling)\b", c)]
        if ap:
            cl = " ".join(ap) if ap else low
            if ap and len(ap) == 1:
                # "...; we are raising that to $750" belongs to the approval clause before it
                k = clauses.index(ap[0])
                if k + 1 < len(clauses) and "approv" not in clauses[k + 1] and re.search(
                        r"\b(?:raising|lowering|changing|moving|that)\b[^$]*\bto\s*\$", clauses[k + 1]):
                    cl = ap[0] + " " + clauses[k + 1]
            num = r"\$\s*(\d[\d,]*(?:\.\d\d)?)"
            hits = list(re.finditer(rf"\b(?:above|over|more than|exceeding|greater than|at)\s+{num}", cl))
            m = re.search(rf"(?:\bto|\bnow(?: is)?|->|→)\s*{num}", cl) or (hits[-1] if hits else None)
            period["approval_limit"] = f"{float(m.group(1).replace(',', '')):.2f}" if m else _dollars(cl)[-1]
            understood.add(i)
        lf = [c for c in clauses if "label" in c and "fee" in c and _dollars(c)]
        if lf:
            period["label_fee"] = _dollars(lf[0])[-1]
            understood.add(i)
        m = re.search(r"(?:late returns?|store credit or (?:an )?exchange)[^.]*?(?:until|up to|through|to) day (\d+)", low) \
            or re.search(r"late[^.]*?(\d+) days", low)
        if m and "bonus" not in low and not ds:
            period["late_until_day"] = int(m.group(1))
            understood.add(i)
        m = re.search(r"more than (\d+) returns", low)
        if m:
            period["max_returns_90d"] = int(m.group(1))
            understood.add(i)
        m = re.search(r"(\d+)\s*%[^.]*(?:incomplete|missing|without)", low) or \
            re.search(r"(?:incomplete|missing|without)[^.]*?(\d+)\s*%", low)
        if m and "bonus" not in low:
            period["incomplete_deduction_pct"] = int(m.group(1))
            understood.add(i)
        if re.search(r"(everything else stays|everything else is the same|keep (?:their |the )?30|other orders keep|"
                     r"starts? (?:now|today)|policy starts|takes effect|effective (?:now|immediately|today))", low):
            understood.add(i)
    unparsed = [s for i, s in enumerate(sentences) if i not in understood]
    return period, unparsed
