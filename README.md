# beszel-archive

Keep [Beszel](https://github.com/henrygd/beszel) history for longer than 30 days, and browse it in a Beszel UI.

Beszel stores metrics in tiers and deletes each tier once it is older than the chart that shows it — the coarsest tier (`480m`, one 8-hour average per record) is gone after **30 days**, and the widest chart range is hard-coded to 30 days. This kit adds two things next to your existing hub:

1. **An archive** — a job that runs every 15 minutes copies every new `1m`, `20m` and `480m` record out of the live hub's database into append-only JSONL files (`archive/*.jsonl`), so nothing is ever lost.
2. **An archive hub** — a patched build of the Beszel hub (`beszel-archive.patch` on upstream `v0.19.0`) that never purges the `480m` tier. Its range menu is **24 hours (1m) / 7 days (20m) / 30 days (20m)** for detail and **30 days / 90 days / 1 year / All time** for history. It has no agent; the same job feeds it from the JSONL files. A **Refresh archive** button in its navbar runs the sync on demand.

### Why the 1-minute tier is worth keeping

Beszel stores temperatures as a mean, with no maximum next to it (CPU and memory do carry one), so averaging erases short peaks. One measured spike of **87.25 °C** in a `1m` record read as **59 °C** in the `10m` record and **50 °C** in the `20m` one. The hub deletes `1m` records after an hour, which is why the sync runs every 15 minutes.

### Temperature spike log

While exporting `1m` rows, the exporter also folds consecutive samples at or above a threshold (`SPIKE_THRESHOLD_C`, 75 °C by default) into events and appends them to `archive/spikes.jsonl`. The archive hub lists them under the temperature chart, newest first: sensor, start, duration, peak. They stay after the `1m` records behind them have left the hub. To apply a new threshold to the past, run the rescan and then a normal sync:

```bash
set -a; source beszel-archive.env; set +a
sudo -E python3 export-tiers.py --rescan-spikes
sudo systemctl start beszel-archive.service
```

### How long each tier lives

| Tier | Normal hub | Archive hub | JSONL files |
|---|---|---|---|
| `1m` | 1 hour | 2 days | forever |
| `20m` | 1 day | 31 days | forever |
| `480m` | 30 days | forever | forever |

The archive hub keeps only as much detail as its charts can show, so its database stays small; the files keep everything. Plan for it: one system with 29 containers wrote 250 MB of JSONL in 76 days, about 1.2 GB a year, nearly all of it `1m` records.

Your normal hub is untouched. The archive hub is a second container on port `8091`.

## What the patch changes

- `internal/records/records_deletion.go` (and its test) — retention: `1m` 1 hour → 2 days, `20m` 1 day → 31 days, `480m` 30 days → 100 years.
- `internal/site/src/lib/utils.ts`, `types.d.ts`, `lib/stores.ts`, `charts/chart-time-select.tsx`, `routes/system/use-system-data.ts`, `routes/system/chart-data.ts` — the ranges nothing feeds (`1h`, `12h`, `24h`, `1w`) are replaced by `24 hours (1m)`, `7 days (20m)` and `30 days (20m)`, 30 days becomes the default, `90d` / `1y` / `all` are added, and "All time" starts its axis at the earliest stored record.
- `internal/hub/archive_refresh.go` + `api.go` — `POST /api/beszel/archive-refresh` (login required, read-only users excluded).
- `internal/site/src/components/routes/system/spike-log.tsx` (+ `system.tsx`) — the **Temperature spikes** card.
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
live hub data.db ──(export-tiers.py, read-only)──▶ archive/*.jsonl ──(import-archive.py)──▶ archive hub data.db
        ▲                                                                                          │
        │            beszel-archive.timer  every 15 min ──▶ beszel-archive.service ◀── beszel-archive-refresh.path
        │                                                        ▲                          ▲
   your agent                                     "Refresh archive" button ──▶ beszel_data/archive-refresh/request
                                                  (result comes back via …/result, shown as a toast)
```

- **Export** opens the live DB read-only. Under WAL a reader never blocks the hub, and copying the whole database every 15 minutes would only wear the disk. Progress is kept per table and tier in `archive/.export-state.json`, so a run reads only new rows; if that file is lost it resumes from the JSONL files.
- **Import** inserts by the original record id (`INSERT OR IGNORE`) straight into the archive hub's SQLite while it runs (busy timeout). It remembers a byte offset per file in `beszel_data/.import-state.json` and parses only what was appended since. It refuses to run until a user exists — a system with no user is invisible under PocketBase's rules.
- **Refresh button**: the hub runs in a `scratch` container and cannot run host commands, so the button writes a `request` file, a systemd `.path` unit starts the service, and the importer writes a `result` file that the endpoint returns (120 s timeout).
- **Failures** post to ntfy if `NTFY_TOKEN` is set in the env file — worth doing, since an export that stays down for an hour starts losing `1m` records.

## Upgrading from the daily version

Earlier versions archived only `480m`, once a day, through `export-480m.py`. Your existing JSONL files are kept and continued:

```bash
git pull
sudo ./install.sh                  # re-renders the units: new script name, new schedule
./build.sh && docker compose up -d
```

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
| `export-tiers.py` | live DB → JSONL, and the temperature spike log |
| `import-archive.py` | JSONL → archive hub DB, writes the refresh `result` |
| `systemd/` | timer, service (export → import), path unit for the button |
| `install.sh` | renders the units with your paths and enables them |
| `beszel-archive.env.example` | the settings everything reads |
