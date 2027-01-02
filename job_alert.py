import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo
import requests

import jd_store

ADZUNA_APP_ID = os.environ["ADZUNA_APP_ID"]
ADZUNA_APP_KEY = os.environ["ADZUNA_APP_KEY"]
TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"


CANDIDATE_PROFILE = os.environ["CANDIDATE_PROFILE"]

CONFIG_FILE = Path(__file__).parent / "search_config.txt"

_DEFAULT_KEYWORDS = [
    "data scientist", "data science", "machine learning engineer",
    "ML engineer", "applied scientist", "research scientist", "data analyst",
]
_DEFAULT_EXCLUDE_TITLES = [
    "praktikum", "praktikant", "werkstudent", "intern", "internship",
    "working student", "duales studium", "dual study", "software engineer",
    "data engineer",
]
_DEFAULT_EXCLUDE_COMPANIES: list[str] = []
_DEFAULT_EXCLUDE_GERMAN_LEVELS = ["c1", "c2", "fluent", "native"]
_DEFAULT_LOCATIONS = ["Germany", "Berlin"]
_DEFAULT_MIN_MATCH_SCORE = 4
_DEFAULT_ADZUNA_COUNTRY = "de"
_DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
_DEFAULT_GROQ_CALL_PACING_SECONDS = 8
_DEFAULT_MAX_JOBS_SCORED_PER_RUN = 60
_DEFAULT_MAX_DESCRIPTION_CHARS = 2000
# Safety ceiling for the text handed to the scorer. Scoring now uses the
# FULL fetched JD (see enrich_description) instead of the old
# MAX_DESCRIPTION_CHARS window, but an unbounded page extraction still
# shouldn't be able to blow up the Groq token budget on a pathological
# posting, so the full text is capped at this many chars.
MAX_SCORING_CHARS = 12000
# A job's TITLE must contain at least one of these (whole word/phrase,
# case-insensitive) to be worth spending an LLM call on. Adzuna's
# what_phrase search matches the title OR the description, so a "Sales
# Manager" posting that merely mentions "data analyst" somewhere in its
# text comes back as a hit. Overridden by [ADZUNA_REQUIRE_TITLE_TERMS]
# in search_config.txt ("*" there disables the gate).
_DEFAULT_REQUIRE_TITLE_TERMS = [
    "data", "daten", "scientist", "science", "analytics", "analyst",
    # German compounds are a single word, so "daten" alone never matches
    # inside them; they have to be listed explicitly.
    "datenanalyst", "datenanalystin", "datenanalytiker", "datenanalytikerin",
    "datenanalytik", "datenwissenschaftler", "datenwissenschaftlerin",
    "machine learning", "ml", "mlops", "ai", "ki", "artificial intelligence",
    "künstliche intelligenz", "deep learning", "nlp", "llm", "genai",
    "computer vision", "statistician", "statistics", "quantitative",
    "modeling", "modelling",
]



def load_search_config(path: Path) -> dict:
    """
    Parse the plain-text search config file into a dict of settings.
    Format: '[SECTION]' headers followed by one value per line; '#'
    starts a comment; blank lines are ignored. Missing file or missing/
    empty sections fall back to the defaults above, with a warning —
    this should never crash the run over a config typo.
    """
    result = {
        "KEYWORDS": [],
        "EXCLUDE_TITLES": [],
        "EXCLUDE_COMPANIES": [],
        "EXCLUDE_GERMAN_LEVELS": [],
        "ADZUNA_LOCATIONS": [],
        "MIN_MATCH_SCORE": [],
        "ADZUNA_COUNTRY": [],
        "ADZUNA_REQUIRE_TITLE_TERMS": [],
        "GROQ_MODEL": [],
        "GROQ_CALL_PACING_SECONDS": [],
        "MAX_JOBS_SCORED_PER_RUN": [],
        "MAX_DESCRIPTION_CHARS": [],

        "LINKEDIN_LOCATIONS": [],
        "MAX_POSTING_AGE_DAYS": [],
        "PAGES_PER_QUERY": [],
    }

    if not path.exists():
        print(f"WARNING {path} not found — using built-in defaults", file=sys.stderr)
    else:
        current_section = None
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                current_section = section if section in result else None
                if current_section is None:
                    print(f"WARNING unknown section '{section}' in "
                          f"{path.name} — ignoring", file=sys.stderr)
                continue
            if current_section:
                result[current_section].append(line)

    keywords = result["KEYWORDS"] or _DEFAULT_KEYWORDS
    exclude_titles = result["EXCLUDE_TITLES"] or _DEFAULT_EXCLUDE_TITLES
    exclude_companies = result["EXCLUDE_COMPANIES"] or _DEFAULT_EXCLUDE_COMPANIES
    exclude_german_levels = [w.lower() for w in result["EXCLUDE_GERMAN_LEVELS"]] or _DEFAULT_EXCLUDE_GERMAN_LEVELS
    locations = result["ADZUNA_LOCATIONS"] or _DEFAULT_LOCATIONS
    require_title_terms = result["ADZUNA_REQUIRE_TITLE_TERMS"] or _DEFAULT_REQUIRE_TITLE_TERMS
    if [t.strip() for t in require_title_terms] == ["*"]:
        require_title_terms = []  # explicit opt-out: gate disabled

    def _single_str(key: str, default: str) -> str:
        return result[key][0].strip() if result[key] else default

    def _single_int(key: str, default: int) -> int:
        try:
            return int(result[key][0])
        except (IndexError, ValueError):
            if result[key]:
                print(f"WARNING invalid value for [{key}] in {path.name} "
                      f"— using default {default}", file=sys.stderr)
            return default

    min_match_score = _single_int("MIN_MATCH_SCORE", _DEFAULT_MIN_MATCH_SCORE)
    adzuna_country = _single_str("ADZUNA_COUNTRY", _DEFAULT_ADZUNA_COUNTRY).lower()
    groq_model = _single_str("GROQ_MODEL", _DEFAULT_GROQ_MODEL)
    groq_call_pacing_seconds = _single_int("GROQ_CALL_PACING_SECONDS", _DEFAULT_GROQ_CALL_PACING_SECONDS)
    max_jobs_scored_per_run = _single_int("MAX_JOBS_SCORED_PER_RUN", _DEFAULT_MAX_JOBS_SCORED_PER_RUN)
    max_description_chars = _single_int("MAX_DESCRIPTION_CHARS", _DEFAULT_MAX_DESCRIPTION_CHARS)

    # "Germany" (nationwide, no location filter) maps to None for the
    # Adzuna 'where' param; anything else is passed through as-is.
    fetch_locations = [None if loc.strip().lower() == "germany" else loc for loc in locations]

    return {
        "KEYWORDS": keywords,
        "EXCLUDE_TITLES": exclude_titles,
        "EXCLUDE_COMPANIES": exclude_companies,
        "EXCLUDE_GERMAN_LEVELS": exclude_german_levels,
        "REQUIRE_TITLE_TERMS": require_title_terms,
        "FETCH_LOCATIONS": fetch_locations,
        "MIN_MATCH_SCORE": min_match_score,
        "ADZUNA_COUNTRY": adzuna_country,
        "GROQ_MODEL": groq_model,
        "GROQ_CALL_PACING_SECONDS": groq_call_pacing_seconds,
        "MAX_JOBS_SCORED_PER_RUN": max_jobs_scored_per_run,
        "MAX_DESCRIPTION_CHARS": max_description_chars,
    }


_CONFIG = load_search_config(CONFIG_FILE)
print(f"DEBUG loaded search config: keywords={_CONFIG['KEYWORDS']}, "
      f"exclude_titles={_CONFIG['EXCLUDE_TITLES']}, "
      f"exclude_companies={_CONFIG['EXCLUDE_COMPANIES']}, "
      f"exclude_german_levels={_CONFIG['EXCLUDE_GERMAN_LEVELS']}, "
      f"require_title_terms={_CONFIG['REQUIRE_TITLE_TERMS'] or 'DISABLED'}, "
      f"locations={_CONFIG['FETCH_LOCATIONS']}, "
      f"min_match_score={_CONFIG['MIN_MATCH_SCORE']}, "
      f"adzuna_country={_CONFIG['ADZUNA_COUNTRY']}, "
      f"groq_model={_CONFIG['GROQ_MODEL']}, "
      f"groq_call_pacing_seconds={_CONFIG['GROQ_CALL_PACING_SECONDS']}, "
      f"max_jobs_scored_per_run={_CONFIG['MAX_JOBS_SCORED_PER_RUN']}, "
      f"max_description_chars={_CONFIG['MAX_DESCRIPTION_CHARS']}")

ADZUNA_COUNTRY = _CONFIG["ADZUNA_COUNTRY"]
KEYWORDS = _CONFIG["KEYWORDS"]


MIN_MATCH_SCORE = _CONFIG["MIN_MATCH_SCORE"]

GROQ_MODEL = _CONFIG["GROQ_MODEL"]


