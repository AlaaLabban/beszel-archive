#!/usr/bin/env python3
"""Archive Beszel records before the hub deletes them.

Beszel keeps each tier only as long as the chart that shows it: 1m for an
hour, 20m for a day, 480m for 30 days. This appends every new record of the
configured tiers to append-only JSONL files under <BESZEL_ARCHIVE_ROOT>/archive/.

Why 1m matters: temperatures are stored as a MEAN with no max alongside
(unlike cpu/memory, which carry cpum/mm), so a one-minute spike is erased by
averaging: a measured 87.25 C spike read as 59 C in the 10m record and 50 C
in the 20m one. Only the 1m tier holds the real value, and it
survives one hour, which is why this runs every 15 minutes.

Progress is tracked per (table, tier) in .export-state.json, so each run reads
only new rows and the JSONL files are never re-scanned — necessary once the
1m files reach hundreds of thousands of lines.

Reads the live database read-only. Under WAL a reader never blocks the hub's
writes, so no snapshot copy is made: at this frequency copying the whole DB
would add gigabytes of pointless SSD writes per day. Configuration comes from
the environment (see beszel-archive.env).
"""
import hashlib
import json
import os
import pathlib
import pwd
import sqlite3
import sys
import traceback
import urllib.request
from datetime import datetime, timezone

DB = os.environ["BESZEL_LIVE_DB"]
ROOT = pathlib.Path(os.environ["BESZEL_ARCHIVE_ROOT"])
OWNER = os.environ.get("BESZEL_ARCHIVE_OWNER", "")
NTFY_URL = os.environ.get("NTFY_URL", "")
NTFY_TOKEN = os.environ.get("NTFY_TOKEN", "")

OUT_DIR = ROOT / "archive"
STATE_FILE = OUT_DIR / ".export-state.json"
SPIKES_FILE = OUT_DIR / "spikes.jsonl"
TABLES = ("system_stats", "container_stats")
TIERS = ("1m", "20m", "480m")

# Spike log: temperatures are archived as means, so a short peak is invisible in
# any chart coarser than 1m. While exporting 1m rows we also record every run of
# consecutive over-threshold samples per sensor as one event, written to
# spikes.jsonl and imported as `type = spike` rows the UI can list.
SPIKE_THRESHOLD = float(os.environ.get("SPIKE_THRESHOLD_C") or 75)  # degrees C
SPIKE_GAP_SECONDS = 5 * 60  # samples further apart than this start a new event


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


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except (OSError, ValueError):
            print("state file unreadable, rebuilding from the JSONL files", file=sys.stderr)
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


def chown_archive():
    if OWNER:
        uid, gid = pwd.getpwnam(OWNER).pw_uid, pwd.getpwnam(OWNER).pw_gid
        for p in list(OUT_DIR.glob("*.jsonl")) + [STATE_FILE]:
            os.chown(p, uid, gid)


def seed_from_existing(path):
    """First run after the state file appears: resume from what is already archived."""
    last, ids = "", []
    if not path.exists():
        return {"last": last, "ids": ids}
    with open(path) as f:
        for line in f:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec["created"] > last:
                last, ids = rec["created"], [rec["id"]]
            elif rec["created"] == last:
                ids.append(rec["id"])
    return {"last": last, "ids": ids}


def parse_ts(value):
    """Beszel stores 'YYYY-MM-DD HH:MM:SS.mmmZ'."""
    return datetime.strptime(value[:23], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)


def spike_id(system, sensor, start):
    return hashlib.sha1(f"{system}|{sensor}|{start}".encode()).hexdigest()[:15]


def detect_spikes(records, open_events):
    """Fold over-threshold 1m samples into events. Returns (closed, still_open).

    `records` is [(created, system, temps)] in time order; `open_events` carries
    events still running from the previous invocation, keyed "system|sensor".
    """
    closed = []
    for created, system, temps in records:
        for sensor, value in (temps or {}).items():
            if not isinstance(value, (int, float)) or value < SPIKE_THRESHOLD:
                continue
            key = f"{system}|{sensor}"
            ev = open_events.get(key)
            if ev and (parse_ts(created) - parse_ts(ev["end"])).total_seconds() <= SPIKE_GAP_SECONDS:
                ev["end"] = created
                ev["peak"] = max(ev["peak"], value)
                ev["n"] += 1
            else:
                if ev:
                    closed.append(ev)
                open_events[key] = {"system": system, "sensor": sensor, "start": created,
                                    "end": created, "peak": value, "n": 1}
    return closed, open_events


