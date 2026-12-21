"""Durable state shared by every version of the app (APP_STATE_DB): key-value records,
processed events, cached readings and model-call accounting."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT, at REAL);
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, result_json TEXT, at REAL);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id TEXT, model TEXT, tokens_in INTEGER, tokens_out INTEGER,
  seconds REAL, version TEXT, at REAL);
"""


def _dumps(v: Any) -> str:
    """JSON for stored values. Larkspur run 9: a handler stored a frame Day (a date), and 15 deliveries crashed
    with "Object of type Day is not JSON serializable". Dates and times are stored as ISO text."""
    return json.dumps(v, default=lambda o: o.isoformat() if hasattr(o, "isoformat") else str(o))


class State:
    def __init__(self, path: str, version: str = "dev"):
        self.version = version
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)

    def get(self, k: str, default: Any = None) -> Any:
        with self.lock:
            r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k: str, v: Any) -> None:
        with self.lock:
            self.db.execute("INSERT INTO kv VALUES (?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, at=excluded.at",
                            (k, _dumps(v), time.time()))

    def put_if_absent(self, k: str, v: Any) -> bool:
        """Atomically claim a key. True if this call stored it (use for once-only steps)."""
        with self.lock:
            return self.db.execute("INSERT OR IGNORE INTO kv VALUES (?,?,?)", (k, _dumps(v), time.time())).rowcount == 1

    def seen_event(self, event_id: str):
        with self.lock:
            r = self.db.execute("SELECT result_json FROM events WHERE event_id=?", (event_id,)).fetchone()
        return json.loads(r[0]) if r else None

    def record_event(self, event_id: str, result: dict) -> None:
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?)", (event_id, _dumps(result), time.time()))

    def log_model_call(self, ref, model, tin, tout, seconds):
        with self.lock:
            self.db.execute("INSERT INTO model_calls (ticket_id, model, tokens_in, tokens_out, seconds, version, at) "
                            "VALUES (?,?,?,?,?,?,?)", (ref, model, tin, tout, seconds, self.version, time.time()))
