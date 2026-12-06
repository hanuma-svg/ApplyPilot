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
