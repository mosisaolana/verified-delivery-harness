"""Copy each delivery's FINAL outcome out of the harness's database into deliveries/outcomes/<run>.jsonl.

    python scripts/export_delivery_outcomes.py [--db .work/harness.db] [--run <run id> ...]

deliveries/<run>.jsonl holds the first answer Sim Hours got. A delivery answered "deferred" keeps running in the
background (traffic.py `_retry_later`), and what finally happened is only in the harness database. This export puts
it in the repository so RESULTS.md can count it. No payloads or customer text are copied: request id, kind, status,
version, summary, times.
"""
import argparse
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=str(ROOT / ".work" / "harness.db"))
ap.add_argument("--run", action="append", help="only these runs (default: every run in the database)")
a = ap.parse_args()
src = Path(a.db)
with tempfile.TemporaryDirectory() as tmp:  # read a copy (with its -wal), never the live file
    for suffix in ("", "-wal", "-shm"):
        if Path(str(src) + suffix).exists():
            shutil.copy(str(src) + suffix, Path(tmp) / (src.name + suffix))
    con = sqlite3.connect(str(Path(tmp) / src.name))
    rows = con.execute("SELECT request_id, product_id, run_id, kind, status, served_by_version, summary, received_at, "
                       "answered_at FROM deliveries WHERE run_id IS NOT NULL ORDER BY received_at").fetchall()
    con.close()
by_run: dict[str, list[dict]] = {}
for rid, pid, run, kind, status, ver, summary, rec, ans in rows:
    if a.run and run not in a.run:
        continue
    by_run.setdefault(run, []).append({
        "request_id": rid.split("|", 1)[1] if "|" in rid else rid, "product_id": pid, "kind": kind,
        "status": status, "served_by_version": ver, "summary": (summary or "")[:300],
        "finished_later": (summary or "").startswith("finished later"),
        "gave_up": (summary or "").startswith("gave up"),
        "seconds_to_final": round(ans - rec, 3) if ans and rec else None})
out = ROOT / "deliveries" / "outcomes"
out.mkdir(parents=True, exist_ok=True)
for run, ds in by_run.items():
    (out / f"{run}.jsonl").write_text("".join(json.dumps(d, sort_keys=True) + "\n" for d in ds), encoding="utf-8")
    print(f"{run}: {len(ds)} deliveries -> {out / (run + '.jsonl')}")
