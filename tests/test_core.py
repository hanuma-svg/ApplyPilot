import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest


def test_package_importable_and_cli_registered(data_dir):
    from applypilot.cli import app
    names = {c.name or c.callback.__name__ for c in app.registered_commands}
    assert {"serve", "prepare", "run"} <= names


def test_storage_persists_across_reconnect(data_dir):
    from applypilot import database, tracking
    database.init_db()
    conn = database.get_connection()
    database.store_jobs(conn, [{"url": "https://x/1", "title": "Intern"}], "Co", "t")
    conn.execute("UPDATE jobs SET fit_score=8 WHERE url='https://x/1'")
    conn.commit()
    tracking.create_application("https://x/1", "Co", "Intern")
    database.close_connection()
    raw = sqlite3.connect(data_dir / "applypilot.db")
    assert raw.execute("SELECT fit_score FROM jobs").fetchone()[0] == 8
    assert raw.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 1


def test_store_jobs_dedupes_by_url(data_dir):
    from applypilot import database
    database.init_db()
    conn = database.get_connection()
    jobs = [{"url": "https://x/1", "title": "A"}, {"url": "https://x/1", "title": "A again"}]
    assert database.store_jobs(conn, jobs, "S", "t") == (1, 1)
    assert database.store_jobs(conn, jobs[:1], "S", "t") == (0, 1)


def test_application_create_and_status_updates(data_dir):
    from applypilot import tracking
    a = tracking.create_application("https://x/2", "Co", "Backend Intern")
    assert a["status"] == "Discovered"
    assert tracking.create_application("https://x/2")["id"] == a["id"]  # no duplicate
    u = tracking.update_application(a["id"], status="Applied", notes="n", follow_up_date="2027-01-01")
    assert u["status"] == "Applied" and u["applied_date"] and u["notes"] == "n"
    with pytest.raises(ValueError):
        tracking.update_application(a["id"], status="Bogus")
    assert set(tracking.STATUSES) >= {"Shortlisted", "Ready for review", "Offer", "Withdrawn"}


def test_score_parsing_and_api_failure(data_dir, monkeypatch):
    from applypilot.scoring import scorer
    r = scorer._parse_score_response("SCORE: 8\nKEYWORDS: python\nREASONING: good")
    assert r["score"] == 8 and r["keywords"] == "python"
    assert scorer._parse_score_response("SCORE: 99")["score"] == 10

    class Boom:
        def chat(self, *a, **k):
            raise RuntimeError("quota")
    monkeypatch.setattr(scorer, "get_client", lambda: Boom())
    out = scorer.score_job("resume", {"title": "t", "site": "s", "full_description": "d"})
    assert out["score"] == 0 and "quota" in out["reasoning"]


def test_prepare_application_uses_llm_and_flags_missing(data_dir):
    from applypilot import prepare, tracking
    (data_dir / "resume.txt").write_text("Python, React. Project: SneakerDrop")
    (data_dir / "profile.json").write_text("{}")
    a = tracking.create_application("https://x/3", "Co", "Intern")

    class Fake:
        def chat(self, messages, **k):
            assert "Never invent" in messages[0]["content"]
            return 'sure {"why_interested":"x","cover_note":"y","missing_info":["phone"]}'
    out = prepare.prepare_application(a["id"], client=Fake())
    assert out["status"] == "Ready for review"
    assert json.loads(out["prepared_answers"])["missing_info"] == ["phone"]


def test_prepare_bad_response_rolls_back_status(data_dir):
    from applypilot import prepare, tracking
    (data_dir / "resume.txt").write_text("r")
    (data_dir / "profile.json").write_text("{}")
    a = tracking.create_application("https://x/4")

    class Bad:
        def chat(self, *a, **k):
            return "not json"
    with pytest.raises(ValueError):
        prepare.prepare_application(a["id"], client=Bad())
    assert tracking.get_application(a["id"])["status"] == "Shortlisted"


