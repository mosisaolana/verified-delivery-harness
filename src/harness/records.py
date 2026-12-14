"""Append-only records the rubric reads: ledger/, conversations/, deliveries/, RELEASES.

Every figure in RESULTS.md is computed from these files by scripts/results.py,
never typed by hand. Each line is one JSON object, written once.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_lock = threading.Lock()


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Records:
    def __init__(self, root: Path):
        self.root = root

    def _append(self, rel: str, obj: dict[str, Any]) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(obj, ensure_ascii=False, sort_keys=True)
        with _lock, open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    # One ledger line per stage run.
    def stage(self, *, product_id: str, order_id: str, run_id: str | None, stage: str, harness: str,
              model: str | None, started: float, outcome: str, tokens_in: int = 0, tokens_out: int = 0,
              cost_usd: float = 0.0, commit: str | None = None, notes: str = "") -> None:
        self._append(f"ledger/{product_id}.jsonl", {
            "ts": utc_now(), "product_id": product_id, "order_id": order_id, "run_id": run_id,
            "stage": stage, "harness": harness, "model": model, "tokens_in": tokens_in,
            "tokens_out": tokens_out, "cost_usd": round(cost_usd, 6),
            "time_s": round(time.time() - started, 3), "outcome": outcome, "commit": commit,
            "notes": notes,
        })

    # One line per question and answer (and the brief), per order.
    def conversation(self, *, product_id: str, order_id: str, entry: dict[str, Any]) -> None:
        self._append(f"conversations/{product_id}/{order_id}.jsonl", {"ts": utc_now(), **entry})

    # One line per delivery answered, per run.
    def delivery(self, *, run_id: str | None, entry: dict[str, Any]) -> None:
        self._append(f"deliveries/{run_id or 'no-run'}.jsonl", {"ts": utc_now(), **entry})

    def release(self, entry: dict[str, Any]) -> None:
        self._append("releases.jsonl", {"ts": utc_now(), **entry})
