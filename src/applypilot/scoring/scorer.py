"""Job fit scoring: LLM-powered evaluation of candidate-job match quality.

Scores jobs on a 1-10 scale by comparing the user's resume against each
job description. All personal data is loaded at runtime from the user's
profile and resume file.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone

from applypilot.config import RESUME_PATH, load_profile
from applypilot.database import get_connection, get_jobs_by_stage
from applypilot.llm import get_client

log = logging.getLogger(__name__)

MAX_CONSECUTIVE_FAILURES = 3


# ── Scoring Prompt ────────────────────────────────────────────────────────

SCORE_PROMPT = """You are a job fit evaluator for an early-career candidate (a student looking for internships and entry-level roles). Given the candidate's resume and preferences and a job posting, score how well the candidate fits.

SCORING SCALE (use the whole range, be consistent):
- 9-10: Internship or entry-level role in a target area (software engineering, full stack, frontend, backend, AI/ML), location acceptable, and the candidate already has most of the named skills.
- 7-8: Good match: target area and acceptable location, candidate has several named skills, gaps are learnable.
- 5-6: Partial: relevant area but key skills missing, or location/eligibility is doubtful.
- 3-4: Weak: different specialisation, or needs clearly more experience than the candidate has.
- 1-2: Wrong field, senior or experienced-only role, or the candidate is ineligible (location, graduation year, citizenship).

RULES:
- Use only what the resume and preferences actually say. Never assume skills or experience the candidate has not listed.
- Requiring 2+ years of professional experience, or a senior title, caps the score at 3.
- Penalise clear mismatches with the candidate's stated location, role types and graduation year.
- Base the score on the posting's real requirements, not on how well it is written.

RESPOND IN EXACTLY THIS FORMAT (no other text, one line each):
SCORE: [1-10]
KEYWORDS: [comma-separated skills from the posting that the candidate has or could credibly claim]
REASONING: [2-3 sentences: why this score, naming the specific matching skills or gaps]
MISSING: [required qualifications or skills the candidate does not show on the resume, or "none"]
ELIGIBILITY: [concerns about location, graduation year, work authorisation, duration or similar, or "none"]"""


def _parse_score_response(response: str) -> dict:
    """Parse the LLM's score response into structured data.

    Args:
        response: Raw LLM response text.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    score = 0
    keywords = ""
    reasoning = response
    missing = ""
    eligibility = ""

    for line in response.split("\n"):
        line = line.strip()
        if line.startswith("SCORE:"):
            try:
                score = int(re.search(r"\d+", line).group())
                score = max(1, min(10, score))
            except (AttributeError, ValueError):
                score = 0
        elif line.startswith("KEYWORDS:"):
            keywords = line.replace("KEYWORDS:", "").strip()
        elif line.startswith("REASONING:"):
            reasoning = line.replace("REASONING:", "").strip()
        elif line.startswith("MISSING:"):
            missing = line.replace("MISSING:", "").strip()
        elif line.startswith("ELIGIBILITY:"):
            eligibility = line.replace("ELIGIBILITY:", "").strip()

    return {"score": score, "keywords": keywords, "reasoning": reasoning, "missing": missing,
            "eligibility": eligibility}


def format_reasoning(r: dict) -> str:
    """Stored in jobs.score_reasoning: line 1 keywords, then the explanation, missing skills, eligibility."""
    lines = [r.get("keywords", ""), r.get("reasoning", "")]
    if r.get("missing") and r["missing"].lower() != "none":
        lines.append(f"Missing: {r['missing']}")
    if r.get("eligibility") and r["eligibility"].lower() != "none":
        lines.append(f"Eligibility: {r['eligibility']}")
    return "\n".join(lines)


def _preferences_text() -> str:
    """Candidate preferences (roles, locations, duration, education) from profile.json, if present."""
    try:
        prof = load_profile()
    except (FileNotFoundError, ValueError):
        return ""
    keep = {k: prof[k] for k in ("preferences", "education") if k in prof}
    return json.dumps(keep) if keep else ""