def finalize_spikes(open_events, now_ts):
    """Close events whose sensor has been below the threshold long enough."""
    closed = []
    for key, ev in list(open_events.items()):
        if now_ts and (now_ts - parse_ts(ev["end"])).total_seconds() > SPIKE_GAP_SECONDS:
            closed.append(ev)
            del open_events[key]
    return closed


def write_spikes(events):
    if not events:
        return 0
    with open(SPIKES_FILE, "a") as f:
        for ev in sorted(events, key=lambda e: e["start"]):
            f.write(json.dumps({
                "id": spike_id(ev["system"], ev["sensor"], ev["start"]),
                "created": ev["start"],
                "system": ev["system"],
                "stats": {"s": ev["sensor"], "p": round(ev["peak"], 2), "end": ev["end"],
                          "n": ev["n"], "th": SPIKE_THRESHOLD},
            }, separators=(",", ":")) + "\n")
    return len(events)


def rescan_spikes():
    """Rebuild spikes.jsonl from everything already archived at 1m.

    Run this after changing SPIKE_THRESHOLD_C; the importer notices the new file
    and replaces the events it had loaded.
    """
    path = OUT_DIR / "system_stats-1m.jsonl"
    records = []
    if path.exists():
        with open(path) as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    records.append((rec["created"], rec["system"], (rec["stats"] or {}).get("t", {})))
    records.sort()
    closed, still_open = detect_spikes(records, {})
    closed += finalize_spikes(still_open, parse_ts(records[-1][0]) if records else None)
    SPIKES_FILE.write_text("")
    count = write_spikes(closed)
    state = load_state()
    state["spikes/open"] = still_open  # the next normal run carries these on
    save_state(state)
    chown_archive()
    print(f"rescan: {len(records)} 1m records -> {count} spike events, {len(still_open)} still open")


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    names = {r["id"]: r["name"] for r in db.execute("SELECT id, name FROM systems")}

    summary = []
    for table in TABLES:
        for tier in TIERS:
            out = OUT_DIR / f"{table}-{tier}.jsonl"
            key = f"{table}/{tier}"
            marker = state.get(key) or seed_from_existing(out)
            # ">=" plus the id list covers several records sharing one timestamp
            # (one per system) without re-reading the file.
            rows = db.execute(
                f"SELECT id, system, created, stats FROM {table} "
                "WHERE type = ? AND created >= ? ORDER BY created",
                (tier, marker["last"]),
            ).fetchall()
            seen = set(marker["ids"])
            new = [r for r in rows if r["id"] not in seen]
            if new:
                with open(out, "a") as f:
                    for r in new:
                        f.write(json.dumps({
                            "id": r["id"],
                            "created": r["created"],
                            "system": names.get(r["system"], r["system"]),
                            "stats": json.loads(r["stats"]) if r["stats"] else None,
                        }, separators=(",", ":")) + "\n")
                last = new[-1]["created"]
                state[key] = {"last": last, "ids": [r["id"] for r in new if r["created"] == last]}
            else:
                state[key] = marker
            summary.append(f"{tier}/{table.split('_')[0]}+{len(new)}")

            if tier == "1m" and table == "system_stats":
                samples = [(r["created"], names.get(r["system"], r["system"]),
                            (json.loads(r["stats"]) if r["stats"] else {}).get("t", {})) for r in new]
                open_events = state.get("spikes/open", {})
                closed, open_events = detect_spikes(samples, open_events)
                newest = samples[-1][0] if samples else None
                closed += finalize_spikes(open_events, parse_ts(newest) if newest else None)
                state["spikes/open"] = open_events
                summary.append(f"spikes+{write_spikes(closed)}")
    db.close()

    save_state(state)
    chown_archive()
    print(" ".join(summary))


if __name__ == "__main__":
    try:
        if "--rescan-spikes" in sys.argv:
            rescan_spikes()
            sys.exit(0)
        main()
    except Exception:
        err = traceback.format_exc()
        print(err, file=sys.stderr)
        notify_failure(f"beszel-archive export failed:\n{err.strip().splitlines()[-1]}")
        sys.exit(1)
