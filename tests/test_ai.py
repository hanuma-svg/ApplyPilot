# ruff: noqa: F811
import json

from tests.test_core import login, req, server  # noqa: F401

RESPONSE = """SCORE: 8
KEYWORDS: Python, React, PostgreSQL
REASONING: Internship in a target area; the resume shows Python and React projects.
MISSING: Docker
ELIGIBILITY: none"""


class FakeClient:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _jobs(data_dir, n):
    from applypilot import config, database
    config.ensure_dirs()
    config.RESUME_PATH.write_text("Python React PostgreSQL student")
    conn = database.init_db()
    for i in range(n):
        conn.execute("INSERT INTO jobs (url, title, site, full_description) VALUES (?, ?, 'indeed', 'Build things')",
                     (f"https://x/{i}", f"Dev Intern {i}"))
    conn.commit()
    return conn


def test_score_parsing_and_storage_format(data_dir):
    from applypilot.scoring import scorer
    r = scorer._parse_score_response(RESPONSE)
    assert r["score"] == 8 and r["missing"] == "Docker" and r["eligibility"] == "none"
    text = scorer.format_reasoning(r)
    lines = text.split("\n")
    assert lines[0] == "Python, React, PostgreSQL" and "Missing: Docker" in text and "Eligibility" not in text
    # old three-line responses still parse
    old = scorer._parse_score_response("SCORE: 5\nKEYWORDS: a\nREASONING: ok")
    assert old["score"] == 5 and old["missing"] == ""


def test_scoring_uses_zero_temperature_and_preferences_and_rubric(data_dir, monkeypatch):
    from applypilot import config
    from applypilot.scoring import scorer
    config.ensure_dirs()
    config.PROFILE_PATH.write_text(json.dumps({"preferences": {"locations": ["Bengaluru"]}, "education": {"grad": 2028}}))
    fake = FakeClient([RESPONSE])
    monkeypatch.setattr(scorer, "get_client", lambda: fake)
    out = scorer.score_job("resume text", {"title": "Dev Intern", "site": "indeed", "company": "Acme",
                                          "location": "Bengaluru", "full_description": "d"})
    msgs, kw = fake.calls[0]
    assert kw["temperature"] == 0.0 and out["score"] == 8
    user = msgs[1]["content"]
    assert "COMPANY: Acme" in user and "Bengaluru" in user and "2028" in user
    assert "caps the score at 3" in msgs[0]["content"] and "Never assume skills" in msgs[0]["content"]


def test_failed_scoring_is_not_stored_as_zero_and_is_retried(data_dir, monkeypatch):
    from applypilot.scoring import scorer
    conn = _jobs(data_dir, 2)
    fake = FakeClient([RuntimeError("429 quota"), RESPONSE])
    monkeypatch.setattr(scorer, "get_client", lambda: fake)
    res = scorer.run_scoring()
    assert res["scored"] == 1 and res["errors"] == 1
    rows = {r["url"]: r["fit_score"] for r in conn.execute("SELECT url, fit_score FROM jobs")}
    assert sorted(rows.values(), key=lambda v: v is None) == [8, None]  # failed one stays NULL (not 0)
    fake2 = FakeClient([RESPONSE])
    monkeypatch.setattr(scorer, "get_client", lambda: fake2)
    assert scorer.run_scoring()["scored"] == 1  # picked up again on the next run
    assert conn.execute("SELECT count(*) FROM jobs WHERE fit_score IS NULL").fetchone()[0] == 0


def test_scoring_stops_after_consecutive_failures_to_save_api_calls(data_dir, monkeypatch):
    from applypilot.scoring import scorer
    _jobs(data_dir, 10)
    fake = FakeClient([RuntimeError("model not found")] * 10)
    monkeypatch.setattr(scorer, "get_client", lambda: fake)
    res = scorer.run_scoring()
    assert len(fake.calls) == scorer.MAX_CONSECUTIVE_FAILURES and res["scored"] == 0


def test_scores_are_committed_one_by_one(data_dir, monkeypatch):
    from applypilot.scoring import scorer
    conn = _jobs(data_dir, 3)
    seen = []

    class Spy(FakeClient):
        def chat(self, messages, **kw):
            seen.append(conn.execute("SELECT count(*) FROM jobs WHERE fit_score IS NOT NULL").fetchone()[0])
            return super().chat(messages, **kw)
    monkeypatch.setattr(scorer, "get_client", lambda: Spy([RESPONSE] * 3))
    scorer.run_scoring()
    assert seen == [0, 1, 2]  # each score was saved before the next call


# ── drafting ──────────────────────────────────────────────────────────────

GOOD_DRAFT = {"why_interested": "I build web apps with React.", "relevant_skills": ["Python"],
              "relevant_projects": [{"name": "P1", "why_relevant": "Used PostgreSQL"}],
              "cover_note": "I am a student at PES University graduating 2028.",
              "eligibility_concerns": [], "missing_info": ["availability"],
              "answers": [{"question": "Why us?", "answer": "I like your product.", "needs_input": False},
                          {"question": "Start date?", "answer": "", "needs_input": False},
                          "junk"]}