GROQ_CALL_PACING_SECONDS = _CONFIG["GROQ_CALL_PACING_SECONDS"]
MAX_JOBS_SCORED_PER_RUN = _CONFIG["MAX_JOBS_SCORED_PER_RUN"]
MAX_DESCRIPTION_CHARS = _CONFIG["MAX_DESCRIPTION_CHARS"]

EXCLUDE_TITLE_PATTERNS = [rf"\b{re.escape(phrase)}\b" for phrase in _CONFIG["EXCLUDE_TITLES"]]
_EXCLUDE_TITLE_RE = re.compile("|".join(EXCLUDE_TITLE_PATTERNS), re.IGNORECASE)


EXCLUDE_COMPANY_PATTERNS = [rf"\b{re.escape(phrase)}\b" for phrase in _CONFIG["EXCLUDE_COMPANIES"]]
_EXCLUDE_COMPANY_RE = re.compile("|".join(EXCLUDE_COMPANY_PATTERNS), re.IGNORECASE) if EXCLUDE_COMPANY_PATTERNS else None

# Title relevance gate (see _DEFAULT_REQUIRE_TITLE_TERMS). None = disabled.
_REQUIRE_TITLE_PATTERNS = [rf"\b{re.escape(t)}\b" for t in _CONFIG["REQUIRE_TITLE_TERMS"]]
_REQUIRE_TITLE_RE = re.compile("|".join(_REQUIRE_TITLE_PATTERNS), re.IGNORECASE) if _REQUIRE_TITLE_PATTERNS else None


RECENT_ID_CAP = 2000

# --- Run time budget ---------------------------------------------------
# The workflow kills this script's step after 25 minutes. On
# 2026-12-15 run #5507 hit that wall mid-scoring: alerts only send
# after every candidate is scored and state only saves after that,
# so the timeout cost the whole batch AND the next run faced the
# same pile again. The script therefore budgets itself well inside
# the step limit: scoring new candidates stops after
# ALERT_BUDGET_SECONDS (the rest defer to the next run through the
# existing cursor pinning, oldest first, so progress is never
# lost), alerts and state then go out, and only then does healing
# run, itself stopping by HEAL_DEADLINE_SECONDS. One in-flight job
# can overrun its check by its fetch/score time, hence the wide
# margins. Env overrides exist for tests and emergencies.
_RUN_STARTED = time.monotonic()


def _budget_seconds(env_name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(env_name, "") or default))
    except ValueError:
        return default


ALERT_BUDGET_SECONDS = _budget_seconds("ALERT_BUDGET_SECONDS", 900)
HEAL_DEADLINE_SECONDS = _budget_seconds("HEAL_DEADLINE_SECONDS", 1200)


def _elapsed_seconds() -> float:
    return time.monotonic() - _RUN_STARTED


def _past_deadline(limit_seconds: float) -> bool:
    return _elapsed_seconds() >= limit_seconds

# Results per page to pull each run (Adzuna max is 50)
RESULTS_PER_PAGE = 50

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "combined.json"


FETCH_LOCATIONS = _CONFIG["FETCH_LOCATIONS"]


def label_for_job(job: dict) -> str:
    """Pick a display label based on the job's actual location, checking
    against whichever specific (non-nationwide) locations are configured."""
    display_name = job.get("location", {}).get("display_name", "").lower()
    for loc in FETCH_LOCATIONS:
        if loc and loc.lower() in display_name:
            return f"📍 {loc}"
    return "🇩🇪 Germany"


def should_exclude(job: dict) -> str | None:
    """Return a short reason string if the job should be skipped, else None."""
    title = job.get("title", "")
    company = job.get("company", {}).get("display_name", "")

    match = _EXCLUDE_TITLE_RE.search(title)
    if match:
        return f"excluded title keyword: '{match.group(0)}'"

    if _EXCLUDE_COMPANY_RE is not None:
        company_match = _EXCLUDE_COMPANY_RE.search(company)
        if company_match:
            return f"excluded company: '{company_match.group(0)}'"


    if job.get("contract_time") == "part_time":
        return "explicitly tagged part-time"

    if job.get("contract_type") == "contract":
        return "explicitly tagged temporary/contract"

    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"last_seen_iso": "1970-01-01T00:00:00Z", "recent_ids": []}


def save_state(path: Path, state: dict) -> None:
    path.write_text(json.dumps(state, indent=2))


def fetch_jobs(location: str | None) -> list[dict]:
    """
    Query Adzuna once per keyword phrase (exact-phrase match) and merge
    the results, deduped by job ID, sorted newest first.

    Note: Adzuna's `what_or` parameter ORs individual *words*, not
    phrases — passing multi-word keywords through it causes false
    matches on any single word (e.g. "engineer" alone). Querying each
    phrase separately with `what_phrase` avoids that.
    """
    url = f"https://api.adzuna.com/v1/api/jobs/{ADZUNA_COUNTRY}/search/1"
    seen_ids = set()
    merged: list[dict] = []

    for keyword in KEYWORDS:
        params = {
            "app_id": ADZUNA_APP_ID,
            "app_key": ADZUNA_APP_KEY,
            "results_per_page": RESULTS_PER_PAGE,
            "what_phrase": keyword,
            "sort_by": "date",
            "content-type": "application/json",
        }
        if location:
            params["where"] = location

        resp = requests.get(url, params=params, timeout=30)
        resp.raise_for_status()
        for job in resp.json().get("results", []):
            job_id = str(job.get("id"))
            if job_id and job_id not in seen_ids:
                seen_ids.add(job_id)
                # Separate apply field, filled during enrichment.
                # Present on every job from collection onward; None
                # means no destination has been captured yet.
                job.setdefault("apply_url", None)
                merged.append(job)
        time.sleep(0.3)  # be polite to Adzuna's rate limits

    return merged


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def _clean_html_fragment(raw: str) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", raw)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return _WHITESPACE_RE.sub(" ", text).strip()


# LinkedIn serves its login wall (English or German) to plain HTTP
# clients. That boilerplate is longer than most snippets, so without
# this guard the anchored-window extractor mistook it for the full
# JD and the heal queue overwrote honest Truncated archives with
# sign-in text (measured 2027-01-02). Login-wall text is never a JD.
_LOGIN_WALL_MARKERS = (
    "Log In or Sign Up",
    "Welcome to your professional community",
    "Agree & Join LinkedIn",
    "Werden Sie Mitglied oder loggen Sie sich ein",
    "Mitglied werden, um sich für die Position",
)


def _is_login_wall(text: str) -> bool:
    return bool(text) and any(marker in text
                              for marker in _LOGIN_WALL_MARKERS)


def extract_jsonld_job_description(page_html: str) -> str | None:
    """
    Many job boards — including JS-rendered ones like StepStone, where the
    visible page requires JavaScript to display content — still embed a
    schema.org JobPosting JSON-LD block server-side, purely for Google's
    Job Search SEO. When present, it's a much more reliable source than
    scraping visible text, since it exists regardless of client-side
    rendering. Returns None if no JobPosting block is found/parseable.
    """
    for match in _JSONLD_RE.finditer(page_html):
        raw = match.group(1).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue

        candidates = data if isinstance(data, list) else [data]
        for item in candidates:
            if not isinstance(item, dict):
                continue
            # Some sites nest postings under an @graph array
            graph = item.get("@graph")
            sub_candidates = graph if isinstance(graph, list) else [item]
            for sub in sub_candidates:
                if not isinstance(sub, dict):
                    continue
                if sub.get("@type") == "JobPosting" and sub.get("description"):
                    # The description field itself commonly contains raw
                    # HTML (e.g. "<p>...</p><ul><li>...") — clean it too.
                    cleaned = _clean_html_fragment(str(sub["description"]))
                    if cleaned:
                        return cleaned
    return None


_ADP_BODY_RE = re.compile(
    r'<section[^>]+class="[^"]*\badp-body\b[^"]*"[^>]*>(.*?)</section>',
    re.DOTALL | re.IGNORECASE,
)
_AZ_DETAILS_RE = re.compile(r'window\["az_details"\]\s*=\s*')


def extract_adzuna_details_description(page_html: str) -> str | None:
    """Full JD from an Adzuna /details/<id> page, or None.

    Measured 2026-12-11 on the 62 stamped truncated archives: the
    details page carries the complete JD in a
    <section class="adp-body ..."> block (60 of 62 recoverable this
    way, median about 3,500 chars; the other 2 answer 410 Gone).
    The same text is embedded as window["az_details"].description,
    which is the fallback when the section markup changes. This is
    far cleaner than the anchored page-text window, which also
    sweeps in similar-jobs cards and the Adzuna footer.
    """
    match = _ADP_BODY_RE.search(page_html or "")
    if match:
        cleaned = _clean_html_fragment(match.group(1))
        if cleaned:
            return cleaned
    match = _AZ_DETAILS_RE.search(page_html or "")
    if match:
        try:
            data, _end = json.JSONDecoder().raw_decode(
                page_html[match.end():].lstrip())
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, dict) and data.get("description"):
            cleaned = _clean_html_fragment(str(data["description"]))
            if cleaned:
                return cleaned
    return None


