"""Deterministic pre-filter for discovered jobs, run before anything is stored or sent to an LLM.

Rules are intentionally conservative and explainable: every rejection returns a reason that is
logged, so a wrongly dropped job can be traced. Tunable keys in searches.yaml:
  exclude_titles, max_years_required (default 1), require_role_keywords (default built in).
"""

import re

# Title must look like an engineering/tech role to be kept.
ROLE_KEYWORDS = (
    "software", "developer", "development", "dev", "engineer", "engineering", "programming", "coding", "sde", "swe", "programmer", "full stack", "fullstack", "full-stack",
    "front end", "frontend", "front-end", "back end", "backend", "back-end", "web", "mobile", "android", "ios",
    "react", "next.js", "node", "python", "java", "c++", "typescript", "javascript", "devops", "cloud",
    "machine learning", "ml", "ai", "artificial intelligence", "deep learning", "nlp", "llm", "data scientist",
    "data engineer", "data analyst", "research engineer", "qa", "sdet", "test automation", "platform", "api", "technology",
)
# Titles containing these are never relevant even if they also contain a role keyword.
UNRELATED_TITLE = (
    "sales", "marketing", "recruiter", "human resources", " hr ", "accountant", "finance", "content writer",
    "graphic", "video editor", "business development", "customer support", "customer service", "telecaller",
    "operations", "legal", "teacher", "tutor", "nurse", "driver", "warehouse", "civil engineer",
    "market research", "hardware", "semiconductor", "founder", "manufacturing", "sustaining", "biomedical",
    "chemical", "mechanical engineer", "electrical engineer", "site engineer", "sales engineer", "field engineer",
)
SENIOR_TITLE = (
    "senior", "sr.", "sr ", "staff", "principal", "director", "head of", "vp ", "vice president", "chief",
    "architect", "manager", "lead", "team lead", "distinguished",
)
EARLY_CAREER = ("intern", "internship", "trainee", "apprentice", "fresher", "graduate", "entry level",
                "entry-level", "junior", "associate", "campus", "new grad", "early career")
NON_INDIA_PLACES = (
    "united states", "usa", "u.s.", "united kingdom", "uk", "canada", "germany", "france", "australia",
    "singapore", "dubai", "uae", "netherlands", "ireland", "poland", "brazil", "mexico", "philippines",
    "new york", "san francisco", "london", "toronto", "berlin", "seattle", "austin", "boston", "chicago",
)
INDIA_PLACES = ("india", "bengaluru", "bangalore", "karnataka", "hyderabad", "pune", "mumbai", "delhi",
                "gurgaon", "gurugram", "noida", "chennai", "kolkata")
_YEARS = re.compile(r"(\d{1,2})\s*(?:\+|plus)?\s*(?:-|to|–)?\s*(\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b", re.I)


def _has(text: str, words) -> bool:
    return any(re.search(r"(?<![a-z])" + re.escape(w.strip()) + r"(?![a-z])", text) for w in words)


def min_years_required(description: str) -> int | None:
    """Smallest "N years" figure in the first experience-looking phrase; None when nothing is stated."""
    found = []
    for m in _YEARS.finditer(description or ""):
        window = (description or "")[max(0, m.start() - 60): m.end() + 40].lower()
        if "experience" in window or "exp" in window:
            found.append(int(m.group(1)))
    return min(found) if found else None


def experience_level(title: str, description: str = "") -> str:
    t = (title or "").lower()
    if _has(t, ("intern", "internship", "trainee", "apprentice")):
        return "intern"
    if _has(t, EARLY_CAREER) or _has((description or "").lower()[:1500], ("fresher", "freshers", "0-1 year", "0-2 years")):
        return "fresher"
    return "unspecified"


def location_class(location: str | None, is_remote: bool = False) -> str:
    """bengaluru | karnataka | india | remote_india | remote | foreign | unknown."""
    loc = (location or "").lower()
    remote = is_remote or _has(loc, ("remote", "work from home", "wfh", "anywhere", "distributed"))
    if _has(loc, ("bengaluru", "bangalore")):
        return "bengaluru"
    if _has(loc, ("karnataka", "ka")) and not remote:  # Indeed abbreviates the state: "KA, India"
        return "karnataka"
    if _has(loc, INDIA_PLACES):
        return "remote_india" if remote else "india"
    if _has(loc, NON_INDIA_PLACES):
        return "foreign"
    if remote:
        return "remote"
    return "unknown"


def evaluate(title: str | None, description: str | None, location: str | None, cfg: dict | None = None,
             is_remote: bool = False) -> dict:
    """Return {"keep": bool, "reason": str, "level": str, "location_class": str}."""
    cfg = cfg or {}
    t = (title or "").lower().strip()
    d = description or ""
    level = experience_level(t, d)
    loc_cls = location_class(location, is_remote)

    def out(keep: bool, reason: str) -> dict:
        return {"keep": keep, "reason": reason, "level": level, "location_class": loc_cls}

    if not t:
        return out(False, "no title")
    for ex in cfg.get("exclude_titles") or []:
        if _has(t, [ex.lower()]) and level not in ("intern",):
            return out(False, f"excluded title word '{ex.strip()}'")
    if _has(t, SENIOR_TITLE) and level != "intern":
        return out(False, "senior title")
    if re.search(r"\b(ii|iii|iv|level [2-9])\b", t) and level != "intern":
        return out(False, "mid/senior level numeral")
    if _has(" " + t + " ", UNRELATED_TITLE):
        return out(False, "unrelated function")
    if not _has(t, cfg.get("require_role_keywords") or ROLE_KEYWORDS):
        return out(False, "not an engineering role")
    if loc_cls == "foreign":
        return out(False, "outside India")
    if loc_cls == "remote" and _has(d.lower()[:3000], ("us only", "u.s. only", "must reside in the us", "us citizens",
                                                       "authorized to work in the united states", "eu only")):
        return out(False, "remote but restricted to another country")
    if level != "intern":
        yrs = min_years_required(d)
        limit = int(cfg.get("max_years_required", 1))
        if yrs is not None and yrs > limit:
            return out(False, f"requires {yrs}+ years experience")
    return out(True, "ok")


def priority(level: str, location_class_: str) -> int:
    """Lower sorts first: interns in Bengaluru first, unspecified-level roles last."""
    base = {"intern": 0, "fresher": 1}.get(level, 2) * 3
    return base + {"bengaluru": 0, "karnataka": 0, "remote_india": 1, "india": 1, "remote": 2}.get(location_class_, 2)


_COMPANY_SUFFIX = re.compile(r"\b(pvt|private|ltd|limited|inc|llc|llp|corp|corporation|technologies|technology|"
                             r"solutions|india|software|systems|labs)\b\.?", re.I)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#. ]", " ", s.lower())).strip()


def dedupe_key(company: str | None, title: str | None, location: str | None) -> str | None:
    """Same employer + same role + same city regardless of board/URL. None if company or title is unknown."""
    if not company or not title:
        return None
    c = _norm(_COMPANY_SUFFIX.sub(" ", company))
    t = _norm(re.sub(r"\(.*?\)|\[.*?\]", " ", title))
    t = re.sub(r"\b(job|opening|hiring|urgent|apply now)\b", " ", t).strip()
    city = (location or "").lower()
    city = "bengaluru" if _has(city, ("bengaluru", "bangalore")) else (_norm(city.split(",")[0]) if city else "")
    if not c or not t:
        return None
    return f"{c}|{re.sub(r' +', ' ', t)}|{city}"