def test_scheduler_blocks_concurrent_runs(data_dir, monkeypatch):
    import subprocess

    from applypilot import scheduler
    started, release = threading.Event(), threading.Event()

    def fake_run(*a, **k):
        started.set()
        release.wait(5)
        return subprocess.CompletedProcess(a, 0)
    monkeypatch.setattr(scheduler.subprocess, "run", fake_run)
    results = []
    t = threading.Thread(target=lambda: results.append(scheduler.run_once()))
    t.start()
    assert started.wait(5)
    assert scheduler.run_once()["status"] == "skipped"
    release.set()
    t.join()
    assert results[0]["status"] == "ok"
    assert scheduler.recent_logs()


def test_scheduler_disabled_when_interval_zero(data_dir):
    from applypilot import scheduler
    assert scheduler.start_background(0) is None


# ── web ──

@pytest.fixture()
def server(data_dir, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "correct horse")
    from applypilot import web
    srv = web.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def req(url, data=None, cookie=None):
    opener = urllib.request.build_opener(NoRedirect)
    r = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data is not None else None)
    if cookie:
        r.add_header("Cookie", cookie)
    try:
        resp = opener.open(r)
    except urllib.error.HTTPError as e:
        resp = e
    return resp.status, dict(resp.headers), resp.read().decode()


def login(server, pw="correct horse"):
    s, h, _ = req(server + "/login", {"password": pw})
    return s, (h.get("Set-Cookie") or "").split(";")[0]


def test_health_is_public_and_leaks_nothing(server):
    s, _, body = req(server + "/health")
    assert s == 200 and json.loads(body) == {"status": "ok"}


@pytest.mark.parametrize("path", ["/", "/applications", "/profile", "/discovery", "/api/applications"])
def test_routes_require_auth(server, path):
    s, h, body = req(server + path)
    assert s in (303, 401)
    assert "SneakerDrop" not in body


def test_post_requires_auth(server):
    s, _, _ = req(server + "/profile", {"profile": "{}", "resume": "x"})
    assert s == 401


def test_login_logout_flow(server):
    s, cookie = login(server)
    assert s == 303 and cookie.startswith("ap_session=")
    s, h, _ = req(server + "/", cookie=cookie)
    assert s == 200
    s, h, _ = req(server + "/login", {"password": "wrong"})
    assert s == 401
    s, h, _ = req(server + "/logout", {}, cookie=cookie)
    assert s == 303 and "Max-Age=0" in h["Set-Cookie"]
    assert "HttpOnly" in h["Set-Cookie"] and "SameSite=Strict" in h["Set-Cookie"]


def test_forged_and_expired_tokens_rejected(data_dir):
    from applypilot import web
    key = web.session_key()
    tok = web.make_token(key)
    assert web.verify_token(key, tok)
    assert not web.verify_token(b"other", tok)
    assert not web.verify_token(key, tok[:-2] + "00")
    assert not web.verify_token(key, tok, now=1e12)
    assert not web.verify_token(key, "garbage")


def test_login_disabled_without_password(data_dir, monkeypatch):
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    from applypilot import web
    assert not web.check_password("")
    assert not web.check_password("anything")


def test_login_rate_limited(server):
    for _ in range(5):
        req(server + "/login", {"password": "bad"})
    s, _, _ = req(server + "/login", {"password": "correct horse"})
    assert s == 429


def test_profile_edit_persists_and_validates(server, data_dir):
    _, cookie = login(server)
    s, _, _ = req(server + "/profile", {"profile": "{not json", "resume": "r"}, cookie)
    assert s == 400
    s, _, _ = req(server + "/profile", {"profile": '{"a": 1}', "resume": "my resume"}, cookie)
    assert s == 200
    assert json.loads((data_dir / "profile.json").read_text()) == {"a": 1}
    assert (data_dir / "resume.txt").read_text() == "my resume"


def test_applications_via_web(server):
    _, cookie = login(server)
    req(server + "/applications/add", {"job_url": "https://x/9", "company": "Acme", "title": "Dev Intern"}, cookie)
    _, _, body = req(server + "/api/applications", cookie=cookie)
    apps = json.loads(body)
    assert apps[0]["company"] == "Acme"
    req(server + "/applications/update", {"id": apps[0]["id"], "status": "Interview", "notes": "", "follow_up_date": ""}, cookie)
    _, _, body = req(server + "/api/applications", cookie=cookie)
    assert json.loads(body)[0]["status"] == "Interview"