_REQUIREMENT_SECTION_MARKERS_RE = re.compile(
    r"\b(your profile|who you are|requirements|qualifications|what you bring|"
    r"must have|we\S{0,3} looking for|dein profil|ihr profil|anforderungen|"
    r"was du mitbringst|was sie mitbringen|voraussetzungen|deine qualifikation|"
    r"sprachkenntnisse)\b",
    re.IGNORECASE,
)


def _extract_relevant_window(text: str, anchor_idx: int, total_budget: int) -> str:
    """
    Build a text window within `total_budget` chars, prioritizing:
    1. Some initial context from the known job content (anchor_idx, or
       start of page if no anchor was found).
    2. The requirements/qualifications section specifically, if a marker
       for one is found anywhere in the text — language requirements
       most commonly live there, and a fixed continuous block from a
       single point can miss it entirely if the section falls outside
       that block on a long posting.
    Falls back to a head+tail split of the whole page if no requirements
    marker is found — better odds of catching content near the end
    (where requirements sections often are, even without a header we
    recognize) than a single continuous block from the start.
    """
    start = max(anchor_idx, 0)

    if len(text) - start <= total_budget:
        return text[start:start + total_budget]

    marker_match = _REQUIREMENT_SECTION_MARKERS_RE.search(text, start)
    if marker_match:
        req_idx = marker_match.start()
        context_budget = total_budget // 3
        req_budget = total_budget - context_budget
        context = text[start:start + context_budget]
        requirements = text[req_idx:req_idx + req_budget]
        return f"{context}\n...\n{requirements}"

    head_budget = total_budget // 2
    tail_budget = total_budget - head_budget
    head = text[start:start + head_budget]
    tail = text[-tail_budget:]
    return f"{head}\n...\n{tail}"


# "Deutschland" (the country, company names like "DIS AG Deutschland") must
# NOT count as a language mention: it used to fill the 5 excerpt slots and
# push the real "fluent German" sentence out of the excerpts.
_GERMAN_MENTION_RE = re.compile(r"\b(german|deutsch(?!land)\w*)\b", re.IGNORECASE)

# Wording that makes a German mention a hard requirement / a soft one.
_GERMAN_STRONG_RE = re.compile(
    r"(fluent|fluency|flie(?:ss|ß)end|verhandlungssicher|business[- ]fluent|"
    r"native|muttersprach\w*|\bc1\b|\bc2\b|sehr gute|sehr guten|"
    r"excellent|very good|strong|proficien\w*|perfekt\w*|"
    r"gute[nr]? deutsch|required|erforderlich|vorausgesetzt|"
    r"must|mandatory|zwingend)", re.IGNORECASE)
_GERMAN_SOFT_RE = re.compile(
    r"(\bplus\b|ideal\w*|nice[- ]to[- ]have|von vorteil|w(?:ü|ue)nschenswert|"
    r"advantage|desirable|beneficial|preferred|\bor english\b|"
    r"\bgerman and/or english\b)", re.IGNORECASE)


def _german_windows(text: str, context_chars: int):
    """Merged (start, end) windows around every German/Deutsch mention."""
    wins = []
    for m in _GERMAN_MENTION_RE.finditer(text):
        st, en = max(0, m.start() - context_chars), min(len(text), m.end() + context_chars)
        if wins and st <= wins[-1][1]:
            wins[-1] = (wins[-1][0], max(wins[-1][1], en))
        else:
            wins.append((st, en))
    return wins


def extract_german_mentions(text: str, context_chars: int = 150, max_mentions: int = 6) -> str:
    """
    Scan text for any mention of 'German'/'Deutsch' (not 'Deutschland') and
    return the surrounding context, overlapping windows merged. Plain local
    regex, zero LLM cost, run on the FULL fetched page text. Excerpts that
    contain requirement wording (fluent, C1, required, ...) are ranked first,
    so a hard requirement can never be cut off by the max_mentions limit.
    """
    if not text:
        return ""
    excerpts = [text[st:en].strip() for st, en in _german_windows(text, context_chars)]
    excerpts.sort(key=lambda e: 0 if _GERMAN_STRONG_RE.search(e) else 1)  # stable
    return "\n---\n".join(excerpts[:max_mentions])


def detect_hard_german(text: str, before: int = 60, after: int = 40) -> str:
    """
    Deterministic cross-check of the LLM's German verdict. Returns the
    matching phrase if a German mention sits next to strong requirement
    wording (fluent, verhandlungssicher, C1, ...) and is not softened.

    Softening wording only counts when it PRECEDES the mention or follows
    it in the same clause. A soft phrase that ends in a colon after the
    mention ("Von Vorteil, aber kein Muss:") is the heading of the NEXT
    bullet list and must not soften the German bullet before it. That
    exact layout fooled both the LLM and the first version of this check.
    """
    for m in _GERMAN_MENTION_RE.finditer(text or ""):
        pre = text[max(0, m.start() - before): m.start()]
        post = text[m.end(): m.end() + after]
        strong = _GERMAN_STRONG_RE.search(pre[-40:] + " " + m.group(0) + " " + post)
        if not strong:
            continue
        soft_pre = _GERMAN_SOFT_RE.search(pre)
        soft_post = None
        for sm in _GERMAN_SOFT_RE.finditer(post):
            if ":" not in post[sm.end(): sm.end() + 25]:   # not a heading
                soft_post = sm
                break
        if not soft_pre and not soft_post:
            return " ".join((pre + m.group(0) + post).split())
    return ""


# Headers for the two fetch personalities used below. Adzuna's
# /land/ad/ redirector 403s the bot User-Agent outright, and a browser
# User-Agent alone is not enough either — it also wants an
# Accept-Language header (measured Dec 2026: bot UA -> 403, browser UA
# alone -> 403, browser UA + Accept-Language -> 200). Employer sites
# vary: StepStone, for one, serves its JSON-LD page to the bot UA while
# Akamai 403s the browser UA from datacenter IPs. So both personalities
# are kept and tried in turn.
_BOT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; JobAlertBot/1.0)"}
_BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}

# Adzuna's /land/ad/ redirector does not answer with an HTTP redirect:
# it serves a small interstitial page ("Du wirst nun zu X
# weitergeleitet") whose only pointer to the real posting is a
# meta-refresh tag. requests does not follow those, so the target has
# to be extracted and fetched explicitly.
_META_REFRESH_RE = re.compile(
    r'http-equiv=["\']refresh["\'][^>]*content=["\'][^"\']*?url=([^"\']+)',
    re.IGNORECASE,
)


def _get_page(url: str, headers: dict, timeout: int = 15):
    """GET a page; return the Response, or None on any transport error.

    Every attempt is logged with its status (query string stripped,
    redirect URLs carry tracking tokens) so a walled run is visible
    in the Actions log as statuses, not just as truncated archives.
    """
    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        print(f"DEBUG fetch {url.split('?', 1)[0]} -> {resp.status_code} "
              f"({len(resp.text or '')} chars)", file=sys.stderr)
        return resp
    except Exception as exc:  # noqa: BLE001
        print(f"DEBUG page fetch failed for {url.split('?', 1)[0]}: {exc}",
              file=sys.stderr)
        return None


def _fetch_posting_page(url: str):
    """
    Fetch a posting page for enrich_description, working around the
    walls measured in Dec 2026. Returns the best Response obtained, or
    None when nothing came back at all.

    Order of attempts: Adzuna's own hosts get the browser headers
    first. Measured 2026-12-11: /land/ad/ answers 403 to both
    personalities from some networks, and /details/ answers 403 to
    the bot headers but 200 with the full JD to the browser headers,
    so the bot attempt there is a wasted request against a wall.
    Employer pages keep bot headers first (StepStone serves its
    JSON-LD page to the bot UA while Akamai 403s the browser UA from
    datacenter IPs), with browser headers as the retry on a hard
    error. A 404 response is KEPT rather than discarded: Adzuna's
    /details/ pages serve the complete JD under a 404 status, so the
    body still has to reach the extractor, which decides whether it is
    really the JD (see _extract_full_text). If the page obtained is an
    Adzuna meta-refresh interstitial, its target is fetched once (bot
    headers first, browser headers as backup) and used instead when it
    answers with a success status.
    """
    host_match = re.match(r"https?://([^/]+)", url or "")
    host = host_match.group(1).lower() if host_match else ""
    if "adzuna." in host:
        first, second = _BROWSER_HEADERS, _BOT_HEADERS
    else:
        first, second = _BOT_HEADERS, _BROWSER_HEADERS
    resp = _get_page(url, first)
    if resp is None or (resp.status_code >= 400 and resp.status_code != 404):
        retry = _get_page(url, second)
        if retry is not None and (resp is None or retry.status_code < 400
                                  or resp.status_code >= 400):
            resp = retry
    if resp is None:
        return None

    match = _META_REFRESH_RE.search(resp.text or "")
    if match:
        target = match.group(1).strip().replace("&amp;", "&")
        if target and target != url:
            target_resp = _get_page(target, _BOT_HEADERS)
            if target_resp is None or target_resp.status_code >= 400:
                retry = _get_page(target, _BROWSER_HEADERS)
                if retry is not None and retry.status_code < 400:
                    target_resp = retry
            if target_resp is not None and target_resp.status_code < 400:
                resp = target_resp
    return resp


