#!/usr/bin/env python3
"""Feed the archived 480m records into the beszel-archive hub's database.

Reads <BESZEL_ARCHIVE_ROOT>/archive/*.jsonl (written by export-480m.py) and
inserts every record the archive hub does not have yet, keyed by the original
record id, so re-runs are no-ops. Each system named in the archive gets a
`systems` row on first sight, created as *paused* so the hub never tries to
poll an agent for it, and attached to every user of the archive hub so it is
visible under PocketBase's access rules.

Writes straight into the SQLite file while the hub runs (WAL mode, busy
timeout) — PocketBase reads records from the DB on every API call, so charts
pick the new rows up on the next page load. Refuses to run until the first
user has been created in the archive hub UI, because a system without a user
would be invisible there.

Also writes its outcome to beszel_data/archive-refresh/result, which the
hub's "Refresh archive" button waits for (see archive_refresh.go in the patch).
"""
import json
import os
import pathlib
import sqlite3
import sys
import traceback
import urllib.request

ROOT = pathlib.Path(os.environ["BESZEL_ARCHIVE_ROOT"])
NTFY_URL = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")

ARCHIVE_DIR = ROOT / "archive"
SOURCES = {
    "system_stats": ARCHIVE_DIR / "system_stats-480m.jsonl",
    "container_stats": ARCHIVE_DIR / "container_stats-480m.jsonl",
}
DB = ROOT / "beszel_data" / "data.db"
RESULT_FILE = ROOT / "beszel_data" / "archive-refresh" / "result"


def notify_failure(text):
    """Best-effort push to ntfy; silently skipped when no token is configured."""
    if not (NTFY_URL and NTFY_TOKEN):
        return
    try:
        req = urllib.request.Request(
            NTFY_URL, data=text.encode(), method="POST",
            headers={"Authorization": f"Bearer {NTFY_TOKEN}",
                     "Title": "Beszel archive import FAILED", "Priority": "high", "Tags": "warning"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # notification is best effort
        print(f"ntfy notify failed: {e}", file=sys.stderr)


def write_result(text):
    """Hand the outcome to the hub's refresh endpoint; harmless when nobody is waiting."""
    try:
        RESULT_FILE.parent.mkdir(parents=True, exist_ok=True)
        RESULT_FILE.write_text(text + "\n")
    except OSError as e:
        print(f"could not write result file: {e}", file=sys.stderr)


def read_jsonl(path):
    if not path.exists():
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def ensure_system(db, name, user_ids, latest_stats):
    row = db.execute("SELECT id FROM systems WHERE name = ?", (name,)).fetchone()
    if row:
        return row[0]
    # info drives the home-page table (cpu / mem % / disk %, agent version)
    info = {"v": "0.19.0", "cpu": latest_stats.get("cpu", 0), "mp": latest_stats.get("mp", 0),
            "dp": latest_stats.get("dp", 0)}
    db.execute(
        "INSERT INTO systems (name, host, port, status, users, info, created, updated) "
        "VALUES (?, 'archive', '0', 'paused', ?, ?, datetime('now'), datetime('now'))",
        (name, json.dumps(user_ids), json.dumps(info)),
    )
    return db.execute("SELECT id FROM systems WHERE name = ?", (name,)).fetchone()[0]


def main():
    db = sqlite3.connect(DB, timeout=30)
    db.execute("PRAGMA busy_timeout = 30000")
    user_ids = [r[0] for r in db.execute("SELECT id FROM users")]
    if not user_ids:
        raise SystemExit("archive hub has no user yet — open it in a browser, create one, then re-run")

    summary = []
    with db:
        for table, path in SOURCES.items():
            records = read_jsonl(path)
            if not records:
                summary.append(f"{table}: archive empty")
                continue
            latest = {}
            for r in records:
                if isinstance(r.get("stats"), dict):
                    latest[r["system"]] = r["stats"]
            system_ids = {name: ensure_system(db, name, user_ids, latest.get(name, {}))
                          for name in {r["system"] for r in records}}
            before = db.total_changes
            db.executemany(
                f"INSERT OR IGNORE INTO {table} (id, system, type, stats, created, updated) "
                "VALUES (?, ?, '480m', ?, ?, ?)",
                [(r["id"], system_ids[r["system"]], json.dumps(r["stats"], separators=(",", ":")),
                  r["created"], r["created"]) for r in records],
            )
            added = db.total_changes - before
            total = db.execute(f"SELECT count(*) FROM {table} WHERE type = '480m'").fetchone()[0]
            summary.append(f"{table}: +{added} imported, {total} in archive hub, {len(records)} in jsonl")
    db.close()
    line = " | ".join(summary)
    print(line)
    write_result(line)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        print(e, file=sys.stderr)
        write_result(f"FAILED: {e}")
        notify_failure(f"beszel-archive import: {e}")
        sys.exit(1)
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        write_result(f"FAILED: {err.strip().splitlines()[-1]}")
        notify_failure(f"beszel-archive import failed:\n{err.strip().splitlines()[-1]}")
        sys.exit(1)
