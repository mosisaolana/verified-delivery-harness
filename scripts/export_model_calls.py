"""Copy the apps' own model calls (per ticket) out of their state databases into model_calls/<run>.jsonl, so the
cost per delivery in RESULTS.md has a file behind it in this repository.

    python scripts/export_model_calls.py --run <run id> --db .work/state/<product>-<hash>.db [--product halden-trail]

The state DB holds no tokens or secrets: ticket id, model, token counts, seconds, version, time.
"""
import argparse
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ap = argparse.ArgumentParser()
ap.add_argument("--run", required=True)
ap.add_argument("--db", required=True)
ap.add_argument("--product", default="halden-trail")
a = ap.parse_args()
src = Path(a.db)
with tempfile.TemporaryDirectory() as tmp:  # read a copy (with its -wal), never the live file
    for suffix in ("", "-wal", "-shm"):
        if Path(str(src) + suffix).exists():
            shutil.copy(str(src) + suffix, Path(tmp) / (src.name + suffix))
    con = sqlite3.connect(str(Path(tmp) / src.name))
    rows = con.execute("SELECT ticket_id, model, tokens_in, tokens_out, seconds, version, at FROM model_calls ORDER BY id").fetchall()
    con.close()
out = ROOT / "model_calls" / f"{a.run}.jsonl"
out.parent.mkdir(exist_ok=True)
with open(out, "w", encoding="utf-8") as f:
    for t, m, ti, to, s, v, at in rows:
        f.write(json.dumps({"run_id": a.run, "product_id": a.product, "ticket_id": t, "model": m, "tokens_in": ti,
                            "tokens_out": to, "seconds": round(s or 0, 3), "version": v, "at": at}) + "\n")
print(f"{len(rows)} model calls -> {out}")