class _AnchorParser(HTMLParser):
    """Collect anchors with visible text, for the Adzuna Apply link."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict] = []
        self._stack: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._stack.append({
                "attrs": {k.lower(): (v or "") for k, v in attrs},
                "text_parts": [],
            })

    def handle_data(self, data):
        if self._stack:
            self._stack[-1]["text_parts"].append(data)

    def handle_endtag(self, tag):
        if tag != "a" or not self._stack:
            return
        anchor = self._stack.pop()
        anchor["text"] = re.sub(
            r"\s+", " ", " ".join(anchor.pop("text_parts"))).strip()
        self.anchors.append(anchor)


def _url_host(url: str) -> str:
    return (urlparse(url or "").netloc or "").lower().split("@")[-1].split(":")[0]


def _is_adzuna_url(url: str) -> bool:
    host = _url_host(url)
    return host == "adzuna.de" or host.endswith(".adzuna.de") \
        or ".adzuna." in host or host.startswith("adzuna.")


def _clean_final_url(url: str) -> str:
    """Drop obvious click-tracking parameters from a resolved apply
    destination, keeping everything that might identify the posting."""
    parsed = urlparse(url)
    kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not k.lower().startswith("utm_")
            and k.lower() not in ("gclid", "fbclid", "msclkid")]
    return urlunparse(parsed._replace(query=urlencode(kept)))


def extract_adzuna_apply_href(page_html: str, base_url: str) -> str | None:
    """The signed Adzuna Apply href from a details page, or None.

    Measured 2026-12-23 on three fresh postings: the details page
    carries two identical "Apply for this job" anchors whose href is
    a signed /land/ad/<id>?aztt=... redirect. The bare /land/ad/<id>
    without the signed parameters answers Page not found, so the
    href must be kept whole until it is resolved."""
    if not page_html:
        return None
    parser = _AnchorParser()
    try:
        parser.feed(page_html)
    except Exception:  # noqa: BLE001 - malformed markup must not break a run
        pass
    fallback = None
    for anchor in parser.anchors:
        href = html.unescape(anchor["attrs"].get("href", "")).strip()
        if not href:
            continue
        label = " ".join([
            anchor.get("text", ""),
            anchor["attrs"].get("aria-label", ""),
            anchor["attrs"].get("title", ""),
        ]).lower()
        if "apply" not in label and "bewerben" not in label:
            continue
        absolute = urljoin(base_url, href)
        if "/land/ad/" in urlparse(absolute).path:
            return absolute
        if fallback is None and urlparse(absolute).scheme in ("http", "https"):
            fallback = absolute
    return fallback


def _resolve_apply_url(apply_href: str | None) -> str | None:
    """Resolve a signed Adzuna apply href to its final destination.

    The signed href is a temporary ticket: Adzuna checks it, then
    redirects (HTTP or meta-refresh interstitial) to the board or
    employer posting. Storing the ticket itself would expire, so
    follow it once and store where it lands. Bounded: at most two
    short requests for the Adzuna hop, plus one for a meta-refresh
    target. Any wall falls back to the signed href, which still
    works as an apply route while its token is fresh. Never raises."""
    if not apply_href:
        return None
    if not _is_adzuna_url(apply_href):
        return _clean_final_url(apply_href)
    if "/land/ad/" not in urlparse(apply_href).path \
            or not urlparse(apply_href).query:
        # A bare /land/ad/<id> is a known 404; do not spend a
        # request proving it again.
        return None
    for headers in (_BROWSER_HEADERS, _BOT_HEADERS):
        resp = _get_page(apply_href, headers, timeout=8)
        if resp is None:
            continue
        final_url = getattr(resp, "url", "") or ""
        if final_url and not _is_adzuna_url(final_url):
            return _clean_final_url(final_url)
        match = _META_REFRESH_RE.search(resp.text or "")
        if match:
            target = match.group(1).strip().replace("&amp;", "&")
            target = urljoin(apply_href, target)
            if target and not _is_adzuna_url(target):
                target_resp = _get_page(target, _BOT_HEADERS, timeout=8)
                target_final = getattr(target_resp, "url", "") or ""
                if target_final and not _is_adzuna_url(target_final):
                    return _clean_final_url(target_final)
                return _clean_final_url(target)
        if resp.status_code < 400:
            break
    return apply_href


def _extract_full_text(page_html: str, description: str, status_code: int):
    """
    Run the two extraction strategies over a fetched page. Returns
    (full_text, scan_text): full_text is the extracted JD when the page
    beats the API snippet, else None; scan_text is the text the German
    scan should run over (the whole cleaned page when it is longer than
    the snippet), or None when the page is unusable for scanning too.

    Strategy 1: the Adzuna details page's adp-body section (or its
    az_details embed). Strategy 2: the page's JSON-LD JobPosting
    description. Strategy 3: an anchored window of the cleaned page
    text (see _extract_relevant_window). An error-status page
    (>= 400) only counts when a structured description block is
    present or the snippet anchor is actually found on it: Adzuna's
    /details/ pages serve the full JD under a 404, but a bare bot-wall
    error page ("Zugriff verweigert", ~700 chars of country-picker
    text) must never be mistaken for the JD just because it happens to
    be longer than the snippet.
    """
    adp_desc = extract_adzuna_details_description(page_html)
    if (adp_desc and len(adp_desc) > len(description)
            and not _is_login_wall(adp_desc)):
        return adp_desc, adp_desc

    jsonld_desc = extract_jsonld_job_description(page_html)
    if (jsonld_desc and len(jsonld_desc) > len(description)
            and not _is_login_wall(jsonld_desc)):
        return jsonld_desc, jsonld_desc

    text = _clean_html_fragment(page_html)
    if _is_login_wall(text):
        # A sign-in wall is not the posting, however long it is.
        return None, None
    scan_text = text if len(text) > len(description) else description
    anchor = description[50:150].strip() if len(description) > 150 else description.strip()
    idx = text.find(anchor) if anchor else -1
    if status_code >= 400 and idx == -1:
        return None, None
    # The anchor starts 50 chars into the snippet. Prefer the
    # snippet's own opening words as the start; fall back to backing
    # up from the anchor, snapped to a word boundary, instead of
    # archiving a JD that begins mid-word.
    start = idx
    if idx > 0 and len(description) > 150:
        opening = text.find(description[:40].strip())
        if opening != -1:
            start = opening
        else:
            start = max(0, idx - 60)
            space = text.find(" ", start, idx)
            if space != -1:
                start = space + 1
    candidate = _extract_relevant_window(text, start, MAX_SCORING_CHARS)
    # Drop the Adzuna footer when the window ran into it.
    footer = candidate.find("©")
    if footer > len(description):
        candidate = candidate[:footer].rstrip()
    if len(candidate) > len(description):
        return candidate, scan_text
    return None, scan_text


def _adzuna_details_url(job: dict, url: str) -> str:
    """
    Adzuna's own details page for this job, on the same host as the
    redirect URL. Adzuna serves the full JD there (sometimes under a
    404 status) even when the employer's site JS-walls the fetch
    entirely — measured Dec 2026 for postings whose redirect chain ends
    at Appcast's JS-only click tracker or at HeyJobs' 202 challenge.
    Returns "" when no details URL can be derived or it is the URL
    already tried.
    """
    job_id = str(job.get("id", "") or "").strip()
    match = re.match(r"(https?://[^/]+)", url or "")
    if not job_id or not match:
        return ""
    details = f"{match.group(1)}/details/{job_id}"
    return "" if details == url else details


def _try_details_page(job: dict, url: str, description: str):
    """Fetch Adzuna's own /details/ page for this job and extract
    from it. Returns (found, scan, apply_href): found/scan like
    _extract_full_text, plus the signed Apply href from the same
    page. (None, None, None) when no details URL can be derived or
    the fetch came back empty."""
    details_url = _adzuna_details_url(job, url)
    if not details_url:
        return None, None, None
    resp = _fetch_posting_page(details_url)
    if resp is None:
        return None, None, None
    found, scan = _extract_full_text(resp.text, description,
                                     resp.status_code)
    apply_href = extract_adzuna_apply_href(resp.text, details_url)
    return found, scan, apply_href


def enrich_description(job: dict, details_first: bool = True) -> dict:
    """
    Return {"description": <text handed to the scorer>,
            "full_text": <the best complete JD text obtained this run>,
            "german_context": <focused German-mention excerpts, or ""
            if none found anywhere on the full page>,
            "truncated": <True when full_text is still just the API
            snippet and the snippet carries Adzuna's truncation mark>,
            "apply_url": <resolved final apply destination, the signed
            Adzuna apply href when resolution was walled, or None>}.

    Adzuna's API 'description' field is frequently a truncated snippet —
    even when it LOOKS reasonably long, it can still cut off before
    reaching requirements near the bottom of a posting. (The hard form
    of the truncation is exactly 500 chars ending in "…".) So we always
    attempt to fetch the full posting page. When that succeeds,
    'full_text' is the complete JD: the page's JSON-LD JobPosting
    description when one is found, else an anchored extraction from the
    cleaned page text capped at MAX_SCORING_CHARS. 'description' (what
    the scorer sees) is that same full text subject to the
    MAX_SCORING_CHARS safety ceiling — scoring no longer sees just a
    MAX_DESCRIPTION_CHARS window of the posting. 'german_context' is
    extracted from the FULL page separately — see
    extract_german_mentions — decoupling the German check entirely from
    that token budget.

    The details page is tried FIRST (details_first, the default since
    2026-12-11): it serves the complete JD in its adp-body section,
    while the /land/ad/ redirector 403s from some networks and the
    employer target behind it may JS-wall plain HTTP clients. The
    redirect chain is the fallback when the details page yields
    nothing better than the snippet.

    Falls back to the original snippet for every field on any failure —
    this must never raise, since a fetch failure shouldn't block scoring
    or sending the job. The fallback is no longer silent, though: when
    the snippet that survives carries the truncation mark, 'truncated'
    is True and the caller marks the archived JD as a snippet instead
    of letting it masquerade as the full text.
    """
    description = job.get("description", "") or ""
    url = job.get("redirect_url", "")

    # Fallback scan against whatever we have, in case the fetch below
    # fails entirely — better than no German check at all.
    full_text_for_scan = description
    full_text = description
    apply_href = None
    apply_url = job.get("apply_url")

    if not url:
        return {"description": description,
                "full_text": full_text,
                "german_context": extract_german_mentions(full_text_for_scan),
                "truncated": description.rstrip().endswith("…"),
                "apply_url": apply_url}

    if "linkedin.com" in url.lower():
        # LinkedIn is known to block/limit non-browser traffic and often
        # shows only a truncated preview without login — flagging this in
        # logs rather than adding LinkedIn-specific handling, so it's
        # visible whether this is even a live issue (does Adzuna surface
        # many LinkedIn listings?) and whether the generic fetch below
        # happens to succeed anyway.
        print(f"DEBUG '{job.get('title')}' redirects to LinkedIn — "
              f"fetch may be blocked or return a login-walled preview")

    try:
        if details_first:
            # The details page is the surface that actually serves
            # the JD for most postings (adp-body section).
            found, scan, apply_href = _try_details_page(
                job, url, description)
            if scan is not None:
                full_text_for_scan = scan
            if found is not None:
                full_text = found
                print(f"DEBUG fetched full JD for '{job.get('title')}' "
                      f"from the Adzuna details page "
                      f"({len(full_text)} chars)")

        if full_text == description:
            resp = _fetch_posting_page(url)
            if resp is not None:
                final_url = getattr(resp, "url", "") or ""
                if final_url and not _is_adzuna_url(final_url):
                    # The redirect chain already landed on the
                    # destination; that landing page is apply_url,
                    # no extra resolution request needed.
                    apply_url = _clean_final_url(final_url)
                elif apply_href is None:
                    apply_href = extract_adzuna_apply_href(resp.text, url)
                found, scan = _extract_full_text(resp.text, description,
                                                 resp.status_code)
                if scan is not None:
                    full_text_for_scan = scan
                if found is not None:
                    full_text = found
                    print(f"DEBUG fetched full JD for '{job.get('title')}' "
                          f"({len(full_text)} chars)")

        if full_text == description and not details_first:
            # Last resort: Adzuna's own details page for this job. It
            # serves the full JD even for postings whose employer site
            # cannot be fetched by a plain HTTP client at all.
            found, scan, details_apply_href = _try_details_page(
                job, url, description)
            if apply_href is None:
                apply_href = details_apply_href
            if scan is not None:
                full_text_for_scan = scan
            if found is not None:
                full_text = found
                print(f"DEBUG fetched full JD for "
                      f"'{job.get('title')}' from the Adzuna "
                      f"details page ({len(full_text)} chars)")

        if not apply_url:
            if apply_href is None and "/land/ad/" in urlparse(url).path:
                apply_href = url
            if apply_href:
                apply_url = _resolve_apply_url(apply_href)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING full-JD fetch failed for '{job.get('title')}': {exc}",
              file=sys.stderr)

    german_context = extract_german_mentions(full_text_for_scan)
    if len(full_text) > MAX_SCORING_CHARS:
        scoring_text = _extract_relevant_window(full_text, 0, MAX_SCORING_CHARS)
    else:
        scoring_text = full_text
    truncated = (full_text == description
                 and description.rstrip().endswith("…"))
    job["apply_url"] = apply_url
    return {"description": scoring_text, "full_text": full_text,
            "german_context": german_context, "truncated": truncated,
            "apply_url": apply_url}


# ---------------------------------------------------------------------
# Healing truncated archives
#
# A run whose fetches are walled (a bad-IP morning on the runner can
# fail every stage for every posting, as on 2026-12-05, when all 19
# archives landed as snippets) archives honest stamped snippets.
# Two mechanisms upgrade them to full texts later: an in-run retry
# after a pause, and a cross-run queue that retries snippet archives
# left by earlier runs. Scoring is never redone - the Telegram
# alert already went out; healing repairs the archive that
# downstream tooling reads.

HEAL_PER_RUN = 8
HEAL_RETRY_DELAY_SECONDS = 45


def _retry_truncated_this_run(truncated_jobs) -> None:
    """One delayed second attempt, details page first, for jobs
    this run could only archive as snippets. Rewrites the staged
    archive via jd_store's heal overwrite. Never raises."""
    if not truncated_jobs:
        return
    print(f"HEAL retrying {len(truncated_jobs)} truncated archive(s) "
          f"after {HEAL_RETRY_DELAY_SECONDS}s (details page first)")
    if _past_deadline(HEAL_DEADLINE_SECONDS):
        print("HEAL skipping in-run retry: heal deadline reached; "
              "the cross-run queue will retry these")
        return
    time.sleep(HEAL_RETRY_DELAY_SECONDS)
    for job, match in truncated_jobs:
        if _past_deadline(HEAL_DEADLINE_SECONDS):
            print("HEAL stopping in-run retry: heal deadline "
                  "reached; the cross-run queue will retry the rest")
            return
        try:
            enriched = enrich_description(job, details_first=True)
            if enriched["truncated"]:
                print(f"HEAL still truncated: '{job.get('title')}'")
                continue
            jd_store.save_jd(
                job_id=str(job.get("id", "")),
                title=job.get("title", ""),
                company=(job.get("company") or {}).get(
                    "display_name", ""),
                location=(job.get("location") or {}).get(
                    "display_name", ""),
                url=job.get("redirect_url", ""),
                apply_url=enriched.get("apply_url") or job.get("apply_url"),
                source="adzuna",
                score=(match or {}).get("match_score"),
                full_text=enriched["full_text"],
                truncated=False,
                overwrite_truncated=True)
            print(f"HEALED '{job.get('title')}' "
                  f"({len(enriched['full_text'])} chars)")
        except Exception as exc:  # noqa: BLE001
            print(f"WARNING heal retry failed for "
                  f"'{job.get('title')}': {exc}", file=sys.stderr)
        time.sleep(1)