def test_seed_defaults_does_not_overwrite(data_dir):
    from applypilot import web
    (data_dir / "profile.json").write_text('{"mine": true}')
    web.seed_defaults()
    assert json.loads((data_dir / "profile.json").read_text()) == {"mine": True}
    assert (data_dir / "searches.yaml").exists()
    import yaml
    cfg = yaml.safe_load((data_dir / "searches.yaml").read_text())
    assert "intern" not in [t.lower() for t in cfg["exclude_titles"]]


def test_default_profile_has_no_invented_facts():
    import importlib.resources as r

    import applypilot
    p = json.loads((r.files(applypilot) / "defaults" / "profile.json").read_text())
    assert p["personal"]["email"] == "" and p["resume_facts"]["preserved_companies"] == []
    assert p["education"]["graduation_year"] == 2028


def test_location_filter_accepts_nested_and_flat_config(data_dir):
    from applypilot.discovery.jobspy import _load_location_config, _location_ok
    acc, rej = _load_location_config({"location": {"accept_patterns": ["India"], "reject_patterns": ["USA"]}})
    assert _location_ok("KA, India", acc, rej) and not _location_ok("NY, USA", acc, rej)
    assert _location_ok("Remote, USA", acc, rej)  # remote always accepted
    acc, rej = _load_location_config({"location_accept": ["Bengaluru"]})
    assert _location_ok("Bengaluru", acc, rej)


def test_jobspy_rows_dedupe_on_store(data_dir):
    import pandas as pd

    from applypilot import database
    from applypilot.discovery.jobspy import store_jobspy_results
    database.init_db()
    df = pd.DataFrame([{"job_url": "https://i/1", "title": "Dev Intern", "company": "Acme", "location": "KA, India",
                        "description": "d", "site": "indeed", "min_amount": None, "max_amount": None,
                        "currency": None, "interval": None, "job_url_direct": None}])
    conn = database.get_connection()
    assert store_jobspy_results(conn, df, "q")[0] == 1
    assert store_jobspy_results(conn, df, "q") == (0, 1)


def test_pipeline_discovery_switches(data_dir, monkeypatch):
    from applypilot import config, pipeline
    calls = []
    monkeypatch.setattr("applypilot.discovery.jobspy.run_discovery", lambda: calls.append("jobspy"))
    monkeypatch.setattr("applypilot.discovery.workday.run_workday_discovery", lambda workers=1: calls.append("workday"))
    monkeypatch.setattr("applypilot.discovery.smartextract.run_smart_extract", lambda workers=1: calls.append("smart"))
    monkeypatch.setattr(config, "load_search_config", lambda: {"enable_workday": False, "enable_smartextract": False})
    stats = pipeline._run_discover()
    assert calls == ["jobspy"] and stats["workday"] == "disabled"
    monkeypatch.setattr(config, "load_search_config", lambda: {})
    calls.clear()
    pipeline._run_discover()
    assert calls == ["jobspy", "workday", "smart"]


def test_scheduler_skips_score_without_llm_key(data_dir, monkeypatch):
    import subprocess
    from applypilot import scheduler
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "LLM_URL"):
        monkeypatch.delenv(k, raising=False)
    seen = []
    monkeypatch.setattr(scheduler.subprocess, "run", lambda cmd, **k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    scheduler.run_once()
    assert seen[0][-2:] == ["discover", "enrich"]
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    scheduler.run_once()
    assert seen[1][-1] == "score"


def test_rate_limit_applies_even_if_client_ip_changes_each_request(server):
    """Behind a proxy the visible IP can differ per request; total failures must still lock out."""
    from applypilot import web
    web._fails.clear()
    codes = []
    for i in range(web.GLOBAL_LIMIT + 2):
        r = urllib.request.Request(server + "/login", data=b"password=bad", headers={"X-Real-Ip": f"10.0.0.{i}"})
        try:
            codes.append(urllib.request.urlopen(r).status)
        except urllib.error.HTTPError as e:
            codes.append(e.code)
    assert codes[0] == 401 and codes[-1] == 429
    web._fails.clear()