def score_job(resume_text: str, job: dict) -> dict:
    """Score a single job against the resume.

    Args:
        resume_text: The candidate's full resume text.
        job: Job dict with keys: title, site, location, full_description.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job.get('company') or job['site']}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )

    messages = [
        {"role": "system", "content": SCORE_PROMPT},
        {"role": "user", "content": (
            f"RESUME:\n{resume_text}\n\n---\n\n"
            + (f"CANDIDATE PREFERENCES (location, role type, duration, eligibility; penalise mismatches):\n"
               f"{_preferences_text()}\n\n---\n\n" if _preferences_text() else "")
            + f"JOB POSTING:\n{job_text}")},
    ]

    try:
        client = get_client()
        response = client.chat(messages, max_tokens=600, temperature=0.0)
        return _parse_score_response(response)
    except Exception as e:
        log.error("LLM error scoring job '%s': %s", job.get("title", "?"), e)
        return {"score": 0, "keywords": "", "reasoning": f"LLM error: {e}", "failed": True}


def run_scoring(limit: int = 0, rescore: bool = False) -> dict:
    """Score unscored jobs that have full descriptions.

    Args:
        limit: Maximum number of jobs to score in this run.
        rescore: If True, re-score all jobs (not just unscored ones).

    Returns:
        {"scored": int, "errors": int, "elapsed": float, "distribution": list}
    """
    resume_text = RESUME_PATH.read_text(encoding="utf-8")
    conn = get_connection()

    if rescore:
        query = "SELECT * FROM jobs WHERE full_description IS NOT NULL"
        if limit > 0:
            query += f" LIMIT {limit}"
        jobs = conn.execute(query).fetchall()
    else:
        jobs = get_jobs_by_stage(conn=conn, stage="pending_score", limit=limit)

    if not jobs:
        log.info("No unscored jobs with descriptions found.")
        return {"scored": 0, "errors": 0, "elapsed": 0.0, "distribution": []}

    # Convert sqlite3.Row to dicts if needed
    if jobs and not isinstance(jobs[0], dict):
        columns = jobs[0].keys()
        jobs = [dict(zip(columns, row)) for row in jobs]

    log.info("Scoring %d jobs sequentially...", len(jobs))
    t0 = time.time()
    completed = 0
    errors = 0
    results: list[dict] = []

    consecutive_failures = 0
    for job in jobs:
        result = score_job(resume_text, job)
        result["url"] = job["url"]
        completed += 1

        if result.get("failed") or result["score"] == 0:
            # Leave fit_score NULL so the job is retried on the next run instead of being stuck at 0.
            errors += 1
            consecutive_failures += 1
            log.warning("[%d/%d] not scored: %s (%s)", completed, len(jobs), job.get("title", "?")[:60],
                        str(result.get("reasoning", ""))[:200])
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                log.error("Stopping after %d failures in a row (API key, quota or model problem?). "
                          "%d jobs left unscored for the next run.", consecutive_failures, len(jobs) - completed)
                break
            continue
        consecutive_failures = 0
        results.append(result)
        # Commit each score immediately: a crash or restart keeps what was already paid for.
        conn.execute(
            "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
            (result["score"], format_reasoning(result), datetime.now(timezone.utc).isoformat(), result["url"]),
        )
        conn.commit()

        log.info(
            "[%d/%d] score=%d  %s",
            completed, len(jobs), result["score"], job.get("title", "?")[:60],
        )

    elapsed = time.time() - t0
    log.info("Done: %d scored in %.1fs (%.1f jobs/sec)", len(results), elapsed, len(results) / elapsed if elapsed > 0 else 0)

    # Score distribution
    dist = conn.execute("""
        SELECT fit_score, COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
        GROUP BY fit_score ORDER BY fit_score DESC
    """).fetchall()
    distribution = [(row[0], row[1]) for row in dist]

    return {
        "scored": len(results),
        "errors": errors,
        "elapsed": elapsed,
        "distribution": distribution,
    }
