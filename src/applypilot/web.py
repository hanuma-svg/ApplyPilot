"""Authenticated web dashboard: login, jobs, application tracking, profile, health."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
import shutil
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from applypilot import tracking
from applypilot.config import APP_DIR, PROFILE_PATH, RESUME_PATH, SEARCH_CONFIG_PATH

COOKIE = "ap_session"
SESSION_TTL = 7 * 24 * 3600
MAX_BODY = 512 * 1024
_fail_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


# ── auth helpers ──────────────────────────────────────────────────────────

def session_key() -> bytes:
    """Signing key, generated once and persisted in the data dir (never in env or frontend)."""
    path = APP_DIR / ".session_key"
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip().encode()


def make_token(key: bytes, now: float | None = None) -> str:
    exp = str(int((now or time.time()) + SESSION_TTL))
    nonce = secrets.token_hex(8)
    body = f"{exp}.{nonce}"
    return f"{body}.{hmac.new(key, body.encode(), hashlib.sha256).hexdigest()}"


def verify_token(key: bytes, token: str, now: float | None = None) -> bool:
    try:
        exp, nonce, sig = token.split(".")
        good = hmac.new(key, f"{exp}.{nonce}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and float(exp) > (now or time.time())
    except (ValueError, AttributeError):
        return False


def check_password(supplied: str) -> bool:
    expected = os.environ.get("DASHBOARD_PASSWORD", "")
    if not expected:
        return False
    # hash both so comparison time doesn't depend on length
    a = hashlib.sha256(supplied.encode()).digest()
    b = hashlib.sha256(expected.encode()).digest()
    return hmac.compare_digest(a, b)


def rate_limited(ip: str, record: bool = False) -> bool:
    now = time.time()
    with _fail_lock:
        recent = [t for t in _fails.get(ip, []) if now - t < 900]
        if record:
            recent.append(now)
        _fails[ip] = recent
        return len(recent) >= 5


# ── data seeding ──────────────────────────────────────────────────────────

def seed_defaults() -> None:
    """Create profile/search config on first start; never overwrite existing user files."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    d = Path(__file__).parent / "defaults"
    for src, dst in ((d / "profile.json", PROFILE_PATH), (d / "searches.yaml", SEARCH_CONFIG_PATH)):
        if src.exists() and not dst.exists():
            shutil.copyfile(src, dst)


# ── HTML ──────────────────────────────────────────────────────────────────

CSS = """body{font-family:system-ui,sans-serif;background:#0f172a;color:#e2e8f0;margin:0;padding:1.5rem;max-width:1100px;margin:auto}
a{color:#7dd3fc}nav{display:flex;gap:1rem;margin-bottom:1.5rem;align-items:center}nav form{margin-left:auto}
table{width:100%;border-collapse:collapse}td,th{padding:.5rem;border-bottom:1px solid #334155;text-align:left;vertical-align:top;font-size:.9rem}
input,select,textarea,button{background:#1e293b;color:#e2e8f0;border:1px solid #475569;border-radius:6px;padding:.4rem}
button{cursor:pointer}textarea{width:100%;font-family:monospace}.card{background:#1e293b;padding:1rem;border-radius:8px;margin-bottom:1rem}
.muted{color:#94a3b8}.err{color:#fca5a5}"""


def page(title: str, body: str, nav: bool = True) -> str:
    n = ""
    if nav:
        n = ('<nav><strong>ApplyPilot</strong><a href="/">Jobs</a><a href="/applications">Applications</a>'
             '<a href="/profile">Profile</a><a href="/discovery">Discovery</a>'
             '<form method="post" action="/logout"><button>Log out</button></form></nav>')
    return (f"<!DOCTYPE html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body>{n}{body}</body></html>")


def e(v) -> str:
    return html.escape("" if v is None else str(v))


def login_page(error: str = "", configured: bool = True) -> str:
    if not configured:
        return page("Login", "<h1>ApplyPilot</h1><p class=err>DASHBOARD_PASSWORD is not set on the server, so login is "
                    "disabled. Set it in the service variables.</p>", nav=False)
    err = f"<p class=err>{e(error)}</p>" if error else ""
    return page("Login", f"<h1>ApplyPilot</h1>{err}<form method=post action=/login>"
                "<input type=password name=password placeholder=Password autofocus required> <button>Sign in</button></form>",
                nav=False)