def _heal_batch(pending, now_epoch=None):
    """Pick this run's heal batch from the pending truncated archives.

    Newest first (fresh postings are the ones downstream stats read),
    rotated by a half-hour slot so a permanently unhealable head of
    the queue (a posting that now answers 410 Gone) cannot block the
    rest forever: the old code always retried the same first
    HEAL_PER_RUN files in filename order, so two dead postings plus
    a walled runner starved every newer archive behind them.
    """
    ordered = sorted(
        pending,
        key=lambda a: a["headers"].get("Captured", ""),
        reverse=True)
    if len(ordered) <= HEAL_PER_RUN:
        return ordered
    slot = int((now_epoch if now_epoch is not None else time.time())
               // 1800)
    offset = (slot * HEAL_PER_RUN) % len(ordered)
    rotated = ordered[offset:] + ordered[:offset]
    return rotated[:HEAL_PER_RUN]


def heal_truncated_archives() -> None:
    """Retry full-text fetches for snippet archives left by earlier
    runs. The workflow clones job-hunt-data and points JD_HEAL_DIR
    at its jd_texts/; each stamped file there is rebuilt into a job
    (id, title, URL, snippet) and re-enriched, details page first.
    Healed texts are staged via jd_store (original Captured kept)
    for push_jds to carry over. Never raises."""
    raw = os.environ.get("JD_HEAL_DIR", "").strip()
    if not raw:
        return
    heal_dir = Path(raw)
    if not heal_dir.is_dir():
        print(f"HEAL JD_HEAL_DIR {raw!r} is not a directory - "
              f"skipping", file=sys.stderr)
        return
    pending = []
    for path in sorted(heal_dir.glob("*.md")):
        archived = jd_store.read_archived_jd(path)
        if not archived or not archived["truncated"]:
            continue
        # Adzuna heal candidates only: this queue must never retry
        # LinkedIn scan summaries (no Source header, LinkedIn URL).
        # Those belong to linkedin_alert.py's guest-endpoint heal;
        # fetching them here returns the LinkedIn login wall, which
        # overwrote archives and starved real Adzuna snippets
        # (measured 2027-01-02).
        headers = archived["headers"]
        url = headers.get("URL", "")
        host_match = re.match(r"https?://([^/]+)", url)
        host = host_match.group(1).lower() if host_match else ""
        if headers.get("Source", "").strip().lower() != "adzuna":
            continue
        if "adzuna." not in host:
            continue
        pending.append(archived)
    if not pending:
        return
    print(f"HEAL {len(pending)} truncated archive(s) found; "
          f"retrying up to {HEAL_PER_RUN} this run")
    for archived in _heal_batch(pending):
        if _past_deadline(HEAL_DEADLINE_SECONDS):
            print("HEAL stopping: heal deadline reached; "
                  "remaining archives retry next run")
            return
        headers = archived["headers"]
        job = {"id": headers.get("Job ID", ""),
               "title": headers.get("Title", ""),
               "redirect_url": headers.get("URL", ""),
               "apply_url": headers.get("Apply URL"),
               "description": archived["body"]}
        score = None
        raw_score = headers.get("Score", "")
        if raw_score.endswith("/10"):
            try:
                score = int(raw_score.split("/", 1)[0])
            except ValueError:
                score = None
        try:
            enriched = enrich_description(job, details_first=True)
            if (enriched["truncated"]
                    or _is_login_wall(enriched["full_text"])
                    or len(enriched["full_text"])
                    <= len(archived["body"])):
                print(f"HEAL still truncated: '{job['title']}'")
                continue
            jd_store.save_jd(
                job_id=job["id"], title=job["title"],
                company=headers.get("Company", ""),
                location=headers.get("Location", ""),
                url=job["redirect_url"],
                apply_url=(enriched.get("apply_url")
                           or headers.get("Apply URL")),
                source="adzuna",
                score=score, full_text=enriched["full_text"],
                truncated=False,
                captured=headers.get("Captured"))
            print(f"HEALED '{job['title']}' "
                  f"({len(enriched['full_text'])} chars)")
        except Exception as exc:  # noqa: BLE001
            print(f"WARNING heal failed for '{job['title']}': {exc}",
                  file=sys.stderr)
        time.sleep(1)


def format_posted_time(created: str) -> str:
    """Format Adzuna's 'created' ISO timestamp as readable Berlin local time."""
    try:
        dt_utc = parse_iso(created)
        dt_berlin = dt_utc.astimezone(ZoneInfo("Europe/Berlin"))
        return dt_berlin.strftime("%d %b %Y, %I:%M %p")
    except Exception:  # noqa: BLE001
        return created or "Unknown"


def send_batch_header(count: int) -> None:
    """Send a single divider message marking the start of this run's batch,
    so it's easy to see where a new run's results begin in the chat
    without checking individual message timestamps."""
    now_berlin = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%d %b %Y, %I:%M %p")
    text = (
        f"💼 NEW BATCH — {count} ROLE{'S' if count != 1 else ''} 💼\n"
        f"{now_berlin}"
    )

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        api_url,
        json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
        timeout=15,
    )
    resp.raise_for_status()


