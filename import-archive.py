#!/usr/bin/env python3
"""Feed the archived records into the beszel-archive hub's database.

Reads the JSONL files written by export-tiers.py and inserts anything the
archive hub does not have yet, keyed by the original record id. Each system
named in the archive gets a `systems` row on first sight, created as *paused*
so the hub never tries to poll an agent for it, and attached to every user of
the archive hub so it is visible under PocketBase's access rules.

The files are append-only, so progress is a byte offset per file in
.import-state.json: each run parses only what was appended since last time.
That matters for the 1m tier, which adds ~1,440 lines a day per system and
table; re-reading the whole archive every 15 minutes would not scale.

Writes straight into the SQLite file while the hub runs (WAL, busy timeout);
PocketBase reads records from the DB on every API call, so charts pick the
new rows up on the next page load. Refuses to run until the first user has
been created in the archive hub UI, because a system without a user would be
invisible there. Also writes its outcome to beszel_data/archive-refresh/result,
which the hub's "Refresh archive" button waits for.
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
DB = ROOT / "beszel_data" / "data.db"
STATE_FILE = ROOT / "beszel_data" / ".import-state.json"
RESULT_FILE = ROOT / "beszel_data" / "archive-refresh" / "result"
TABLES = ("system_stats", "container_stats")
TIERS = ("1m", "20m", "480m")
BATCH = 5000

# spikes.jsonl holds one row per over-threshold temperature event, loaded as
# `type = spike` so the archive hub's spike log can query it. Beszel's own purge
# only knows its five real tiers, so these rows are never deleted.
SPIKES_FILE = ARCHIVE_DIR / "spikes.jsonl"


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


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (OSError, ValueError):
            print("state file unreadable, re-importing from the start", file=sys.stderr)
    return {}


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
    db = sqlite3.connect(DB, timeout=60)
    db.execute("PRAGMA busy_timeout = 60000")
    user_ids = [r[0] for r in db.execute("SELECT id FROM users")]
    if not user_ids:
        raise SystemExit("archive hub has no user yet — open it in a browser, create one, then re-run")

    state = load_state()
    system_ids = {}
    summary = []
    sources = [(t, f"{t}-{tier}.jsonl", tier) for t in TABLES for tier in TIERS]
    for table, filename, tier in sources:
        path = ARCHIVE_DIR / filename
        if not path.exists():
            continue
        key = path.name
        offset = state.get(key, 0)
        size = path.stat().st_size
        if offset > size:  # file was truncated or rebuilt — start over
            offset = 0
        if offset == size:
            continue

        added = 0
        with open(path) as f:
            f.seek(offset)
            batch = []
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                name = rec["system"]
                if name not in system_ids:
                    stats = rec["stats"] if isinstance(rec["stats"], dict) else {}
                    system_ids[name] = ensure_system(db, name, user_ids, stats)
                batch.append((rec["id"], system_ids[name], tier,
                              json.dumps(rec["stats"], separators=(",", ":")),
                              rec["created"], rec["created"]))
                if len(batch) >= BATCH:
                    added += flush(db, table, batch)
                    batch = []
            added += flush(db, table, batch)
            state[key] = f.tell()
        total = db.execute(
            f"SELECT count(*) FROM {table} WHERE type = ?", (tier,)).fetchone()[0]
        summary.append(f"{tier}/{table.split('_')[0]} +{added} ({total})")
    spikes = sync_spikes(db, system_ids, user_ids)
    if spikes:
        summary.append(spikes)
    db.commit()
    db.close()

    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)

    line = " | ".join(summary) if summary else "nothing new"
    print(line)
    write_result(line)


def sync_spikes(db, system_ids, user_ids):
    """Make the hub's spike rows match spikes.jsonl. The file is small and can be
    rebuilt with another threshold, so it is compared in full on every run."""
    if not SPIKES_FILE.exists():
        return None
    with open(SPIKES_FILE) as f:
        events = {r["id"]: r for r in (json.loads(line) for line in f if line.strip())}
    known = {r[0] for r in db.execute("SELECT id FROM system_stats WHERE type = 'spike'")}
    for name in {r["system"] for r in events.values()} - system_ids.keys():
        system_ids[name] = ensure_system(db, name, user_ids, {})
    gone, new = known - events.keys(), events.keys() - known
    db.executemany("DELETE FROM system_stats WHERE id = ?", [(i,) for i in gone])
    db.executemany(
        "INSERT INTO system_stats (id, system, type, stats, created, updated) VALUES (?, ?, 'spike', ?, ?, ?)",
        [(i, system_ids[events[i]["system"]], json.dumps(events[i]["stats"], separators=(",", ":")),
          events[i]["created"], events[i]["created"]) for i in new])
    db.commit()
    return f"spikes +{len(new)} -{len(gone)} ({len(events)})" if new or gone else None


def flush(db, table, batch):
    if not batch:
        return 0
    before = db.total_changes
    db.executemany(
        f"INSERT OR IGNORE INTO {table} (id, system, type, stats, created, updated) "
        "VALUES (?, ?, ?, ?, ?, ?)", batch)
    db.commit()
    return db.total_changes - before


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
