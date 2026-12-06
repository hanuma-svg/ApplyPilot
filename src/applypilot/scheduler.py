"""Scheduled discovery: runs the existing pipeline stages in a subprocess, one run at a time.

State (last/next run, failures) is kept in $APPLYPILOT_DIR/scheduler_state.json and per-run logs in
$APPLYPILOT_DIR/logs, so both survive restarts and redeploys. The loop sleeps until the next run; it does
not poll.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta

from applypilot.config import APP_DIR, LOG_DIR

log = logging.getLogger("applypilot.scheduler")
LOCK_PATH = APP_DIR / "discovery.lock"
STATE_PATH = APP_DIR / "scheduler_state.json"
STAGES = "discover,enrich,score"
RUN_TIMEOUT = int(os.environ.get("DISCOVERY_TIMEOUT_MIN", "60")) * 60
DEFAULT_INTERVAL_HOURS = 12.0
MIN_INTERVAL_HOURS = 0.5          # protects the job boards from being hammered by a typo
RETRY_AFTER_FAILURE_S = 3600      # after a failed run, retry sooner...
MAX_QUICK_RETRIES = 3             # ...up to this many times, then go back to the normal interval
KEEP_LOGS = 30
_state_lock = threading.Lock()


def interval_hours_from_env() -> float:
    """DISCOVERY_INTERVAL_HOURS: unset or empty -> 12; 0 or negative -> disabled; tiny values are raised to 0.5."""
    raw = (os.environ.get("DISCOVERY_INTERVAL_HOURS") or "").strip()
    if not raw:
        return DEFAULT_INTERVAL_HOURS
    try:
        v = float(raw)
    except ValueError:
        log.warning("Invalid DISCOVERY_INTERVAL_HOURS=%r; using %sh", raw, DEFAULT_INTERVAL_HOURS)
        return DEFAULT_INTERVAL_HOURS
    if v <= 0:
        return 0.0
    return max(v, MIN_INTERVAL_HOURS)


def _now() -> datetime:
    return datetime.now(UTC)


def read_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def _update_state(**kv) -> dict:
    with _state_lock:
        st = read_state()
        st.update(kv)
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        os.replace(tmp, STATE_PATH)  # atomic: a crash never leaves a half-written file
        return st


_STATS = re.compile(r"Full crawl complete: (\d+) new \| (\d+) dupes \| (\d+) errors")


def _parse_stats(logfile) -> dict | None:
    try:
        m = _STATS.findall(open(logfile).read())
    except OSError:
        return None
    if not m:
        return None
    new, dupes, errors = (int(x) for x in m[-1])
    return {"new": new, "dupes": dupes, "errors": errors}


def _tail(logfile, n: int = 4) -> str:
    try:
        lines = [ln.strip() for ln in open(logfile).read().splitlines() if ln.strip()]
    except OSError:
        return ""
    return " | ".join(lines[-n:])[:600]


def _prune_logs() -> None:
    for p in sorted(LOG_DIR.glob("discovery-*.log"))[:-KEEP_LOGS]:
        try:
            p.unlink()
        except OSError:
            pass


def recover_state() -> None:
    """On startup: a run recorded as running cannot still be running (the process restarted)."""
    st = read_state()
    if st.get("running"):
        _update_state(running=False, last_status="error", last_error="interrupted by a restart or redeploy",
                      last_finished=_now().isoformat(), consecutive_failures=st.get("consecutive_failures", 0) + 1)


def status() -> dict:
    """Everything the dashboard shows about scheduling."""
    st = read_state()
    hours = interval_hours_from_env()
    return {
        "enabled": hours > 0, "interval_hours": hours, "running": bool(st.get("running")),
        "last_started": st.get("last_started"), "last_finished": st.get("last_finished"),
        "last_status": st.get("last_status"), "last_error": st.get("last_error"),
        "last_stats": st.get("last_stats"), "last_trigger": st.get("last_trigger"),
        "failures": st.get("consecutive_failures", 0), "next_run": st.get("next_run") if hours > 0 else None,
    }


def run_once(stages: str = STAGES, trigger: str = "manual") -> dict:
    """Run discovery now. Returns {"status": "skipped"|"ok"|"error", "log": path}. Never runs concurrently."""
    if not any(os.environ.get(k) for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL")):
        # Without an LLM key the score stage aborts the whole run; still discover and enrich.
        stages = ",".join(x for x in stages.split(",") if x != "score")
    APP_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return {"status": "skipped", "reason": "another run is in progress"}
    started = _now()
    logfile = LOG_DIR / f"discovery-{started:%Y%m%dT%H%M%S}.log"
    _update_state(running=True, last_started=started.isoformat(), last_trigger=trigger, last_log=logfile.name)
    status_, error = "error", None
    try:
        with open(logfile, "w") as fh:
            fh.write(f"started {started.isoformat()} trigger={trigger} stages={stages}\n")
            fh.flush()
            try:
                p = subprocess.run([sys.executable, "-m", "applypilot", "run", *stages.split(",")],
                                   stdout=fh, stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT)
                status_ = "ok" if p.returncode == 0 else "error"
                fh.write(f"\nexit code {p.returncode}\n")
                if p.returncode != 0:
                    error = f"exit code {p.returncode}"
            except subprocess.TimeoutExpired:
                error = f"timed out after {RUN_TIMEOUT // 60} minutes"
                fh.write(f"\n{error}\n")
        stats = _parse_stats(logfile)
        if status_ == "ok" and stats and stats["errors"] and not stats["new"]:
            status_, error = "error", f"{stats['errors']} searches failed and none returned jobs"
        if error:
            error = f"{error}: {_tail(logfile)}"[:700]
        st = read_state()
        _update_state(running=False, last_finished=_now().isoformat(), last_status=status_, last_error=error,
                      last_stats=stats, consecutive_failures=0 if status_ == "ok" else st.get("consecutive_failures", 0) + 1)
        _prune_logs()
        log.info("discovery run %s (%s)", status_, logfile)
        return {"status": status_, "log": str(logfile)}
    except Exception as ex:  # never leave the state stuck on "running"
        _update_state(running=False, last_finished=_now().isoformat(), last_status="error", last_error=f"crashed: {ex}"[:300],
                      consecutive_failures=read_state().get("consecutive_failures", 0) + 1)
        raise
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _initial_delay(interval_s: float) -> float:
    """Wait out the remainder of the interval since the last finished run, so restarts don't trigger extra runs."""
    st = read_state()
    last = st.get("last_finished")
    if not last:
        return 60.0
    try:
        last_ts = datetime.fromisoformat(last).timestamp()
    except ValueError:
        return 60.0
    wait = RETRY_AFTER_FAILURE_S if (st.get("last_status") == "error"
                                     and st.get("consecutive_failures", 0) <= MAX_QUICK_RETRIES) else interval_s
    return max(60.0, last_ts + wait - time.time())


def _next_delay(interval_s: float) -> float:
    st = read_state()
    if st.get("last_status") == "error" and 0 < st.get("consecutive_failures", 0) <= MAX_QUICK_RETRIES:
        return min(RETRY_AFTER_FAILURE_S, interval_s)
    return interval_s


def _loop(interval_s: float) -> None:
    delay = _initial_delay(interval_s)
    while True:
        _update_state(next_run=(_now() + timedelta(seconds=delay)).isoformat())
        time.sleep(delay)
        try:
            run_once(trigger="schedule")
        except Exception:
            log.exception("discovery run crashed")
        delay = _next_delay(interval_s)


def start_background(interval_hours: float) -> threading.Thread | None:
    """Start the periodic runner (daemon thread). interval_hours <= 0 disables it."""
    recover_state()
    if interval_hours <= 0:
        _update_state(next_run=None)
        return None
    t = threading.Thread(target=_loop, args=(interval_hours * 3600,), daemon=True, name="discovery")
    t.start()
    return t


def recent_logs(n: int = 5) -> list[str]:
    if not LOG_DIR.exists():
        return []
    return [p.name for p in sorted(LOG_DIR.glob("discovery-*.log"), reverse=True)[:n]]
