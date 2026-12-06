"""Scheduled discovery: runs the existing pipeline stages in a subprocess, one run at a time."""

from __future__ import annotations

import fcntl
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

from applypilot.config import APP_DIR, LOG_DIR

log = logging.getLogger("applypilot.scheduler")
LOCK_PATH = APP_DIR / "discovery.lock"
STAGES = "discover,enrich,score"
RUN_TIMEOUT = int(os.environ.get("DISCOVERY_TIMEOUT_MIN", "60")) * 60


def run_once(stages: str = STAGES) -> dict:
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
    started = datetime.now(UTC)
    logfile = LOG_DIR / f"discovery-{started:%Y%m%dT%H%M%S}.log"
    try:
        with open(logfile, "w") as fh:
            fh.write(f"started {started.isoformat()} stages={stages}\n")
            fh.flush()
            try:
                p = subprocess.run([sys.executable, "-m", "applypilot", "run", *stages.split(",")],
                                   stdout=fh, stderr=subprocess.STDOUT, timeout=RUN_TIMEOUT)
                status = "ok" if p.returncode == 0 else "error"
                fh.write(f"\nexit code {p.returncode}\n")
            except subprocess.TimeoutExpired:
                status = "error"
                fh.write("\ntimed out\n")
        try:  # rolling on-volume snapshot after every run; never fails the run
            from applypilot import backup
            backup.snapshot_local()
        except Exception:
            log.exception("local snapshot failed")
        log.info("discovery run %s (%s)", status, logfile)
        return {"status": status, "log": str(logfile)}
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _initial_delay(interval_s: float) -> float:
    """Wait out the remainder of the interval since the last run, so restarts don't trigger extra runs."""
    logs = sorted(LOG_DIR.glob("discovery-*.log")) if LOG_DIR.exists() else []
    if not logs:
        return 60.0
    return max(60.0, logs[-1].stat().st_mtime + interval_s - time.time())


def _loop(interval_s: float) -> None:
    time.sleep(_initial_delay(interval_s))
    while True:
        try:
            run_once()
        except Exception:
            log.exception("discovery run crashed")
        time.sleep(interval_s)


def start_background(interval_hours: float) -> threading.Thread | None:
    """Start the periodic runner (daemon thread). interval_hours <= 0 disables it."""
    if interval_hours <= 0:
        return None
    t = threading.Thread(target=_loop, args=(interval_hours * 3600,), daemon=True, name="discovery")
    t.start()
    return t


def recent_logs(n: int = 5) -> list[str]:
    if not LOG_DIR.exists():
        return []
    return [p.name for p in sorted(LOG_DIR.glob("discovery-*.log"), reverse=True)[:n]]