def jobs_page() -> str:
    from applypilot.database import get_connection, init_db
    init_db()
    rows = get_connection().execute(
        "SELECT url,title,site,company,location,salary,fit_score,score_reasoning FROM jobs "
        "ORDER BY fit_score IS NULL, fit_score DESC, discovered_at DESC LIMIT 300").fetchall()
    if not rows:
        return page("Jobs", "<h2>Jobs</h2><p class=muted>No jobs discovered yet. Run discovery from the Discovery page.</p>")
    tr = ""
    for r in rows:
        score = f"{r['fit_score']}/10" if r["fit_score"] else "unscored"
        reason = " | ".join((r["score_reasoning"] or "").split("\n")[1:])[:420]
        tr += (f"<tr><td><a href='{e(r['url'])}' target=_blank rel=noopener>{e(r['title'])}</a><div class=muted>{e(r['company'] or r['site'])} &middot; {e(r['site'])}</div></td>"
               f"<td>{e(r['location'])}</td><td>{score}</td><td class=muted>{e(reason)}</td>"
               f"<td><form method=post action=/applications/add><input type=hidden name=job_url value='{e(r['url'])}'>"
               f"<input type=hidden name=title value='{e(r['title'])}'><input type=hidden name=company value='{e(r['company'] or r['site'])}'>"
               f"<button>Track</button></form></td></tr>")
    return page("Jobs", f"<h2>Jobs ({len(rows)})</h2><table><tr><th>Role</th><th>Location</th><th>Fit</th><th>Why</th><th></th></tr>{tr}</table>")


def applications_page(msg: str = "") -> str:
    apps = tracking.list_applications()
    opts = lambda cur: "".join(f"<option{' selected' if s == cur else ''}>{s}</option>" for s in tracking.STATUSES)
    tr = ""
    for a in apps:
        prep = ""
        if a["prepared_answers"]:
            try:
                d = json.loads(a["prepared_answers"])
                warn = "".join(f"<p class=err>Check: {e(w)}</p>" for w in d.get("warnings", []))
                need = ""
                if d.get("missing_info"):
                    need = f"<p class=err><b>Missing info (you must supply):</b> {e(', '.join(d['missing_info']))}</p>"
                qa = "".join(
                    f"<p><b>{e(x['question'])}</b><br>" + (
                        "<span class=err>Needs your input</span>" if x.get("needs_input") else e(x["answer"])) + "</p>"
                    for x in d.get("answers", []))
                prep = ("<details><summary>Prepared draft (AI-generated, review before use)</summary><div class=card>"
                        "<p class=err><b>DRAFT.</b> Written by AI from your saved profile and resume. Review and edit it; "
                        "nothing has been sent anywhere.</p>"
                        f"{warn}{need}<b>Why interested</b><p>{e(d.get('why_interested'))}</p>"
                        f"<b>Cover note</b><p>{e(d.get('cover_note'))}</p>{qa}"
                        f"<b>Eligibility concerns</b><p>{e(', '.join(d.get('eligibility_concerns', [])) or 'none')}</p></div></details>")
            except ValueError:
                pass
        tr += (f"<tr><td>{e(a['company'])}<br><a href='{e(a['job_url'])}' target=_blank rel=noopener>{e(a['title'] or a['job_url'])}</a>{prep}</td>"
               f"<td><form method=post action=/applications/update><input type=hidden name=id value={a['id']}>"
               f"<select name=status>{opts(a['status'])}</select><br>"
               f"<input type=date name=follow_up_date value='{e(a['follow_up_date'])}' title='follow-up'><br>"
               f"<input name=notes value='{e(a['notes'])}' placeholder=notes><button>Save</button></form>"
               f"<form method=post action=/applications/prepare><input type=hidden name=id value={a['id']}><button>Draft answers (AI)</button></form></td>"
               f"<td class=muted>applied: {e(a['applied_date'] or '-')}<br>updated: {e(a['updated_at'])}</td></tr>")
    add = ("<form class=card method=post action=/applications/add><b>Add manually</b><br>"
           "<input name=company placeholder=Company> <input name=title placeholder=Title> "
           "<input name=job_url placeholder='Job URL' required size=40> <button>Add</button></form>")
    note = "<p class=muted>Drafts are for your review. ApplyPilot never submits an application for you here.</p>"
    return page("Applications", f"<h2>Applications</h2>{f'<p>{e(msg)}</p>' if msg else ''}{note}{add}<table>{tr}</table>")


