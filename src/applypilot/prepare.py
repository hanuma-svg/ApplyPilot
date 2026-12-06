"""Application preparation: draft answers from the real profile + resume. Never submits anything."""

from __future__ import annotations

import json
import re

from applypilot.config import RESUME_PATH, load_profile
from applypilot.database import get_connection
from applypilot.tracking import STATUSES, get_application, update_application

PROMPT = """You prepare job-application material for a student candidate.
STRICT RULES:
- Use ONLY facts present in the PROFILE and RESUME below. Never invent experience, employers, metrics,
  grades, dates, qualifications or links.
- If the job needs information not present (phone number, CGPA, notice period, availability dates, etc.),
  list it in "missing_info" instead of guessing.
- Note any eligibility requirement the candidate does not clearly meet in "eligibility_concerns".
Respond with ONE JSON object and nothing else:
{"why_interested": str, "relevant_skills": [str], "relevant_projects": [{"name": str, "why_relevant": str}],
 "cover_note": str, "eligibility_concerns": [str], "missing_info": [str]}"""


def parse_response(text: str) -> dict:
    """Extract and validate the JSON object from an LLM reply."""
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        raise ValueError("no JSON object in model response")
    data = json.loads(m.group(0))
    for key, typ in (("why_interested", str), ("cover_note", str), ("relevant_skills", list),
                     ("relevant_projects", list), ("eligibility_concerns", list), ("missing_info", list)):
        if not isinstance(data.get(key), typ):
            data[key] = typ()
    return data


def build_messages(profile: dict, resume: str, job: dict) -> list[dict]:
    job_text = (f"TITLE: {job.get('title')}\nCOMPANY: {job.get('company') or job.get('site')}\n"
                f"LOCATION: {job.get('location', 'N/A')}\n\nDESCRIPTION:\n"
                f"{(job.get('full_description') or job.get('description') or '')[:6000]}")
    return [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": f"PROFILE:\n{json.dumps(profile)}\n\nRESUME:\n{resume}\n\nJOB:\n{job_text}"},
    ]


def prepare_application(app_id: int, client=None) -> dict:
    """Draft answers for a tracked application and move it to 'Ready for review'."""
    app = get_application(app_id)
    if not app:
        raise KeyError(app_id)
    if not RESUME_PATH.exists() or not RESUME_PATH.read_text(encoding="utf-8").strip():
        raise RuntimeError("No resume saved. Add your resume text on the Profile page first.")
    profile = load_profile()
    resume = RESUME_PATH.read_text(encoding="utf-8")
    row = get_connection().execute("SELECT * FROM jobs WHERE url = ?", (app["job_url"],)).fetchone()
    job = dict(row) if row else {}
    job.setdefault("title", app["title"])
    job["company"] = app["company"]

    update_application(app_id, status="Preparing")
    try:
        if client is None:
            from applypilot.llm import get_client
            client = get_client()
        raw = client.chat(build_messages(profile, resume, job), max_tokens=1500, temperature=0.2)
        result = parse_response(raw)
    except Exception as e:
        update_application(app_id, status="Shortlisted", notes=((app.get("notes") or "") + f"\n[prepare failed: {e}]").strip())
        raise
    assert "Ready for review" in STATUSES
    return update_application(app_id, status="Ready for review", prepared_answers=json.dumps(result),
                              resume_used=str(RESUME_PATH.name))