def send_telegram(label: str, job: dict, match: dict) -> None:
    title = job.get("title", "Untitled role")
    company = job.get("company", {}).get("display_name", "Unknown company")
    location = job.get("location", {}).get("display_name", "Unknown location")
    url = job.get("redirect_url", "")
    salary_min = job.get("salary_min")
    salary_max = job.get("salary_max")

    posted_line = f"\n\n🕒 Posted: {html.escape(format_posted_time(job.get('created', '')))}"

    salary_line = ""
    if salary_min and salary_max:
        salary_line = f"\n\n💰 {salary_min:,.0f}–{salary_max:,.0f}"

    score = match.get("match_score")
    score_line = ""
    if score:
        score_line = f"\n\n🎯 Match: {html.escape(str(score))}/10 — {html.escape(match.get('match_reason', ''))}"

    german_line = f"\n\n🇩🇪 German: {html.escape(match.get('german_requirement', 'Not mentioned'))}"

    exp = match.get("years_experience", "Not mentioned")
    exp_line = ""
    if exp and exp.lower() != "not mentioned":
        exp_line = f"\n\n📅 Experience: {html.escape(exp)}"


    text = (
        f"{html.escape(label)} — New role\n\n"
        f"<b>{html.escape(title)}</b>\n"
        f"{html.escape(company)} · {html.escape(location)}{posted_line}{salary_line}"
        f"{score_line}{german_line}{exp_line}\n\n"
        f"{html.escape(url)}"
    )

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    resp = requests.post(
        api_url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        },
        timeout=15,
    )
    resp.raise_for_status()


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class GroqQuotaExhausted(Exception):
    """Raised when Groq's DAILY request budget is exhausted. Groq's free
    tier is a small budget shared by everything using this API key
    (this script AND linkedin_alert.py), so once it's gone every
    remaining call this run would fail identically. run() stops scoring
    for the rest of the run instead of burning retries on each job."""


# --- Groq cooldown ---------------------------------------------------------
# A previous version slept AFTER each job that passed the filters. Jobs
# that were filtered out (German requirement / low score, i.e. most of
# them) hit a `continue` first and skipped the sleep entirely, so the
# next Groq call fired immediately: a burst of back-to-back calls that
# blew through the per-minute token limit after the first one or two
# jobs. The cooldown now lives here, in front of every single Groq
# request regardless of how the previous job turned out, and measures
# real elapsed time (so page-fetch time overlaps with the cooldown
# instead of adding to it).
_GROQ_COOLDOWN_MAX_SECONDS = 60
_last_groq_call_at = float("-inf")
_groq_cooldown_seconds = float(GROQ_CALL_PACING_SECONDS)


def _groq_throttle() -> None:
    global _last_groq_call_at
    wait = _groq_cooldown_seconds - (time.monotonic() - _last_groq_call_at)
    if wait > 0:
        time.sleep(wait)
    _last_groq_call_at = time.monotonic()


# Hidden reasoning tokens count against the per-minute token budget on
# gpt-oss models. "low" is plenty for extracting a score + two short
# fields and leaves room for more scored jobs per minute. Groq rejects
# this parameter (HTTP 400) on non-reasoning models, so it's dropped
# automatically if that ever happens (e.g. GROQ_MODEL changed).
_GROQ_REASONING_EFFORT = "low"
_send_reasoning_effort = True