def profile_page(msg: str = "") -> str:
    prof = PROFILE_PATH.read_text() if PROFILE_PATH.exists() else "{}"
    res = RESUME_PATH.read_text() if RESUME_PATH.exists() else ""
    return page("Profile", f"<h2>Profile</h2>{f'<p>{e(msg)}</p>' if msg else ''}"
                f"<form method=post action=/profile><h3>profile.json</h3><textarea name=profile rows=22>{e(prof)}</textarea>"
                f"<h3>Resume (plain text)</h3><textarea name=resume rows=18>{e(res)}</textarea><br><button>Save</button></form>")


def ai_check() -> str:
    """One tiny LLM call (about 20 tokens) to prove the configured provider and model work. Never prints the key."""
    import re
    try:
        from applypilot.llm import _detect_provider, get_client
        base, model, _key = _detect_provider()
        host = urlparse(base).netloc
        t0 = time.time()
        reply = get_client().chat([{"role": "user", "content": "Reply with the single word OK."}],
                                  max_tokens=16, temperature=0.0)
        return f"AI check passed: {host}, model {model}, {time.time() - t0:.1f}s, reply: {reply.strip()[:40]!r}"
    except Exception as ex:
        msg = re.sub(r"(key=|Bearer\s+)[^\s&'\"]+", r"\1***", str(ex))
        return f"AI check FAILED: {msg[:300]}"


def discovery_page(msg: str = "") -> str:
    from applypilot import scheduler
    logs = "".join(f"<li><a href='/discovery/log?name={e(n)}'>{e(n)}</a></li>" for n in scheduler.recent_logs(10)) or "<li class=muted>none yet</li>"
    iv = os.environ.get("DISCOVERY_INTERVAL_HOURS", "")
    sched = f"every {e(iv)}h" if iv and float(iv) > 0 else "disabled (set DISCOVERY_INTERVAL_HOURS)"
    return page("Discovery", f"<h2>Discovery</h2>{f'<p>{e(msg)}</p>' if msg else ''}<p>Schedule: {sched}</p>"
                "<form method=post action=/discovery/run><button>Run discovery now</button></form>"
                "<form method=post action=/ai/test><button>Test AI connection</button> "
                "<span class=muted>one tiny request, shows the model used</span></form><h3>Recent runs</h3><ul>"
                f"{logs}</ul>")


