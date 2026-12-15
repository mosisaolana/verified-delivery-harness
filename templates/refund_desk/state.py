"""Durable app state, shared by every running version of the app (APP_STATE_DB).

Tables:
  decisions  one row per (order, items): the plan and what has been done, so a
             ticket sent again (even under a new id) gets the same decision and
             moves no money twice.
  approvals  approval requests waiting for approval.decided.
  events     event_ids already processed (duplicate approval.decided -> no-op).
  intents    cached ticket readings (same text -> same labels).
  model_calls tokens and time per model call (cost per delivery).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
  decision_key TEXT PRIMARY KEY, ticket_id TEXT, order_id TEXT, plan_json TEXT, facts_json TEXT,
  state TEXT, policy_period TEXT, version TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS tickets (
  ticket_id TEXT PRIMARY KEY, decision_key TEXT, outcome TEXT, status TEXT, summary TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS approvals (
  approval_id TEXT PRIMARY KEY, decision_key TEXT, ticket_id TEXT, amount TEXT, state TEXT,
  event_id TEXT, created_at REAL, decided_at REAL);
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, kind TEXT, result_json TEXT, at REAL);
CREATE TABLE IF NOT EXISTS intents (cache_key TEXT PRIMARY KEY, result_json TEXT);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
  seconds REAL, version TEXT, at REAL);
"""


class State:
    def __init__(self, path: str, version: str = "dev"):
        self.version = version
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def _one(self, sql, args=()):
        with self.lock:
            r = self.db.execute(sql, args).fetchone()
        return dict(r) if r else None

    def _exec(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).rowcount

    # decisions
    def get_decision(self, key: str):
        d = self._one("SELECT * FROM decisions WHERE decision_key=?", (key,))
        if d:
            d["plan"] = json.loads(d["plan_json"])
        return d

    def put_decision(self, key, ticket_id, order_id, plan: dict, facts: dict, state: str, period: str):
        now = time.time()
        self._exec("""INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(decision_key) DO UPDATE SET plan_json=excluded.plan_json,
                      facts_json=excluded.facts_json, state=excluded.state, ticket_id=excluded.ticket_id,
                      policy_period=excluded.policy_period, version=excluded.version, updated_at=excluded.updated_at""",
                   (key, ticket_id, order_id, json.dumps(plan), json.dumps(facts), state, period, self.version,
                    now, now))

    def set_decision_state(self, key: str, state: str):
        self._exec("UPDATE decisions SET state=?, updated_at=? WHERE decision_key=?", (state, time.time(), key))

    def set_ticket(self, ticket_id, decision_key, outcome, status, summary):
        self._exec("""INSERT INTO tickets VALUES (?,?,?,?,?,?) ON CONFLICT(ticket_id) DO UPDATE SET
                      decision_key=excluded.decision_key, outcome=excluded.outcome, status=excluded.status,
                      summary=excluded.summary, updated_at=excluded.updated_at""",
                   (ticket_id, decision_key, outcome, status, summary, time.time()))

    def get_ticket(self, ticket_id):
        return self._one("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,))

    # approvals
    def add_approval(self, approval_id, decision_key, ticket_id, amount):
        self._exec("INSERT OR IGNORE INTO approvals VALUES (?,?,?,?,?,?,?,?)",
                   (approval_id, decision_key, ticket_id, amount, "pending", None, time.time(), None))

    def get_approval(self, approval_id):
        return self._one("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))

    def approval_for_ticket(self, ticket_id):
        return self._one("SELECT * FROM approvals WHERE ticket_id=? ORDER BY created_at DESC", (ticket_id,))

    def approval_for_decision(self, decision_key):
        return self._one("SELECT * FROM approvals WHERE decision_key=? ORDER BY created_at DESC", (decision_key,))

    def decide_approval(self, approval_id, state, event_id) -> bool:
        """Move pending -> approved/rejected once. Returns False if it was already decided."""
        n = self._exec("UPDATE approvals SET state=?, event_id=?, decided_at=? WHERE approval_id=? AND state='pending'",
                       (state, event_id, time.time(), approval_id))
        return n == 1

    def ticket_for_order(self, order_id):
        r = self._one("SELECT ticket_id FROM decisions WHERE order_id=? ORDER BY updated_at DESC", (order_id,))
        return r["ticket_id"] if r else None

    def reopen_approval(self, approval_id) -> None:
        self._exec("UPDATE approvals SET state='pending', event_id=NULL, decided_at=NULL WHERE approval_id=?",
                   (approval_id,))

    # events
    def seen_event(self, event_id):
        r = self._one("SELECT result_json FROM events WHERE event_id=?", (event_id,))
        return json.loads(r["result_json"]) if r else None

    def record_event(self, event_id, kind, result):
        self._exec("INSERT OR IGNORE INTO events VALUES (?,?,?,?)", (event_id, kind, json.dumps(result), time.time()))

    # intents / model
    def get_intent(self, key):
        r = self._one("SELECT result_json FROM intents WHERE cache_key=?", (key,))
        return json.loads(r["result_json"]) if r else None

    def put_intent(self, key, result):
        self._exec("INSERT OR IGNORE INTO intents VALUES (?,?)", (key, json.dumps(result)))

    def log_model_call(self, ticket_id, model, tin, tout, seconds):
        self._exec("INSERT INTO model_calls (ticket_id, model, tokens_in, tokens_out, seconds, version, at) "
                   "VALUES (?,?,?,?,?,?,?)", (ticket_id, model, tin, tout, seconds, self.version, time.time()))