def _app(data_dir):
    from applypilot import config, tracking
    config.ensure_dirs()
    config.PROFILE_PATH.write_text(json.dumps({"education": "PES University, B.Tech CSE, 2028"}))
    config.RESUME_PATH.write_text("PES University B.Tech CSE 2028. Built P1 with React and PostgreSQL.")
    tracking.init_tracking()
    return tracking.create_application("https://x/1", "Acme", "Dev Intern")["id"]


def test_parse_response_normalises_answers():
    from applypilot.prepare import parse_response
    d = parse_response(json.dumps(GOOD_DRAFT))
    assert len(d["answers"]) == 2  # junk entry dropped
    assert d["answers"][1]["needs_input"] is True  # empty answer is forced to "needs your input"
    assert parse_response('{"cover_note": "x"}')["answers"] == []


def test_ungrounded_numbers_are_flagged():
    from applypilot.prepare import ungrounded_figures
    src = ("Resume: CGPA 8.4, 2028 batch, built 3 projects",)
    ok = {"why_interested": "I built 3 projects.", "cover_note": "Graduating 2028 with 8.4 CGPA.", "answers": []}
    assert ungrounded_figures(ok, *src) == []
    bad = {"why_interested": "I improved latency by 40%.", "cover_note": "Led a team of 12.",
           "answers": [{"answer": "I have 5 years of experience"}], "relevant_projects": []}
    assert set(ungrounded_figures(bad, *src)) == {"40%", "12", "5"}


def test_prepare_marks_draft_and_flags_invented_figures(data_dir):
    from applypilot import tracking
    from applypilot.prepare import prepare_application
    aid = _app(data_dir)
    invented = dict(GOOD_DRAFT, cover_note="I increased throughput by 300%.")
    fake = FakeClient([json.dumps(invented)])
    out = prepare_application(aid, client=fake)
    assert out["status"] == "Ready for review"
    d = json.loads(tracking.get_application(aid)["prepared_answers"])
    assert d["draft"] is True and d["generated_at"]
    assert any("300%" in w for w in d["warnings"])
    system = fake.calls[0][0][0]["content"]
    assert "Never make up an answer" in system and "needs_input" in system and "ONLY facts" in system


def test_prepare_failure_keeps_application_and_does_not_invent(data_dir):
    import pytest

    from applypilot import tracking
    from applypilot.prepare import prepare_application
    aid = _app(data_dir)
    with pytest.raises(RuntimeError):
        prepare_application(aid, client=FakeClient([RuntimeError("quota")]))
    a = tracking.get_application(aid)
    assert a["status"] == "Shortlisted" and not a["prepared_answers"] and "prepare failed" in a["notes"]


def test_dashboard_labels_draft_and_shows_needs_input(server, data_dir):
    from applypilot import tracking
    from applypilot.prepare import prepare_application
    aid = _app(data_dir)
    prepare_application(aid, client=FakeClient([json.dumps(dict(GOOD_DRAFT, cover_note="Raised revenue 90%."))]))
    _, cookie = login(server)
    _, _, body = req(server + "/applications", cookie=cookie)
    assert "review before use" in body and "DRAFT" in body and "nothing has been sent" in body
    assert "Needs your input" in body and "Check: Contains &#x27;90%&#x27;" in body
    assert tracking.get_application(aid)["status"] == "Ready for review"  # never auto-advanced to Applied


# ── AI connection check and model default ─────────────────────────────────

def test_default_gemini_model_is_not_the_retired_one(data_dir, monkeypatch):
    from applypilot import llm
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    for v in ("LLM_URL", "LLM_MODEL", "OPENAI_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    assert llm._detect_provider()[1] == llm.GEMINI_DEFAULT_MODEL != "gemini-2.0-flash"
    monkeypatch.setenv("LLM_MODEL", "custom")
    assert llm._detect_provider()[1] == "custom"


def test_ai_check_route_needs_login_and_never_prints_key(server, data_dir, monkeypatch):
    from applypilot import llm
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET123")
    monkeypatch.setattr(llm, "_instance", None)

    class Boom:
        def chat(self, *a, **k):
            raise RuntimeError("404 for url https://g/v1beta/models/m:generateContent?key=SECRET123 not found")
    monkeypatch.setattr(llm, "get_client", lambda: Boom())
    s, _, _ = req(server + "/ai/test", {})
    assert s == 401
    _, cookie = login(server)
    s, _, body = req(server + "/ai/test", {}, cookie)
    assert s == 200 and "AI check FAILED" in body and "SECRET123" not in body and "key=***" in body
    monkeypatch.setattr(llm, "get_client", lambda: FakeClient(["OK"]))
    _, _, body = req(server + "/ai/test", {}, cookie)
    assert "AI check passed" in body and llm.GEMINI_DEFAULT_MODEL in body and "SECRET123" not in body