# ── handler ───────────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "ApplyPilot"
    key: bytes = b""

    def log_message(self, fmt, *args):  # no query strings / cookies in logs
        print(f"{self.address_string()} {self.command} {urlparse(self.path).path} -> {args[1] if len(args) > 1 else ''}", flush=True)

    # plumbing
    def _send(self, code: int, body: str | bytes, ctype="text/html; charset=utf-8", headers: dict | None = None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to: str, headers: dict | None = None):
        self._send(303, "", headers={"Location": to, **(headers or {})})

    def _authed(self) -> bool:
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return COOKIE in c and verify_token(self.key, c[COOKIE].value)

    def _form(self) -> dict[str, str]:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("body too large")
        return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode(), keep_blank_values=True).items()}

    def _ip(self) -> str:
        return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[-1].strip()

    def _secure_cookie_attrs(self) -> str:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        return f"Path=/; HttpOnly; SameSite=Strict{secure}"

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc == self.headers.get("Host")

    # routes
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send(200, json.dumps({"status": "ok"}), "application/json")
        if path == "/login":
            return self._send(200, login_page(configured=bool(os.environ.get("DASHBOARD_PASSWORD"))))
        if not self._authed():
            if path.startswith("/api/"):
                return self._send(401, json.dumps({"error": "unauthorized"}), "application/json")
            return self._redirect("/login")
        try:
            if path == "/":
                return self._send(200, jobs_page())
            if path == "/applications":
                return self._send(200, applications_page())
            if path == "/profile":
                return self._send(200, profile_page())
            if path == "/discovery":
                return self._send(200, discovery_page())
            if path == "/discovery/log":
                from applypilot.config import LOG_DIR
                name = Path(parse_qs(urlparse(self.path).query).get("name", [""])[0]).name
                f = LOG_DIR / name
                if name.startswith("discovery-") and f.is_file():
                    return self._send(200, f.read_text(errors="replace")[-20000:], "text/plain; charset=utf-8")
                return self._send(404, "not found", "text/plain")
            if path == "/api/applications":
                return self._send(200, json.dumps(tracking.list_applications()), "application/json")
        except Exception as ex:  # noqa: BLE001 - keep serving
            return self._send(500, f"Error: {ex}", "text/plain")
        self._send(404, page("Not found", "<p>Not found</p>"))

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if not self._same_origin():
                return self._send(403, "bad origin", "text/plain")
            form = self._form()
            if path == "/login":
                ip = self._ip()
                if rate_limited(ip):
                    return self._send(429, login_page("Too many attempts. Try again in 15 minutes."))
                if check_password(form.get("password", "")):
                    tok = make_token(self.key)
                    return self._redirect("/", {"Set-Cookie": f"{COOKIE}={tok}; Max-Age={SESSION_TTL}; {self._secure_cookie_attrs()}"})
                rate_limited(ip, record=True)
                return self._send(401, login_page("Wrong password.", configured=bool(os.environ.get("DASHBOARD_PASSWORD"))))
            if path == "/logout":
                return self._redirect("/login", {"Set-Cookie": f"{COOKIE}=; Max-Age=0; {self._secure_cookie_attrs()}"})
            if not self._authed():
                return self._send(401, "unauthorized", "text/plain")
            if path == "/ai/test":
                return self._send(200, discovery_page(ai_check()))
            if path == "/applications/add":
                tracking.create_application(form.get("job_url", ""), form.get("company", ""), form.get("title", ""))
                return self._redirect("/applications")
            if path == "/applications/update":
                tracking.update_application(int(form["id"]), status=form.get("status"),
                                            notes=form.get("notes", ""), follow_up_date=form.get("follow_up_date") or None)
                return self._redirect("/applications")
            if path == "/applications/prepare":
                from applypilot.prepare import prepare_application
                try:
                    prepare_application(int(form["id"]))
                    return self._send(200, applications_page("Draft saved. Review it below before applying yourself."))
                except Exception as ex:  # noqa: BLE001
                    return self._send(200, applications_page(f"Could not prepare: {ex}"))
            if path == "/profile":
                json.loads(form.get("profile", ""))  # validate before writing
                PROFILE_PATH.write_text(form["profile"])
                RESUME_PATH.write_text(form.get("resume", ""))
                PROFILE_PATH.chmod(0o600)
                return self._send(200, profile_page("Saved."))
            if path == "/discovery/run":
                from applypilot import scheduler
                threading.Thread(target=scheduler.run_once, daemon=True).start()
                return self._send(200, discovery_page("Discovery started in the background. Refresh to see its log."))
        except json.JSONDecodeError as ex:
            return self._send(400, profile_page(f"Invalid JSON: {ex}"))
        except (ValueError, KeyError) as ex:
            return self._send(400, f"Bad request: {ex}", "text/plain")
        except Exception as ex:  # noqa: BLE001
            return self._send(500, f"Error: {ex}", "text/plain")
        self._send(404, "not found", "text/plain")


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    from applypilot.config import ensure_dirs, load_env
    load_env()
    ensure_dirs()
    seed_defaults()
    tracking.init_tracking()
    Handler.key = session_key()
    return ThreadingHTTPServer((host, port), Handler)


def serve(host: str = "0.0.0.0", port: int = 8080) -> None:
    srv = make_server(host, port)
    from applypilot import scheduler
    try:
        scheduler.start_background(float(os.environ.get("DISCOVERY_INTERVAL_HOURS", "0") or 0))
    except ValueError:
        print("Ignoring invalid DISCOVERY_INTERVAL_HOURS", flush=True)
    if not os.environ.get("DASHBOARD_PASSWORD"):
        print("WARNING: DASHBOARD_PASSWORD not set; login disabled, nothing is served except /health", flush=True)
    print(f"Serving dashboard on http://{host}:{port} (data dir: {APP_DIR})", flush=True)
    srv.serve_forever()
