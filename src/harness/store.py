"""SQLite state for the harness: orders, products/versions, deliveries.

One small file on local disk (HARNESS_WORKDIR/harness.db). SQLite is enough:
the harness is one process, and every write is a single short transaction.
World tokens live here too, so the file is never committed (see .gitignore).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    run_id        TEXT,
    kind          TEXT NOT NULL,          -- new_product | change
    product_id    TEXT,
    client_name   TEXT,
    request_text  TEXT,
    world_json    TEXT,                   -- {mcp_url, factory_token, app_token, expires_at}
    virtual_now   TEXT,
    gateway_json  TEXT,                   -- optional metered model service
    state         TEXT NOT NULL,          -- queued|discovering|building|testing|deploying|live|failed
    stage         TEXT,
    note          TEXT,
    release_json  TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    product_id    TEXT NOT NULL,
    version       TEXT NOT NULL,
    commit_sha    TEXT,
    port          INTEGER,
    state         TEXT NOT NULL,          -- starting|healthy|live|draining|stopped|failed
    order_id      TEXT,
    run_id        TEXT,
    created_at    REAL NOT NULL,
    live_at       REAL,
    PRIMARY KEY (product_id, version)
);
CREATE TABLE IF NOT EXISTS products (
    product_id    TEXT PRIMARY KEY,
    live_version  TEXT,
    run_id        TEXT,
    updated_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_replies (
    webhook_id  TEXT PRIMARY KEY,         -- Sim Hours' message id; a retry re-sends the same one
    tool        TEXT,
    body        TEXT NOT NULL,            -- the first JSON-RPC answer, returned again on a retry
    created_at  REAL NOT NULL,
    repeats     INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deliveries (
    request_id        TEXT PRIMARY KEY,   -- idempotency key of the traffic channel
    product_id        TEXT,
    run_id            TEXT,
    kind              TEXT,
    virtual_now       TEXT,
    payload_json      TEXT,
    status            TEXT,               -- in_progress|handled|deferred|rejected
    served_by_version TEXT,
    summary           TEXT,
    received_at       REAL NOT NULL,
    answered_at       REAL,
    repeats           INTEGER NOT NULL DEFAULT 0
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    # ---- helpers -------------------------------------------------------
    def _one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    def _exec(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # ---- webhook retries ----------------------------------------------
    def webhook_reply(self, webhook_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM webhook_replies WHERE webhook_id=?", (webhook_id,))
        if row:
            self._exec("UPDATE webhook_replies SET repeats=repeats+1 WHERE webhook_id=?", (webhook_id,))
        return row

    def save_webhook_reply(self, webhook_id: str, tool: str, body: str) -> None:
        import time
        self._exec("INSERT OR IGNORE INTO webhook_replies(webhook_id, tool, body, created_at) VALUES (?,?,?,?)",
                   (webhook_id, tool, body, time.time()))

    # ---- orders --------------------------------------------------------
    def insert_order_if_new(self, o: dict[str, Any]) -> bool:
        """Insert; return False if order_id already exists (same order_id twice = one order)."""
        now = time.time()
        n = self._exec(
            """INSERT OR IGNORE INTO orders (order_id, run_id, kind, product_id, client_name,
               request_text, world_json, virtual_now, gateway_json, state, stage, note,
               created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (o["order_id"], o.get("run_id"), o["kind"], o.get("product_id"), o.get("client_name"),
             o.get("request_text"), json.dumps(o.get("world") or {}), o.get("virtual_now"),
             json.dumps(o.get("model_gateway")) if o.get("model_gateway") else None,
             "queued", "accepted", "order accepted", now, now),
        )
        return n == 1

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM orders WHERE order_id=?", (order_id,))

    def update_order(self, order_id: str, **fields: Any) -> None:
        if "release" in fields:
            fields["release_json"] = json.dumps(fields.pop("release"))
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE orders SET {cols} WHERE order_id=?", (*fields.values(), order_id))

    # ---- products / versions --------------------------------------------
    def upsert_version(self, product_id: str, version: str, **fields: Any) -> None:
        now = time.time()
        self._exec(
            "INSERT OR IGNORE INTO versions (product_id, version, state, created_at) VALUES (?,?,?,?)",
            (product_id, version, fields.get("state", "starting"), now),
        )
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE versions SET {cols} WHERE product_id=? AND version=?",
                       (*fields.values(), product_id, version))

    def product_for_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM products WHERE run_id=? ORDER BY updated_at DESC", (run_id,))
        if row:
            return row
        o = self._one("SELECT product_id FROM orders WHERE run_id=? AND kind='new_product' ORDER BY created_at DESC",
                      (run_id,))
        return {"product_id": o["product_id"]} if o else None

    def run_secrets(self) -> list[tuple[str, str]]:
        """(run_id, secret) for every secret a run's world gave us (webhook_secret, inbound_secret), newest first.
        Over HTTPS, Sim Hours signs a run's webhooks with these, not with the endpoint secret."""
        out = []
        for o in self._all("SELECT run_id, world_json FROM orders WHERE run_id IS NOT NULL ORDER BY created_at DESC"):
            try:
                w = json.loads(o.get("world_json") or "{}")
            except ValueError:
                continue
            for k in ("webhook_secret", "inbound_secret"):
                if w.get(k) and (o["run_id"], w[k]) not in out:
                    out.append((o["run_id"], w[k]))
        return out

    def get_version(self, product_id: str, version: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM versions WHERE product_id=? AND version=?", (product_id, version))

    def versions(self, product_id: str) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM versions WHERE product_id=? ORDER BY created_at", (product_id,))

    def set_live(self, product_id: str, version: str, run_id: str | None) -> None:
        now = time.time()
        self._exec(
            """INSERT INTO products (product_id, live_version, run_id, updated_at) VALUES (?,?,?,?)
               ON CONFLICT(product_id) DO UPDATE SET live_version=excluded.live_version,
               run_id=COALESCE(excluded.run_id, products.run_id), updated_at=excluded.updated_at""",
            (product_id, version, run_id, now),
        )

    def get_product(self, product_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM products WHERE product_id=?", (product_id,))

    # ---- deliveries ----------------------------------------------------
    def claim_delivery(self, d: dict[str, Any]) -> dict[str, Any] | None:
        """Insert an in_progress row. Return None if we claimed it, else the existing row."""
        n = self._exec(
            """INSERT OR IGNORE INTO deliveries (request_id, product_id, run_id, kind, virtual_now,
               payload_json, status, received_at) VALUES (?,?,?,?,?,?,?,?)""",
            (d["request_id"], d.get("product_id"), d.get("run_id"), d.get("kind"), d.get("virtual_now"),
             json.dumps(d.get("payload")), "in_progress", time.time()),
        )
        if n == 1:
            return None
        self._exec("UPDATE deliveries SET repeats = repeats + 1 WHERE request_id=?", (d["request_id"],))
        return self._one("SELECT * FROM deliveries WHERE request_id=?", (d["request_id"],))

    def finish_delivery(self, request_id: str, status: str, version: str | None, summary: str) -> None:
        self._exec(
            "UPDATE deliveries SET status=?, served_by_version=?, summary=?, answered_at=? WHERE request_id=?",
            (status, version, summary, time.time(), request_id),
        )

    def release_claim(self, request_id: str) -> None:
        """Forget an in_progress claim that never produced an answer (so a retry can run it)."""
        self._exec("DELETE FROM deliveries WHERE request_id=? AND status='in_progress'", (request_id,))

    def deliveries(self, run_id: str | None = None) -> list[dict[str, Any]]:
        if run_id:
            return self._all("SELECT * FROM deliveries WHERE run_id=? ORDER BY received_at", (run_id,))
        return self._all("SELECT * FROM deliveries ORDER BY received_at")
