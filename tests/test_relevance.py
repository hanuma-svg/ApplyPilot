"""Relevance filter, company capture and fuzzy dedupe, using realistic listing shapes (Indeed/LinkedIn style)."""
import pandas as pd
import pytest

CFG = {"exclude_titles": ["senior", "director", "VP ", "vice president", "chief", "principal", "staff engineer",
                          "manager", "lead "]}

# (title, location, description, expected keep)
LISTINGS = [
    ("Software Development Intern", "Bengaluru, Karnataka, India", "Build features with React and Python. Freshers welcome.", True),
    ("Backend Developer Intern", "Bangalore, KA", "Node.js, PostgreSQL. Stipend INR 25,000/month.", True),
    ("Full Stack Intern (Next.js)", "Remote, India", "Work from anywhere in India.", True),
    ("AI/ML Intern", "Remote", "Work on LLM pipelines.", True),
    ("Associate Software Engineer", "Bengaluru, India", "0-1 years experience. Freshers can apply.", True),
    ("Graduate Engineer Trainee - Software", "Bengaluru, India", "B.Tech 2028 batch.", True),
    ("Frontend Developer", "Bengaluru, India", "1+ years of experience with React.", True),
    ("Senior Software Engineer", "Bengaluru, India", "7+ years of experience.", False),
    ("Software Engineer", "Bengaluru, India", "Minimum 5 years of experience in backend systems.", False),
    ("Backend Engineer", "Bengaluru, India", "3-5 years experience in Java.", False),
    ("Engineering Manager", "Bengaluru, India", "Lead a team.", False),
    ("Staff Engineer, Platform", "Remote, India", "", False),
    ("Sales Intern", "Bengaluru, India", "Cold calling.", False),
    ("Marketing Intern", "Bengaluru, India", "", False),
    ("Software Engineer Intern", "New York, NY, United States", "Summer internship.", False),
    ("Software Engineer Intern", "Remote, United States", "", False),
    ("Python Developer", "Remote", "Remote, US citizens only. 2 years experience.", False),
    ("Mechanical Engineer Intern", "Bengaluru, India", "CAD design.", False),
    ("Market Research Internship – Work From Home", "Remote, India", "", False),
    ("Embedded Software & Hardware Engineer", "KA, India", "", False),
    ("Development Engineer II - Sustaining", "KA, India", "", False),
    ("Founder Intern - AI/ML", "KA, India", "", False),
    ("Data Entry Operator", "Bengaluru, India", "", False),
    ("Software Engineer", "Bengaluru, India", "Strong problem solving. Work with our platform team.", True),
]


@pytest.mark.parametrize("title,location,desc,keep", LISTINGS)
def test_listing_verdicts(title, location, desc, keep):
    from applypilot.discovery.relevance import evaluate
    v = evaluate(title, desc, location, CFG)
    assert v["keep"] is keep, (title, v)


def test_intern_with_senior_looking_words_is_kept():
    from applypilot.discovery.relevance import evaluate
    assert evaluate("Engineering Intern - Lead Generation Tools", "", "Bengaluru, India", {"exclude_titles": ["lead "]})["keep"]


def test_years_parsing():
    from applypilot.discovery.relevance import min_years_required as m
    assert m("Requires 3+ years of experience") == 3
    assert m("0-2 years experience") == 0
    assert m("We were founded 12 years ago.") is None
    assert m("") is None


def test_levels_and_location_classes():
    from applypilot.discovery.relevance import experience_level, location_class, priority
    assert experience_level("SDE Intern") == "intern"
    assert experience_level("Graduate Trainee") == "intern"
    assert experience_level("Junior Developer") == "fresher"
    assert experience_level("Software Engineer", "Freshers can apply") == "fresher"
    assert experience_level("Software Engineer") == "unspecified"
    assert location_class("Bengaluru, Karnataka, India") == "bengaluru"
    assert location_class("KA, India") == "karnataka"
    assert location_class("Remote, India") == "remote_india"
    assert location_class("Remote") == "remote"
    assert location_class("London, UK") == "foreign"
    assert location_class("Pune, Maharashtra") == "india"
    assert priority("intern", "bengaluru") < priority("fresher", "bengaluru") < priority("unspecified", "bengaluru")


def test_dedupe_key_ignores_board_suffixes_and_decoration():
    from applypilot.discovery.relevance import dedupe_key as k
    a = k("Acme Technologies Pvt. Ltd.", "Backend Developer Intern (Urgent)", "Bengaluru, Karnataka, India")
    b = k("ACME", "backend developer intern", "Bangalore, KA")
    assert a == b and a
    assert a != k("Acme", "Frontend Developer Intern", "Bangalore")
    assert a != k("Acme", "Backend Developer Intern", "Pune")
    assert k(None, "x", "y") is None


def _row(url, title, company, loc, desc="d", site="indeed"):
    return {"job_url": url, "title": title, "company": company, "location": loc, "description": desc, "site": site,
            "min_amount": None, "max_amount": None, "currency": None, "interval": None, "job_url_direct": None,
            "is_remote": False}


def test_store_captures_company_filters_and_dedupes_across_urls(data_dir):
    from applypilot import database
    from applypilot.discovery.jobspy import store_jobspy_results
    database.init_db()
    conn = database.get_connection()
    df = pd.DataFrame([
        _row("https://i/1", "Backend Developer Intern", "Acme Pvt Ltd", "Bengaluru, India"),
        _row("https://l/9", "Backend Developer Intern", "ACME", "Bangalore, KA", site="linkedin"),  # same job, other board
        _row("https://i/2", "Senior Backend Engineer", "Globex", "Bengaluru, India", "8+ years of experience"),
        _row("https://i/3", "Software Intern", "Initech", "Austin, TX, United States"),
        _row("https://i/4", "Sales Intern", "Hooli", "Bengaluru, India"),
    ])
    stats = {}
    new, existing = store_jobspy_results(conn, df, "q", CFG, stats)
    assert (new, existing) == (1, 1)
    assert sum(stats["rejected"].values()) == 3
    row = conn.execute("SELECT company, site, job_level, location_class, dedupe_key FROM jobs").fetchone()
    assert row["company"] == "Acme Pvt Ltd" and row["site"] == "indeed"
    assert row["job_level"] == "intern" and row["location_class"] == "bengaluru" and row["dedupe_key"]
    # re-running the same batch adds nothing
    assert store_jobspy_results(conn, df, "q", CFG)[0] == 0


def test_existing_database_gets_new_columns(data_dir):
    """Migration is additive: an old table without the new columns keeps its rows."""
    import sqlite3

    from applypilot import config, database
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.DB_PATH)
    c.execute("CREATE TABLE jobs (url TEXT PRIMARY KEY, title TEXT, site TEXT)")
    c.execute("INSERT INTO jobs VALUES ('u', 't', 'indeed')")
    c.commit(); c.close()
    conn = database.init_db()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {"company", "dedupe_key", "job_level", "location_class"} <= cols
    assert conn.execute("SELECT title FROM jobs").fetchone()[0] == "t"
