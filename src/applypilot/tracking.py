"""Persistent application tracking (SQLite, same DB as jobs)."""

from __future__ import annotations

from datetime import UTC, datetime

from applypilot.database import get_connection, init_db

STATUSES = [
    "Discovered", "Shortlisted", "Preparing", "Ready for review",
    "Applied", "Interview", "Rejected", "Offer", "Withdrawn",
]

FIELDS = ["company", "title", "job_url", "applied_date", "status", "resume_used",
          "notes", "follow_up_date", "prepared_answers"]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def init_tracking() -> None:
    init_db()
    conn = get_connection()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS applications (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            company          TEXT NOT NULL DEFAULT '',
            title            TEXT NOT NULL DEFAULT '',
            job_url          TEXT NOT NULL UNIQUE,
            applied_date     TEXT,
            status           TEXT NOT NULL DEFAULT 'Discovered',
            resume_used      TEXT,
            notes            TEXT,
            follow_up_date   TEXT,
            prepared_answers TEXT,
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL
        )""")
    conn.commit()


def create_application(job_url: str, company: str = "", title: str = "", status: str = "Discovered",
                       **extra) -> dict:
    """Create a record, or return the existing one for the same URL."""
    init_tracking()
    job_url = (job_url or "").strip()
    if not job_url:
        raise ValueError("job_url is required")
    if status not in STATUSES:
        raise ValueError(f"invalid status: {status}")
    conn = get_connection()
    row = conn.execute("SELECT * FROM applications WHERE job_url = ?", (job_url,)).fetchone()
    if row:
        return dict(row)
    now = _now()
    vals = {k: extra.get(k) for k in ("resume_used", "notes", "follow_up_date", "applied_date")}
    conn.execute(
        "INSERT INTO applications (company, title, job_url, status, resume_used, notes, follow_up_date,"
        " applied_date, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (company, title, job_url, status, vals["resume_used"], vals["notes"], vals["follow_up_date"],
         vals["applied_date"], now, now),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM applications WHERE job_url = ?", (job_url,)).fetchone())


def update_application(app_id: int, **changes) -> dict:
    init_tracking()
    conn = get_connection()
    row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    if not row:
        raise KeyError(app_id)
    allowed = {k: v for k, v in changes.items() if k in FIELDS and k != "job_url"}
    if "status" in allowed:
        if allowed["status"] not in STATUSES:
            raise ValueError(f"invalid status: {allowed['status']}")
        if allowed["status"] == "Applied" and not (allowed.get("applied_date") or row["applied_date"]):
            allowed["applied_date"] = _now()[:10]
    if allowed:
        sets = ", ".join(f"{k} = ?" for k in allowed)
        conn.execute(f"UPDATE applications SET {sets}, updated_at = ? WHERE id = ?",
                     (*allowed.values(), _now(), app_id))
        conn.commit()
    return dict(conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone())


def list_applications() -> list[dict]:
    init_tracking()
    rows = get_connection().execute("SELECT * FROM applications ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def get_application(app_id: int) -> dict | None:
    init_tracking()
    r = get_connection().execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    return dict(r) if r else None
