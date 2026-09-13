#!/usr/bin/env python3
"""Archive Beszel's 480m (8-hour average) records before the hub deletes them.

Beszel keeps the 480m tier for 30 days, then it is gone. This copies every
480m row from system_stats and container_stats into append-only JSONL files
under <BESZEL_ARCHIVE_ROOT>/archive/, deduplicated by record id, so the
long-term history survives. Run daily by beszel-archive.timer; a failure is
posted to ntfy (if NTFY_TOKEN is set) so it cannot silently miss a month.

Reads from an online-backup snapshot of the live data.db rather than the live
file, so the hub's writes are never blocked and the read is consistent under
WAL. Configuration comes from the environment (see beszel-archive.env).
"""
import json
import os
import pathlib
import pwd
import sqlite3
import sys
import tempfile
import traceback
import urllib.request

DB = os.environ["BESZEL_LIVE_DB"]
ROOT = pathlib.Path(os.environ["BESZEL_ARCHIVE_ROOT"])
OWNER = os.environ.get("BESZEL_ARCHIVE_OWNER", "")
NTFY_URL = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")

OUT_DIR = ROOT / "archive"
TABLES = {
    "system_stats": OUT_DIR / "system_stats-480m.jsonl",
    "container_stats": OUT_DIR / "container_stats-480m.jsonl",
}
TIER = "480m"


def notify_failure(text):
    """Best-effort push to ntfy; silently skipped when no token is configured."""
    if not (NTFY_URL and NTFY_TOKEN):
        return
    try:
        req = urllib.request.Request(
            NTFY_URL, data=text.encode(), method="POST",
            headers={"Authorization": f"Bearer {NTFY_TOKEN}",
                     "Title": "Beszel archive FAILED", "Priority": "high", "Tags": "warning"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # notification is best effort
        print(f"ntfy notify failed: {e}", file=sys.stderr)


def load_seen_ids(path):
    seen = set()
    if path.exists():
        with open(path) as f:
            for line in f:
                if line.strip():
                    seen.add(json.loads(line)["id"])
    return seen


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        snap_path = os.path.join(td, "snapshot.db")
        src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        snap = sqlite3.connect(snap_path)
        src.backup(snap)
        src.close()
        snap.row_factory = sqlite3.Row

        names = {r["id"]: r["name"] for r in snap.execute("SELECT id, name FROM systems")}
        summary = []
        for table, out in TABLES.items():
            seen = load_seen_ids(out)
            rows = snap.execute(
                f"SELECT id, system, created, stats FROM {table} WHERE type = ? ORDER BY created",
                (TIER,),
            ).fetchall()
            new = [r for r in rows if r["id"] not in seen]
            with open(out, "a") as f:
                for r in new:
                    f.write(json.dumps({
                        "id": r["id"],
                        "created": r["created"],
                        "system": names.get(r["system"], r["system"]),
                        "stats": json.loads(r["stats"]) if r["stats"] else None,
                    }, separators=(",", ":")) + "\n")
            summary.append(f"{table}: +{len(new)} new, {len(seen) + len(new)} archived, {len(rows)} in db")
        snap.close()

    if OWNER:
        uid, gid = pwd.getpwnam(OWNER).pw_uid, pwd.getpwnam(OWNER).pw_gid
        for out in TABLES.values():
            os.chown(out, uid, gid)
            os.chmod(out, 0o644)
    print(" | ".join(summary))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        notify_failure(f"beszel-archive export failed:\n{err.strip().splitlines()[-1]}")
        sys.exit(1)
