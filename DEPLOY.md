# Hosting ApplyPilot on Railway

## Environment variables
| Variable | Required | Purpose |
|---|---|---|
| `DASHBOARD_PASSWORD` | yes | Login password. If unset, login is disabled and only `/health` is served. |
| `GEMINI_API_KEY` | for scoring/drafting | Already set. Used server-side only. |
| `APPLYPILOT_DIR` | for persistence | Data directory. Set to the volume mount path (e.g. `/data`). The Dockerfile defaults it to `/data`. |
| `DISCOVERY_INTERVAL_HOURS` | optional | Run discovery on this interval (e.g. `24`). Unset or `0` disables the schedule; "Run discovery now" always works. |

The session signing key is generated on first start and stored in `$APPLYPILOT_DIR/.session_key` (mode 600), so sessions survive restarts and no extra secret is needed.

## Persistence
Everything (SQLite DB with jobs, scores, applications; `profile.json`; `resume.txt`; `searches.yaml`; logs; session key) lives in `$APPLYPILOT_DIR`. Without a volume it is wiped on every deploy. Attach one Railway volume to the service, mount path `/data`, and set `APPLYPILOT_DIR=/data`. On first start, missing `profile.json` and `searches.yaml` are seeded from `src/applypilot/defaults/`; existing files are never overwritten.

## Build
Use the repo `Dockerfile` (Settings > Build > Dockerfile; clear the custom build/start commands). Chromium is not installed by default (JobSpy results include descriptions); set build arg `INSTALL_BROWSER=1` to include it (+~500 MB image).

## Scope notes
- Applications are never submitted by the dashboard. "Draft answers" produces a draft for you to review; you apply yourself and set the status.
- `applypilot apply` (autonomous submission) needs the Claude Code CLI and a desktop Chrome and is not supported on this deployment.
- Scores are 1-10 (existing scorer), shown as `n/10`.

## Backup, restore and rollback

**What is stored:** everything lives under `APPLYPILOT_DIR` (`/data` on Railway, the `applypilot-data` volume):
`applypilot.db` (jobs and tracked applications), `profile.json`, `resume.txt`, `searches.yaml`,
`scheduler_state.json`, `logs/`, `backups/`, and the auto-generated `.session_key`.

**Back up (do this regularly; a volume is not a backup):**
- Dashboard: Profile page, "download everything". Returns a zip with a consistent database snapshot, profile,
  resume, settings, tailored resumes and cover letters. It never contains `.session_key`, `.env` or any password or API key.
- CLI on the service: `applypilot backup /data/backups/manual.zip` (or `railway ssh` into the service and run it).
- Automatic: after every scheduled run the app keeps the newest 7 `backups/auto-*.zip` on the volume. These guard against
  bad edits or a corrupt database, not against losing the volume, so download one to your own machine now and then.

**Restore:** `applypilot restore backup.zip --yes` on the service (upload the zip to `/data` first, or restore locally and
copy). The restore checks every file's SHA-256 and the database integrity before changing anything, rejects unexpected
paths, and saves the current data to `backups/pre-restore-<time>.zip` first, so a mistaken restore can itself be undone.
It leaves `.session_key` alone, so you stay logged in. Restart the service afterwards.

**Roll back a bad deploy:** Railway keeps the previous deployments listed under the service's Deployments tab; use
"Rollback" on the last good one. Trial plans delete removed images after 24 hours, so roll back promptly, or
redeploy the last good commit from GitHub. Rolling back never touches the volume, and database changes in this project
are additive (new columns only), so older code keeps working with newer data.

**Never** delete or recreate the volume to "fix" something; take a backup first.
