# ruff: noqa: F811
import io
import json
import sqlite3
import zipfile

import pytest

from tests.test_core import login, req, server  # noqa: F401


def _populate(config):
    from applypilot import database, tracking
    config.ensure_dirs()
    database.init_db()
    tracking.init_tracking()
    conn = database.get_connection()
    conn.execute("INSERT INTO jobs (url, title, site) VALUES ('https://x/1', 'Dev Intern', 'Acme')")
    conn.commit()
    tracking.create_application("https://x/1", "Acme", "Dev Intern")
    config.PROFILE_PATH.write_text('{"name": "Test"}')
    config.RESUME_PATH.write_text("my real resume")
    (config.APP_DIR / ".session_key").write_text("SECRET-KEY")
    (config.APP_DIR / ".env").write_text("GEMINI_API_KEY=SECRET")
    (config.COVER_LETTER_DIR).mkdir(parents=True, exist_ok=True)
    (config.COVER_LETTER_DIR / "a.txt").write_text("letter")


def test_backup_contains_data_and_no_secrets(data_dir):
    from applypilot import backup, config
    _populate(config)
    z = zipfile.ZipFile(io.BytesIO(backup.create_backup()))
    names = set(z.namelist())
    assert {"manifest.json", "applypilot.db", "profile.json", "resume.txt", "cover_letters/a.txt"} <= names
    blob = b"".join(z.read(n) for n in names)
    assert b"SECRET" not in blob
    assert not any(n.startswith(".") or "session" in n or "env" in n for n in names)


def test_restore_round_trip_replaces_data_and_saves_previous(data_dir):
    from applypilot import backup, config, database
    _populate(config)
    data = backup.create_backup()
    # damage current state
    conn = database.get_connection()
    conn.execute("DELETE FROM jobs")
    conn.execute("DELETE FROM applications")
    conn.commit()
    config.RESUME_PATH.write_text("OVERWRITTEN")
    result = backup.restore_backup(data)
    assert config.RESUME_PATH.read_text() == "my real resume"
    c = sqlite3.connect(config.DB_PATH)
    assert c.execute("SELECT site FROM jobs").fetchone()[0] == "Acme"
    assert c.execute("SELECT count(*) FROM applications").fetchone()[0] == 1
    assert (config.APP_DIR / ".session_key").read_text() == "SECRET-KEY"  # untouched by restore
    prev = zipfile.ZipFile(result["previous_data_saved_to"])
    assert prev.read("resume.txt") == b"OVERWRITTEN"  # what was there before is recoverable


def test_restore_rejects_tampered_or_hostile_backups_and_changes_nothing(data_dir):
    from applypilot import backup, config
    _populate(config)
    good = backup.create_backup()

    def rewrite(mutate):
        zin = zipfile.ZipFile(io.BytesIO(good))
        files = {n: zin.read(n) for n in zin.namelist()}
        mutate(files)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zo:
            for n, v in files.items():
                zo.writestr(n, v)
        return buf.getvalue()

    tampered = rewrite(lambda f: f.__setitem__("resume.txt", b"evil"))
    with pytest.raises(ValueError, match="checksum"):
        backup.restore_backup(tampered)

    def add_traversal(f):
        m = json.loads(f["manifest.json"])
        m["files"]["../../etc/evil"] = {"sha256": "0", "bytes": 1}
        f["manifest.json"] = json.dumps(m).encode()
        f["../../etc/evil"] = b"x"
    with pytest.raises(ValueError, match="unexpected path"):
        backup.restore_backup(rewrite(add_traversal))

    def add_secret(f):
        m = json.loads(f["manifest.json"])
        import hashlib
        m["files"][".session_key"] = {"sha256": hashlib.sha256(b"k").hexdigest(), "bytes": 1}
        f["manifest.json"] = json.dumps(m).encode()
        f[".session_key"] = b"k"
    with pytest.raises(ValueError, match="unexpected path"):
        backup.restore_backup(rewrite(add_secret))

    with pytest.raises(ValueError, match="not a valid"):
        backup.restore_backup(b"garbage")
    assert config.RESUME_PATH.read_text() == "my real resume"


def test_restore_rejects_corrupt_database(data_dir):
    import hashlib

    from applypilot import backup, config
    _populate(config)
    bad = b"this is not a sqlite database" * 50
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"files": {"applypilot.db": {"sha256": hashlib.sha256(bad).hexdigest(), "bytes": len(bad)}}}))
        z.writestr("applypilot.db", bad)
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        backup.restore_backup(buf.getvalue())
    assert sqlite3.connect(config.DB_PATH).execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_snapshot_local_keeps_only_recent(data_dir, monkeypatch):
    from applypilot import backup, config
    _populate(config)
    d = config.APP_DIR / "backups"
    d.mkdir(exist_ok=True)
    for i in range(10):
        (d / f"auto-2020010{i % 10}T000000.zip").write_bytes(b"x")
    backup.snapshot_local(keep=3)
    assert len(list(d.glob("auto-*.zip"))) == 3
    newest = sorted(d.glob("auto-*.zip"))[-1]
    assert "manifest.json" in zipfile.ZipFile(newest).namelist()


def test_export_route_requires_login_and_downloads_zip(server, data_dir):
    from applypilot import config
    _populate(config)
    s, _, _ = req(server + "/export")
    assert s in (303, 401)
    _, cookie = login(server)
    import urllib.request
    r = urllib.request.Request(server + "/export", headers={"Cookie": cookie})
    with urllib.request.urlopen(r) as resp:
        body = resp.read()
        assert resp.status == 200 and resp.headers["Content-Type"] == "application/zip"
        assert "attachment" in resp.headers["Content-Disposition"]
    assert "applypilot.db" in zipfile.ZipFile(io.BytesIO(body)).namelist()


def test_cli_backup_and_restore_need_confirmation(data_dir, tmp_path):
    from typer.testing import CliRunner

    from applypilot import config
    from applypilot.cli import app
    _populate(config)
    out = tmp_path / "b.zip"
    r = CliRunner().invoke(app, ["backup", str(out)])
    assert r.exit_code == 0 and out.exists()
    config.RESUME_PATH.write_text("changed")
    r = CliRunner().invoke(app, ["restore", str(out)])
    assert r.exit_code == 2 and config.RESUME_PATH.read_text() == "changed"
    r = CliRunner().invoke(app, ["restore", str(out), "--yes"])
    assert r.exit_code == 0 and config.RESUME_PATH.read_text() == "my real resume"
