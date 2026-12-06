# ruff: noqa: F811
import fcntl
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from tests.test_core import login, req, server  # noqa: F401,F811


def _fake_run(monkeypatch, scheduler, returncode=0, text="", raises=None):
    def run(cmd, stdout=None, **kw):
        if raises:
            raise raises
        stdout.write(text)
        stdout.flush()
        return subprocess.CompletedProcess(cmd, returncode)
    monkeypatch.setattr(scheduler.subprocess, "run", run)


@pytest.fixture()
def sched(data_dir, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    from applypilot import scheduler
    return scheduler


OK_LOG = "Full crawl complete: 7 new | 3 dupes | 0 errors | 10 total in DB\n"


def test_interval_env(sched, monkeypatch):
    f = sched.interval_hours_from_env
    monkeypatch.delenv("DISCOVERY_INTERVAL_HOURS", raising=False)
    assert f() == 12.0
    monkeypatch.setenv("DISCOVERY_INTERVAL_HOURS", "")
    assert f() == 12.0
    monkeypatch.setenv("DISCOVERY_INTERVAL_HOURS", "6")
    assert f() == 6.0
    monkeypatch.setenv("DISCOVERY_INTERVAL_HOURS", "0")
    assert f() == 0.0
    monkeypatch.setenv("DISCOVERY_INTERVAL_HOURS", "0.01")
    assert f() == sched.MIN_INTERVAL_HOURS
    monkeypatch.setenv("DISCOVERY_INTERVAL_HOURS", "banana")
    assert f() == 12.0


def test_successful_run_records_state_and_stats(sched, monkeypatch):
    _fake_run(monkeypatch, sched, text=OK_LOG)
    assert sched.run_once(trigger="schedule")["status"] == "ok"
    st = sched.status()
    assert st["last_status"] == "ok" and not st["running"] and st["failures"] == 0
    assert st["last_stats"] == {"new": 7, "dupes": 3, "errors": 0}
    assert st["last_trigger"] == "schedule" and st["last_finished"]


def test_state_is_a_file_under_data_dir(sched, monkeypatch, data_dir):
    _fake_run(monkeypatch, sched, text=OK_LOG)
    sched.run_once()
    assert sched.STATE_PATH.parent == data_dir and sched.STATE_PATH.exists()
    assert list(sched.LOG_DIR.glob("discovery-*.log"))


def test_failure_is_visible_and_counted_then_reset(sched, monkeypatch):
    _fake_run(monkeypatch, sched, returncode=2, text="Traceback: boom\n")
    assert sched.run_once()["status"] == "error"
    assert sched.run_once()["status"] == "error"
    st = sched.status()
    assert st["last_status"] == "error" and st["failures"] == 2 and "boom" in st["last_error"]
    _fake_run(monkeypatch, sched, text=OK_LOG)
    sched.run_once()
    assert sched.status()["failures"] == 0 and sched.status()["last_error"] is None


def test_all_searches_failing_counts_as_failure(sched, monkeypatch):
    _fake_run(monkeypatch, sched, text="Full crawl complete: 0 new | 0 dupes | 18 errors | 0 total in DB\n")
    assert sched.run_once()["status"] == "error"
    assert "18 searches failed" in sched.status()["last_error"]


def test_timeout_is_a_failure(sched, monkeypatch):
    _fake_run(monkeypatch, sched, raises=subprocess.TimeoutExpired("x", 1))
    assert sched.run_once()["status"] == "error"
    assert "timed out" in sched.status()["last_error"]


def test_crash_does_not_leave_state_running(sched, monkeypatch):
    _fake_run(monkeypatch, sched, raises=RuntimeError("disk gone"))
    with pytest.raises(RuntimeError):
        sched.run_once()
    st = sched.status()
    assert not st["running"] and st["last_status"] == "error" and "disk gone" in st["last_error"]


def test_overlapping_run_is_skipped(sched, monkeypatch):
    sched.APP_DIR.mkdir(parents=True, exist_ok=True)
    held = open(sched.LOCK_PATH, "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        _fake_run(monkeypatch, sched, raises=AssertionError("must not run"))
        assert sched.run_once()["status"] == "skipped"
    finally:
        held.close()


def test_restart_marks_interrupted_run_as_failed(sched):
    sched._update_state(running=True, last_started=datetime.now(UTC).isoformat())
    sched.recover_state()
    st = sched.status()
    assert not st["running"] and st["last_status"] == "error" and "restart" in st["last_error"]


def test_restart_waits_out_the_interval_instead_of_running_again(sched):
    iv = 12 * 3600
    assert sched._initial_delay(iv) == 60.0  # never ran: first run shortly after start
    sched._update_state(last_finished=(datetime.now(UTC) - timedelta(hours=5)).isoformat(), last_status="ok")
    assert 6.9 * 3600 < sched._initial_delay(iv) < 7.1 * 3600
    sched._update_state(last_finished=(datetime.now(UTC) - timedelta(hours=30)).isoformat())
    assert sched._initial_delay(iv) == 60.0  # overdue, e.g. app was down: run soon


def test_failed_run_retries_in_an_hour_up_to_limit(sched):
    iv = 12 * 3600
    sched._update_state(last_status="error", consecutive_failures=1)
    assert sched._next_delay(iv) == sched.RETRY_AFTER_FAILURE_S
    sched._update_state(consecutive_failures=sched.MAX_QUICK_RETRIES + 1)
    assert sched._next_delay(iv) == iv
    sched._update_state(last_status="ok", consecutive_failures=0)
    assert sched._next_delay(iv) == iv


def test_old_logs_are_pruned(sched, monkeypatch):
    sched.LOG_DIR.mkdir(parents=True, exist_ok=True)
    for i in range(40):
        (sched.LOG_DIR / f"discovery-20200101T0000{i:02d}.log").write_text("x")
    _fake_run(monkeypatch, sched, text=OK_LOG)
    sched.run_once()
    assert len(list(sched.LOG_DIR.glob("discovery-*.log"))) <= sched.KEEP_LOGS


def test_start_background_disabled_and_enabled(sched, monkeypatch):
    assert sched.start_background(0) is None
    started = []
    monkeypatch.setattr(sched.threading.Thread, "start", lambda self: started.append(self.name))
    assert sched.start_background(12) is not None and started == ["discovery"]


def test_head_requests_work_without_body(server):
    import urllib.request
    for path, code in (("/health", 200), ("/login", 200)):
        r = urllib.request.Request(server + path, method="HEAD")
        with urllib.request.urlopen(r) as resp:
            assert resp.status == code and resp.read() == b""
            assert int(resp.headers["Content-Length"]) > 0


def test_dashboard_shows_next_run_and_failure_banner(server, sched):
    _, cookie = login(server)
    sched._update_state(next_run="2030-01-01T12:00:00+00:00")
    s, _, body = req(server + "/discovery", cookie=cookie)
    assert s == 200 and "2030-01-01 12:00 UTC" in body and "Last run" in body
    _, _, jobs = req(server + "/", cookie=cookie)
    assert "Last discovery run failed" not in jobs
    sched._update_state(last_status="error", last_error="exit code 2: boom", last_finished="2030-01-01T00:00:00+00:00",
                        consecutive_failures=2)
    _, _, jobs = req(server + "/", cookie=cookie)
    assert "Last discovery run failed" in jobs
    _, _, disc = req(server + "/discovery", cookie=cookie)
    assert "FAILED" in disc and "boom" in disc and "2 in a row" in disc
