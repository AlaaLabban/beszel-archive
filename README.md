# beszel-archive

Keep [Beszel](https://github.com/henrygd/beszel) history for longer than 30 days, and browse it in a Beszel UI.

Beszel stores metrics in tiers and deletes each tier once it is older than the chart that shows it — the coarsest tier (`480m`, one 8-hour average per record) is gone after **30 days**, and the widest chart range is hard-coded to 30 days. This kit adds two things next to your existing hub:

1. **An archive** — a nightly job copies every `480m` record out of the live hub's database into append-only JSONL files (`archive/*.jsonl`), so nothing is ever lost. About 3 records per day per system; a year is well under 1 MB.
2. **An archive hub** — a patched build of the Beszel hub (`beszel-archive.patch` on upstream `v0.19.0`) that never purges the `480m` tier and whose range menu is **30 days / 90 days / 1 year / All time**. It has no agent; the same nightly job feeds it from the JSONL files. A **Refresh archive** button in its navbar runs the sync on demand.

Your normal hub is untouched. The archive hub is a second container on port `8091`.

## What the patch changes (10 files)

- `internal/records/records_deletion.go` — `480m` retention 30 days → 100 years.
- `internal/site/src/lib/utils.ts`, `types.d.ts`, `lib/stores.ts`, `charts/chart-time-select.tsx`, `routes/system/use-system-data.ts`, `routes/system/chart-data.ts` — the sub-30-day ranges are removed (nothing feeds them), 30 days becomes the default, `90d` / `1y` / `all` are added, and "All time" starts its axis at the earliest stored record.
- `internal/hub/archive_refresh.go` + `api.go` — `POST /api/beszel/archive-refresh` (login required, read-only users excluded).
- `internal/site/src/components/navbar.tsx` — the **Refresh archive** button (desktop + mobile menu).

## Requirements

- Docker + Compose (the image is built locally; no registry).
- `python3` on the host (standard library only).
- systemd.
- A running Beszel hub whose `beszel_data/data.db` is readable by root.

## Install

```bash
git clone <this repo> ~/beszel-archive && cd ~/beszel-archive
cp beszel-archive.env.example beszel-archive.env
nano beszel-archive.env            # live hub DB path, this directory, your user, optional ntfy
sudo ./install.sh                  # installs + enables the timer and the path unit
./build.sh                         # ~2–3 min: clones upstream v0.19.0, applies the patch, builds the image
docker compose up -d               # archive hub on http://<host>:8091
```

Then open the archive hub, **create the first user**, and either press **Refresh archive** or run `sudo systemctl start beszel-archive.service`. The system appears with a grey *Paused* dot — that's intended; nothing polls it.

Set `APP_URL` in `docker-compose.yml` to the address you actually open it on (matters for links in notifications and for a reverse proxy).

## How the pieces fit

```
live hub data.db ──(export-480m.py, snapshot read)──▶ archive/*.jsonl ──(import-archive.py)──▶ archive hub data.db
        ▲                                                                                          │
        │            beszel-archive.timer  04:15 daily ──▶ beszel-archive.service ◀── beszel-archive-refresh.path
        │                                                        ▲                          ▲
   your agent                                     "Refresh archive" button ──▶ beszel_data/archive-refresh/request
                                                  (result comes back via …/result, shown as a toast)
```

- **Export** reads an online-backup *snapshot* of the live DB, never the live file, so it can't block the hub and is consistent under WAL. Dedup is by record id; re-runs add nothing.
- **Import** inserts by the original record id (`INSERT OR IGNORE`) straight into the archive hub's SQLite while it runs (busy timeout). It refuses to run until a user exists — a system with no user is invisible under PocketBase's rules.
- **Refresh button**: the hub runs in a `scratch` container and cannot run host commands, so the button writes a `request` file, a systemd `.path` unit starts the service, and the importer writes a `result` file that the endpoint returns (120 s timeout).
- **Failures** post to ntfy if `NTFY_TOKEN` is set in the env file — worth doing, since a silently-failing export loses a month.

## Updating upstream

```bash
./build.sh v0.xx.0 && docker compose up -d
```

`build.sh` runs `git apply --check` before building; if a newer upstream moved the patched lines it stops there and nothing half-broken ships. Watchtower is told to ignore the container (`com.centurylinklabs.watchtower.enable=false`) because the image is local.

## Files

| File | Role |
|---|---|
| `beszel-archive.patch` | the fork, as a diff against upstream `v0.19.0` |
| `Dockerfile`, `build.sh` | reproducible image build (bun site build + Go) |
| `docker-compose.yml` | the archive hub container |
| `export-480m.py` | live DB → JSONL |
| `import-archive.py` | JSONL → archive hub DB, writes the refresh `result` |
| `systemd/` | timer, service (export → import), path unit for the button |
| `install.sh` | renders the units with your paths and enables them |
| `beszel-archive.env.example` | the four settings everything reads |