def score_job_match(job: dict, description: str, german_context: str) -> dict:
    """
    Ask Groq to score how well this job matches the candidate profile,
    and to classify the German language requirement from a focused
    excerpt (see extract_german_mentions) rather than the whole JD —
    cheaper and more reliable than asking the model to find a brief
    mention buried somewhere in a long posting.

    Returns a dict like:
        {"match_score": 8, "match_reason": "...", "german_requirement": "..."}
    On any failure, returns a safe fallback dict rather than raising —
    callers should never let a scoring failure block sending the job or
    persisting state.
    """
    title = job.get("title", "")


    german_section = (
        f"Excerpts from the posting that mention German:\n{german_context}"
        if german_context
        else "No mention of 'German' or 'Deutsch' was found anywhere in "
             "the full posting text."
    )

    system_prompt = (
        "You are a job-matching assistant. Given a candidate profile, a "
        "job posting, and separately-extracted excerpts about German "
        "language mentions, respond with STRICT JSON only — no markdown, "
        "no code fences, no extra text — in exactly this schema:\n"
        '{"match_score": <integer 1-10>, "match_reason": "<one short '
        'sentence, under 20 words, on why this score>", "german_requirement": '
        '"<a short phrase precisely describing the German language '
        'situation>", "years_experience": "<the required years of '
        "experience exactly as stated in the posting, e.g. '5+ years', "
        "'1-3 years', '3+ years'; or 'Not mentioned' if the posting doesn't "
        'state a specific requirement>"}\n'
        "Base match_score and match_reason ONLY on how well the job aligns "
        "with the candidate's actual skills, experience, and target roles — "
        "not just keyword overlap. Do NOT factor the German language "
        "requirement into match_score or match_reason in any way — language "
        "is reported separately in german_requirement and must not affect "
        "or be mentioned in the other two fields.\n\n"
        "For german_requirement: base your answer ONLY on the separately "
        "provided German-mention excerpts (not the main posting text — "
        "those excerpts are the authoritative, complete set of every "
        "German mention found anywhere in the full posting). Use exactly "
        "one of these forms:\n"
        "- A phrase ending in a colon such as 'Von Vorteil, aber kein Muss:' "
        "or 'Nice to have:' is the HEADING of the list that FOLLOWS it. It "
        "never qualifies a requirement that appears before it.\n"
        "- If SEVERAL excerpts disagree, report the STRICTEST one: any "
        "excerpt saying German is required/fluent/C1 beats a 'plus' elsewhere.\n"
        "- 'Not mentioned' — if told no mention was found.\n"
        "- 'Mentioned as a plus, not required' — German is explicitly named "
        "as optional/nice-to-have/ideal-but-not-required (e.g. 'ideally "
        "German', 'German is a plus').\n"
        "- '<level> required' — German is stated as required, e.g. 'B2 "
        "required', 'Fluent German required', 'C1 required for client "
        "communication'. If no specific CEFR level is given but fluency is "
        "clearly required, say 'Fluent German required'."
    )
    user_prompt = (
        f"CANDIDATE PROFILE:\n{CANDIDATE_PROFILE}\n\n"
        f"JOB POSTING:\nTitle: {title}\nDescription: {description}\n\n"
        f"{german_section}"
    )

    request_body = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }
    global _send_reasoning_effort, _groq_cooldown_seconds
    if _send_reasoning_effort:
        request_body["reasoning_effort"] = _GROQ_REASONING_EFFORT

    # Retry on rate limits (429), but cap how long we'll actually wait.
    # Groq's Retry-After can suggest waits of many minutes when the token
    # quota is exhausted; honoring that would tie up the whole run.
    max_attempts = 3
    max_retry_wait_seconds = 15
    resp = None
    for attempt in range(1, max_attempts + 1):
        _groq_throttle()
        resp = requests.post(
            GROQ_API_URL,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json=request_body,
            timeout=30,
        )

        if resp.status_code == 400 and "reasoning_effort" in request_body \
                and "reasoning" in (resp.text or "").lower():
            # Model doesn't accept reasoning_effort: stop sending it.
            _send_reasoning_effort = False
            request_body.pop("reasoning_effort", None)
            print("Groq rejected reasoning_effort for this model; "
                  "retrying without it", file=sys.stderr)
            continue

        if resp.status_code != 429:
            break

        # x-ratelimit-remaining-requests is the DAILY (RPD) budget. A
        # long Retry-After alone isn't proof of that (a normal per-minute
        # refill can also suggest 15-30s+), so check the header.
        if (resp.headers.get("x-ratelimit-remaining-requests") or "").strip() == "0":
            reset = resp.headers.get("x-ratelimit-reset-requests", "unknown")
            raise GroqQuotaExhausted(f"daily request quota exhausted, resets in {reset}")

        # Per-minute limit: slow the rest of this run down instead of
        # hammering at the same rate that just got us throttled.
        _groq_cooldown_seconds = min(_groq_cooldown_seconds * 1.5, _GROQ_COOLDOWN_MAX_SECONDS)
        retry_after = float(resp.headers.get("Retry-After", 2 * attempt))
        if retry_after > max_retry_wait_seconds:
            print(f"Groq rate-limited (per-minute), suggested wait {retry_after:.0f}s "
                  f"exceeds {max_retry_wait_seconds}s cap; cooldown raised to "
                  f"{_groq_cooldown_seconds:.0f}s, giving up on this job for now",
                  file=sys.stderr)
            break
        print(f"Groq rate-limited (attempt {attempt}/{max_attempts}), waiting "
              f"{retry_after}s; cooldown raised to {_groq_cooldown_seconds:.0f}s",
              file=sys.stderr)
        time.sleep(retry_after)

    resp.raise_for_status()
    raw = resp.json()["choices"][0]["message"]["content"]

    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()

    parsed = json.loads(cleaned)
    return {
        "match_score": int(parsed.get("match_score", 0)),
        "match_reason": str(parsed.get("match_reason", "")).strip(),
        "german_requirement": str(parsed.get("german_requirement", "Not mentioned")).strip(),
        "years_experience": str(parsed.get("years_experience", "Not mentioned")).strip(),
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

_HARD_GERMAN_LEVEL_WORDS = tuple(_CONFIG["EXCLUDE_GERMAN_LEVELS"])


def is_hard_german_requirement(german_requirement: str) -> bool:
    """
    True if the LLM-extracted German requirement is a MANDATORY C1+,
    fluent, or native-level requirement. Per our prompt schema, the
    'plus, not required' case contains the phrase 'not required', so we
    explicitly exclude that from matching — otherwise a naive substring
    check on "required" would incorrectly flag optional mentions too.
    """
    text = (german_requirement or "").lower()
    if "not required" in text:
        return False
    if "required" not in text:
        return False
    return any(word in text for word in _HARD_GERMAN_LEVEL_WORDS)


def title_passes_gate(title: str) -> bool:
    """True if the title contains at least one required term (or the gate
    is disabled). Cheap local check that runs before any page fetch or
    LLM call."""
    return _REQUIRE_TITLE_RE is None or bool(_REQUIRE_TITLE_RE.search(title or ""))


def job_fingerprint(job: dict) -> tuple | None:
    """(title, company, location), normalized. The same posting is often
    indexed under several Adzuna IDs (reposts, multiple feeds); those
    share a fingerprint and only the first needs scoring/alerting."""
    title = re.sub(r"\s+", " ", (job.get("title") or "").lower()).strip()
    if not title:
        return None
    company = (job.get("company", {}).get("display_name") or "").lower().strip()
    location = (job.get("location", {}).get("display_name") or "").lower().strip()
    return (title, company, location)


def _iso_minus_one_second(iso: str) -> str:
    return (parse_iso(iso) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


# A job that can't be scored this run (rate limit, quota, per-run cap) is
# deferred to the next run rather than sent blank. If it's still
# unscorable after this many hours it's dropped, so one permanently
# failing job can never hold the cursor back indefinitely.
_DEFER_MAX_AGE_HOURS = 24
# Stop calling Groq for the rest of the run after this many scoring
# failures in a row (it's clearly throttled; the rest wait for next run).
_MAX_CONSECUTIVE_SCORING_FAILURES = 3


def run() -> None:
    state = load_state(STATE_FILE)
    print(f"DEBUG loaded state from {STATE_FILE}: {state}")
    last_seen = parse_iso(state["last_seen_iso"])
    # Ordered list (oldest -> newest) for FIFO retention across runs, plus
    # a set mirror for fast membership checks. recent_ids is the safety
    # net for a source "bumping" a listing's timestamp (same ID, newer
    # created date) so the time cursor alone would call it new again.
    recent_ids_list = list(state["recent_ids"])
    recent_ids_set = set(recent_ids_list)

    # Fetch both scopes and merge into one deduped list, keyed by job id,
    # so a Berlin job (which matches both queries) is processed once.
    all_jobs: dict[str, dict] = {}
    for location in FETCH_LOCATIONS:
        for job in fetch_jobs(location):
            job_id = str(job.get("id"))
            if job_id:
                all_jobs.setdefault(job_id, job)
    jobs = list(all_jobs.values())
    print(f"DEBUG merged {len(jobs)} unique jobs across both scopes")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Cursor bookkeeping. A job is RESOLVED once it reaches a final
    # outcome (sent, filtered, excluded, duplicate): it's remembered and
    # the cursor may move past it. A DEFERRED job has no outcome yet, so
    # the cursor is held just before the earliest deferred job and it
    # shows up as new again next run (the jobs resolved after it are
    # skipped then via recent_ids).
    resolved_cursor = state["last_seen_iso"]
    deferred_floor: str | None = None
    funnel = {"merged": len(jobs), "new": 0, "excluded": 0, "title_gate": 0,
              "duplicate": 0, "groq_calls": 0, "scored": 0, "filtered": 0,
              "sent": 0, "deferred": 0, "dropped_stale": 0}

    def resolve(job: dict) -> None:
        nonlocal resolved_cursor
        job_id = str(job.get("id"))
        if job_id not in recent_ids_set:
            recent_ids_set.add(job_id)
            recent_ids_list.append(job_id)
        created = job.get("created", "")
        # Clamp to "now": boards occasionally report bogus future 'created'
        # timestamps; letting one poison the cursor would make genuinely
        # new jobs look older than the cursor and get skipped forever.
        if created > now_iso:
            print(f"WARNING '{job.get('title')}' has a future-dated created "
                  f"timestamp ({created}), not advancing cursor past it")
        elif created > resolved_cursor:
            resolved_cursor = created

    def defer_or_drop(job: dict, why: str) -> None:
        nonlocal deferred_floor
        age = datetime.now(timezone.utc) - parse_iso(job["created"])
        if age > timedelta(hours=_DEFER_MAX_AGE_HOURS):
            print(f"Dropped (still unscored after {_DEFER_MAX_AGE_HOURS}h, "
                  f"{why}): {job.get('title')}")
            funnel["dropped_stale"] += 1
            resolve(job)
            return
        funnel["deferred"] += 1
        if deferred_floor is None or job["created"] < deferred_floor:
            deferred_floor = job["created"]

    # Stage 1: cheap local filters (no network, no LLM), oldest first.
    candidates: list[dict] = []
    seen_fingerprints: set = set()
    for job in sorted(jobs, key=lambda j: j.get("created", "")):
        job_id = str(job.get("id"))
        created = job.get("created", "")
        if not created or not job_id:
            continue
        if not (parse_iso(created) > last_seen and job_id not in recent_ids_set):
            continue
        funnel["new"] += 1

        exclude_reason = should_exclude(job)
        if exclude_reason:
            print(f"Skipped ({exclude_reason}): {job.get('title')}")
            funnel["excluded"] += 1
            resolve(job)
            continue

        if not title_passes_gate(job.get("title", "")):
            print(f"Skipped (title has none of the required terms): {job.get('title')}")
            funnel["title_gate"] += 1
            resolve(job)
            continue

        fingerprint = job_fingerprint(job)
        if fingerprint is not None:
            if fingerprint in seen_fingerprints:
                print(f"Skipped (duplicate posting of one already queued this run): "
                      f"{job.get('title')}")
                funnel["duplicate"] += 1
                resolve(job)
                continue
            seen_fingerprints.add(fingerprint)

        candidates.append(job)

    # Stage 2: fetch the full posting + score it with Groq. Only jobs that
    # actually got scored are ever sent, so MIN_MATCH_SCORE is never
    # bypassed by a job that merely failed to score.
    to_send = []
    truncated_jobs = []
    stop_reason: str | None = None
    consecutive_failures = 0
    for job in candidates:
        if stop_reason:
            defer_or_drop(job, stop_reason)
            continue
        if _past_deadline(ALERT_BUDGET_SECONDS):
            stop_reason = (f"alert time budget "
                           f"({ALERT_BUDGET_SECONDS}s) reached")
            print(f"Deferring remaining jobs: {stop_reason} "
                  f"after {funnel['groq_calls']} scored this run")
            defer_or_drop(job, stop_reason)
            continue
        if funnel["groq_calls"] >= MAX_JOBS_SCORED_PER_RUN:
            stop_reason = f"per-run scoring cap ({MAX_JOBS_SCORED_PER_RUN}) reached"
            print(f"Deferring remaining jobs: {stop_reason}")
            defer_or_drop(job, stop_reason)
            continue

        label = label_for_job(job)
        # The page fetch happens before the cooldown wait inside
        # score_job_match, so its time counts toward the cooldown.
        enriched = enrich_description(job)
        description = enriched["description"]
        full_text = enriched["full_text"]
        german_context = enriched["german_context"]
        print(f"DEBUG scoring '{job.get('title')}' with description "
              f"length {len(description)} chars, german_context "
              f"{'found (' + str(len(german_context)) + ' chars)' if german_context else 'NOT found'}")

        funnel["groq_calls"] += 1
        try:
            match = score_job_match(job, description, german_context)
        except GroqQuotaExhausted as exc:
            stop_reason = f"Groq daily quota exhausted ({exc})"
            print(f"WARNING {stop_reason}; deferring this and all remaining jobs "
                  f"to the next run", file=sys.stderr)
            defer_or_drop(job, stop_reason)
            continue
        except Exception as exc:  # noqa: BLE001
            consecutive_failures += 1
            print(f"WARNING scoring failed for '{job.get('title')}': {exc}; "
                  f"deferring to next run", file=sys.stderr)
            defer_or_drop(job, "scoring failed")
            if consecutive_failures >= _MAX_CONSECUTIVE_SCORING_FAILURES:
                stop_reason = f"{consecutive_failures} scoring failures in a row"
                print(f"WARNING {stop_reason}; deferring the remaining jobs",
                      file=sys.stderr)
            continue

        consecutive_failures = 0
        funnel["scored"] += 1
        resolve(job)

        # Archive the full JD for every scored job — including ones the
        # German/score filters below are about to drop. Best-effort:
        # save_jd never raises and no-ops when JD archiving isn't
        # configured for this run. When the full JD could not be fetched
        # and only Adzuna's truncated snippet survives, the archive file
        # is explicitly marked as truncated (and the run log says so) —
        # a snippet must never masquerade as the complete JD downstream.
        if enriched["truncated"]:
            print(f"WARNING archiving TRUNCATED Adzuna snippet for "
                  f"'{job.get('title')}' (job {job.get('id')}) — the full "
                  f"JD could not be fetched; the archive file is marked "
                  f"'Truncated: yes'", file=sys.stderr)
            truncated_jobs.append((job, match))
        jd_store.save_jd(
            job_id=str(job.get("id", "")),
            title=job.get("title", ""),
            company=(job.get("company") or {}).get("display_name", ""),
            location=(job.get("location") or {}).get("display_name", ""),
            url=job.get("redirect_url", ""),
            apply_url=enriched.get("apply_url") or job.get("apply_url"),
            source="adzuna",
            score=match.get("match_score"),
            full_text=full_text,
            truncated=enriched["truncated"],
        )

        # Safety net: the small model sometimes reports "plus" although a
        # mention clearly says fluent/required. Trust the local check.
        if not is_hard_german_requirement(match.get("german_requirement", "")):
            hard = detect_hard_german(german_context)
            if hard:
                print(f"DEBUG German override for '{job.get('title')}': LLM said "
                      f"'{match.get('german_requirement')}' but text says: ...{hard}...")
                match["german_requirement"] = "Fluent German required"

        if is_hard_german_requirement(match.get("german_requirement", "")):
            print(f"Skipped (requires {match.get('german_requirement')}): "
                  f"{job.get('title')}")
            funnel["filtered"] += 1
            continue

        score = match.get("match_score")
        if score is not None and score < MIN_MATCH_SCORE:
            print(f"Skipped (match score {score} < {MIN_MATCH_SCORE}): "
                  f"{job.get('title')}")
            funnel["filtered"] += 1
            continue

        to_send.append((job, label, match))

    # Pass 2: batch header (accurate count), then each job.
    if to_send:
        try:
            send_batch_header(len(to_send))
        except Exception as exc:  # noqa: BLE001
            # Never let the divider message block the actual job alerts.
            print(f"WARNING failed to send batch header: {exc}", file=sys.stderr)

    for job, label, match in to_send:
        try:
            send_telegram(label, job, match)
            funnel["sent"] += 1
            print(f"Sent alert ({label}): {job.get('title')} "
                  f"(match={match.get('match_score')})")
        except Exception as exc:  # noqa: BLE001
            # Never let one bad message crash the run: that would skip
            # save_state() below and resend everything next run.
            print(f"ERROR sending Telegram message for "
                  f"'{job.get('title')}': {exc}", file=sys.stderr)

        try:
            save_state(STATE_FILE, {
                "last_seen_iso": state["last_seen_iso"],
                "recent_ids": recent_ids_list[-RECENT_ID_CAP:],
            })
        except Exception as exc:  # noqa: BLE001
            print(f"WARNING incremental state save failed: {exc}", file=sys.stderr)
        time.sleep(0.3)  # be polite to Telegram's rate limits


    final_cursor = resolved_cursor
    if deferred_floor is not None:
        pinned = _iso_minus_one_second(deferred_floor)
        if pinned < final_cursor:
            final_cursor = pinned
    if final_cursor < state["last_seen_iso"]:
        final_cursor = state["last_seen_iso"]


    trimmed = recent_ids_list[-RECENT_ID_CAP:]

    new_state = {
        "last_seen_iso": final_cursor,
        "recent_ids": trimmed,
    }
    print(f"DEBUG funnel: {funnel}")
    print(f"DEBUG about to write state: {new_state}")
    save_state(STATE_FILE, new_state)
    print(f"DEBUG state file now on disk: {STATE_FILE.read_text()}")

    # State is saved and alerts are sent; only now give this run's
    # truncated archives their delayed second fetch attempt, so a
    # heal failure can never cost an alert or a state write.
    try:
        _retry_truncated_this_run(truncated_jobs)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING in-run heal pass failed: {exc}",
              file=sys.stderr)

    if funnel["new"] == 0:
        print("No new jobs this run.")


def main() -> None:
    STATE_DIR.mkdir(exist_ok=True)
    # Alerts first, healing second: healing used to run before the
    # alert pass, so a slow heal queue ate the step's 25 minutes
    # before a single alert was scored (run #5507, 2026-12-15).
    # Healing is archive repair and can always wait a run; alerts
    # cannot. Both passes are time-budgeted above, so the script
    # exits cleanly inside the step limit either way.
    try:
        run()
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
    try:
        heal_truncated_archives()
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING heal queue failed: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
