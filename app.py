#!/usr/bin/env python3
"""Job Finder - LinkedIn public jobs -> local web UI.

Run:
    python3 app.py
Then open http://127.0.0.1:8000

Only stdlib, no dependencies.
"""
import html
import json
import os
import re
import socket
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MIN_INTERVAL = 3.5  # seconds between LinkedIn requests
CACHE_TTL = 900  # 15 min
DETAIL_CACHE_TTL = 21600  # 6 h
DETAIL_CACHE_FILE = os.path.join(BASE_DIR, ".detail_cache.json")
ARCHIVED_FILE = os.path.join(BASE_DIR, ".archived.json")
MAX_DETAILS = 12  # detail pages fetched per search
DEFAULT_KEYWORDS = "data entry, internship, junior data, trainee"
DEFAULT_LOCATION = "Timișoara, Romania"
DEFAULT_LEVEL = "entry"
LEVEL_QUERIES = {
    "entry": ["internship", "junior", "entry level", "working student"],
    "internship": ["internship", "working student"],
    "entry_internship": ["internship", "junior", "entry level", "working student"],
    "any": [],
}

_net_lock = threading.Lock()
_last_req = 0.0
_cache = {}
_detail_cache = {}
_archived = {}
_cache_lock = threading.Lock()

SENIOR_RE = re.compile(r"\b(senior|sr|lead|principal|head|director|manager|architect|vp)\b")
OTHER_LANG_TITLE_RE = re.compile(
    r"\b(german|french|spanish|italian|dutch|portuguese|polish|hungarian|"
    r"deutsch|francais|espanol|italiano|nederlands|portugues)\b"
)
STOPWORDS = {"with", "and", "the", "of", "in", "for", "a", "an", "to"}

LANGUAGE_NAMES = {
    "germană": ("german", "deutsch"),
    "franceză": ("french", "francais"),
    "spaniolă": ("spanish", "espanol"),
    "italiană": ("italian", "italiano"),
    "olandeză": ("dutch", "nederlands"),
    "portugheză": ("portuguese", "portugues"),
    "poloneză": ("polish", "polski"),
    "maghiară": ("hungarian", "magyar"),
    "rusă": ("russian",),
    "chineză": ("chinese", "mandarin"),
    "japoneză": ("japanese",),
    "coreeană": ("korean",),
    "turcă": ("turkish",),
    "bulgară": ("bulgarian",),
    "cehă": ("czech",),
    "greacă": ("greek",),
    "ucraineană": ("ukrainian",),
}

LANG_REQ_PATTERNS = [
    r"\bwith\s+{lang}\b",
    r"\b{lang}\s+(language|speaking|speaker|skills?|level|b[12]|c[12])\b",
    r"\b(b[12]|c[12])\s+{lang}\b",
    r"\b(fluent|proficien\w*|advanced|good|very good|excellent|basic|intermediate|"
    r"knowledge of|command of|speaking|spoken|written|verbal|communicat\w*)\s+"
    r"(in\s+|of\s+)?{lang}\b",
    r"(?:english|romanian)\s+(?:and|or|&|/)\s+{lang}\b",
    r"\b{lang}\s+(?:and|or|&|/)\s+(?:english|romanian)\b",
]
LANG_NEGATIVE_RE = re.compile(
    r"(is a plus|nice to have|advantage|beneficial|not mandatory|not required|optional)"
)

NUM = r"(\d{1,2}(?:[.,]\d)?)"
YEARS_PATTERNS = [
    re.compile(rf"{NUM}\s*(?:\+|plus)?\s*(?:-|–|—|to)\s*{NUM}\s*(?:years?|yrs?|ani)\b"),
    re.compile(rf"{NUM}\s*\+\s*(?:years?|yrs?|ani)\b"),
    re.compile(rf"(?:at least|minimum|min\.?|minim(?:um)?)\s*{NUM}\s*(?:years?|yrs?|ani)\b"),
    re.compile(rf"{NUM}\s*(?:years?|yrs?|ani)\s*(?:of\s+|de\s+)?(?:experience|experienta)\b"),
    re.compile(rf"(?:experience|experienta)\s*(?:of|de|:)?\s*{NUM}\s*(?:years?|yrs?|ani)\b"),
]
TITLE_YEARS_RE = re.compile(rf"{NUM}\s*\+?\s*(?:years?|yrs?|ani)\b")
EXPERIENCE_CONTEXT_RE = re.compile(
    r"\b(experience|experienta|professional|relevant|working|hands[- ]on|industry|"
    r"role|position|background|proven|track record|similar|anterior|seniority)\b"
)
BENEFIT_CONTEXT_RE = re.compile(
    r"\b(vacation|holiday|salary|wage|contract|warranty|guarantee|subscription|"
    r"lease|bonus|benefits?|days?/year|per year|once a year|anniversary)\b"
)


def normalize(text):
    text = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _throttle():
    global _last_req
    with _net_lock:
        wait = MIN_INTERVAL - (time.time() - _last_req)
        if wait > 0:
            time.sleep(wait)
        _last_req = time.time()


def fetch_page(keywords, location, start, tpr):
    params = {
        "keywords": keywords,
        "location": location,
        "start": start,
        "sortBy": "DD",
    }
    if tpr:
        params["f_TPR"] = tpr
    url = (
        "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
        + urllib.parse.urlencode(params)
    )
    last_error = None
    for attempt in range(3):
        _throttle()
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 429:
                time.sleep(7 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - network errors vary
            last_error = exc
            if attempt == 2:
                raise
            time.sleep(2)
    if last_error:
        raise last_error
    return ""


def fetch_search_page(location, tpr):
    params = {"keywords": "", "location": location, "sortBy": "DD"}
    if tpr:
        params["f_TPR"] = tpr
    url = "https://www.linkedin.com/jobs/search?" + urllib.parse.urlencode(params)
    last_error = None
    for attempt in range(3):
        _throttle()
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 429:
                time.sleep(7 * (attempt + 1))
                continue
            raise
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt == 2:
                raise
            time.sleep(2)
    if last_error:
        raise last_error
    return ""


def _clean(match):
    if not match:
        return ""
    return html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()


def parse_cards(page):
    jobs = []
    for chunk in page.split("<li>"):
        title_match = re.search(
            r"base-search-card__title[^>]*>\s*(.*?)\s*</h3>", chunk, re.S
        )
        if not title_match:
            continue
        href_match = re.search(r'href="(https://[^"?]*jobs/view/[^"?]+)', chunk)
        if not href_match:
            continue
        path = href_match.group(1).split("?")[0]
        ids = re.findall(r"(\d{6,})", path)
        if not ids:
            continue
        job_id = ids[-1]
        date_match = re.search(r'listdate[^>]*datetime="([^"]+)"', chunk)
        jobs.append(
            {
                "id": job_id,
                "title": _clean(title_match),
                "company": _clean(
                    re.search(r"base-search-card__subtitle[^>]*>(.*?)</h4>", chunk, re.S)
                ),
                "location": _clean(
                    re.search(r"job-search-card__location[^>]*>(.*?)</span>", chunk, re.S)
                ),
                "date": date_match.group(1) if date_match else "",
                "url": f"https://www.linkedin.com/jobs/view/{job_id}",
            }
        )
    return jobs


def fetch_job_detail(job_id):
    cached = get_detail_cached(job_id)
    if cached is not None:
        return cached

    url = f"https://www.linkedin.com/jobs/view/{job_id}"
    page = None
    for attempt in range(2):
        _throttle()
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                page = resp.read().decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                time.sleep(8 * (attempt + 1))
                continue
            return None
        except Exception:  # noqa: BLE001
            if attempt == 1:
                return None
            time.sleep(2)

    if not page:
        return None

    desc_match = re.search(
        r'<div class="show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>', page, re.S
    )
    description = ""
    if desc_match:
        description = html.unescape(re.sub(r"<[^>]+>", "\n", desc_match.group(1)))
        description = re.sub(r"[ \t]+", " ", description)
        description = re.sub(r"\n\s*\n+", "\n", description).strip()

    posted = _clean(
        re.search(r"posted-time-ago__text[^>]*>\s*(.*?)\s*</span>", page, re.S)
    )
    criteria = [
        html.unescape(re.sub(r"<[^>]+>", "", item)).strip()
        for item in re.findall(
            r"description__job-criteria-text[^>]*>\s*(.*?)\s*</span>", page, re.S
        )
    ]

    detail = {
        "description": description,
        "posted": posted,
        "criteria": [c for c in criteria if c],
    }
    set_detail_cached(job_id, detail)
    return detail


def get_detail_cached(job_id):
    with _cache_lock:
        entry = _detail_cache.get(job_id)
        if entry and time.time() - entry[0] < DETAIL_CACHE_TTL:
            return entry[1]
    return None


def set_detail_cached(job_id, value):
    with _cache_lock:
        _detail_cache[job_id] = (time.time(), value)


def load_detail_cache():
    try:
        with open(DETAIL_CACHE_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return
    now = time.time()
    with _cache_lock:
        for job_id, entry in raw.items():
            try:
                stamp, value = entry
            except (TypeError, ValueError):
                continue
            if now - stamp < DETAIL_CACHE_TTL:
                _detail_cache[job_id] = (stamp, value)


def save_detail_cache():
    with _cache_lock:
        raw = {job_id: [stamp, value] for job_id, (stamp, value) in _detail_cache.items()}
    tmp = DETAIL_CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False)
        os.replace(tmp, DETAIL_CACHE_FILE)
    except OSError:
        pass


def load_archived():
    try:
        with open(ARCHIVED_FILE, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return
    with _cache_lock:
        _archived.clear()
        if isinstance(raw, dict):
            for job_id, entry in raw.items():
                if isinstance(entry, dict):
                    _archived[str(job_id)] = entry
        elif isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict) and entry.get("id"):
                    _archived[str(entry["id"])] = entry


def save_archived():
    with _cache_lock:
        raw = dict(_archived)
    tmp = ARCHIVED_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False)
        os.replace(tmp, ARCHIVED_FILE)
    except OSError:
        pass


def archived_ids():
    with _cache_lock:
        return set(_archived)


def archive_signature(job):
    return normalize(job.get("title", "")) + "|" + normalize(job.get("company", ""))


def find_archive_entry(job):
    job_id = str(job.get("id", ""))
    with _cache_lock:
        entry = _archived.get(job_id)
        if entry:
            return entry
        signature = archive_signature(job)
        if signature != "|":
            for candidate in _archived.values():
                if candidate.get("signature") == signature:
                    return candidate
    return None


def entry_date(entry):
    raw = entry.get("date") or (entry.get("archived_at", "")[:10])
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def is_repost(job, entry):
    try:
        job_date = date.fromisoformat(job.get("date", ""))
    except ValueError:
        return False
    archived_date = entry_date(entry)
    return archived_date is not None and job_date > archived_date


def should_hide(job):
    entry = find_archive_entry(job)
    return bool(entry and not is_repost(job, entry))


def detect_languages(text):
    text_norm = normalize(text)
    found = []
    for display_name, variants in LANGUAGE_NAMES.items():
        hit = False
        for lang in variants:
            for pattern in LANG_REQ_PATTERNS:
                regex = re.compile(pattern.format(lang=re.escape(lang)))
                for match in regex.finditer(text_norm):
                    tail = text_norm[match.end(): match.end() + 70]
                    if LANG_NEGATIVE_RE.search(tail):
                        continue
                    hit = True
                    break
                if hit:
                    break
            if hit:
                break
        if hit:
            found.append(display_name)
    return found


def detect_min_years(text, bare=False):
    text_norm = normalize(text)
    patterns = YEARS_PATTERNS + ([TITLE_YEARS_RE] if bare else [])
    values = []
    for pattern in patterns:
        for match in pattern.finditer(text_norm):
            context = text_norm[max(0, match.start() - 90): match.end() + 90]
            if not bare:
                if BENEFIT_CONTEXT_RE.search(context):
                    continue
                if not EXPERIENCE_CONTEXT_RE.search(context):
                    continue
            groups = [g for g in match.groups() if g]
            nums = []
            for group in groups[:2]:
                try:
                    nums.append(float(group.replace(",", ".")))
                except ValueError:
                    pass
            if nums:
                values.append(min(nums))
    return min(values) if values else None


def enrich_job(job, english_only, no_experience):
    detail = fetch_job_detail(job["id"])
    if detail is None:
        job["description"] = ""
        job["description_status"] = "error"
        job["languages"] = []
        job["min_years"] = None
        job["posted"] = ""
        job["criteria"] = []
        return job, None

    combined = (job["title"] or "") + "\n" + detail["description"]
    languages = detect_languages(combined)
    min_years = detect_min_years(combined)
    if min_years is None:
        min_years = detect_min_years(job["title"], bare=True)

    job["description"] = detail["description"]
    job["description_status"] = "ok" if detail["description"] else "empty"
    job["languages"] = languages
    job["min_years"] = min_years
    job["posted"] = detail["posted"]
    job["criteria"] = detail["criteria"]

    if english_only and languages:
        return job, "cere limbă: " + ", ".join(languages)
    if no_experience and min_years is not None and min_years >= 1:
        return job, f"cere {min_years:g} ani experiență"
    return job, None


def query_tokens(keywords):
    tokens = set()
    for part in keywords.split(","):
        for token in re.findall(r"[a-z0-9]+", normalize(part)):
            if len(token) >= 3 and token not in STOPWORDS:
                tokens.add(token)
    return tokens


def title_relevant(title, tokens):
    title_norm = normalize(title)
    for token in tokens:
        if token == "intern":
            if re.search(r"\bintern(ship|s)?\b", title_norm):
                return True
        elif re.search(r"\b" + re.escape(token) + r"\b", title_norm):
            return True
    return False


def location_matches(job_location, wanted):
    wanted_norm = normalize(wanted.split(",")[0].strip())
    if not wanted_norm:
        return True
    job_norm = normalize(job_location)
    if wanted_norm in job_norm:
        return True
    # Timișoara queried jobs sometimes list the county / nearby villages.
    if wanted_norm.startswith("timisoara") and "timis" in job_norm:
        return True
    return False


def is_recent(date_str, days):
    if not date_str:
        return True
    try:
        job_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return True
    return job_date >= date.today() - timedelta(days=days)


def search_jobs(
    keywords, location, days, english_only=True, no_experience=True, level="entry"
):
    keywords = (keywords or "").strip()
    relaxed = not keywords
    tpr = f"r{days * 86400}" if days else ""
    tokens = query_tokens(keywords) if not relaxed else set()
    exclude_senior = relaxed or ("senior" not in tokens and "lead" not in tokens)

    found = {}
    errors = []

    def add_page(page):
        for job in parse_cards(page):
            found.setdefault(job["id"], job)

    if relaxed:
        if level == "any":
            # Broad search: same results as a normal LinkedIn search page.
            try:
                add_page(fetch_search_page(location, tpr))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"search: {exc}")
        else:
            for query in LEVEL_QUERIES.get(level, LEVEL_QUERIES[DEFAULT_LEVEL]):
                try:
                    add_page(fetch_page(query, location, 0, tpr))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{query}: {exc}")
    else:
        queries = [q.strip() for q in keywords.split(",") if q.strip()][:6]
        if not queries:
            queries = [keywords]
        for query in queries:
            try:
                add_page(fetch_page(query, location, 0, tpr))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{query}: {exc}")

    filtered = []
    for job in found.values():
        if should_hide(job):
            continue
        if not location_matches(job["location"], location):
            continue
        if not is_recent(job["date"], days):
            continue
        if not relaxed and not title_relevant(job["title"], tokens):
            continue
        if exclude_senior and SENIOR_RE.search(normalize(job["title"])):
            continue
        if OTHER_LANG_TITLE_RE.search(normalize(job["title"])) and not any(
            token in tokens
            for token in (
                "german",
                "french",
                "spanish",
                "italian",
                "dutch",
                "portuguese",
                "polish",
                "hungarian",
            )
        ):
            continue
        filtered.append(job)

    ordered = sorted(
        filtered, key=lambda job: (job["date"], job["title"]), reverse=True
    )

    needs_details = english_only or no_experience
    if needs_details:
        candidates = ordered[:MAX_DETAILS]
        skipped = ordered[MAX_DETAILS:]
    else:
        candidates = []
        skipped = ordered

    kept, excluded = [], []
    for job in candidates:
        job, reason = enrich_job(job, english_only, no_experience)
        if job.get("description_status") == "error":
            kept.append(job)
            continue
        if reason:
            excluded.append(
                {
                    "id": job["id"],
                    "title": job["title"],
                    "company": job["company"],
                    "location": job["location"],
                    "date": job["date"],
                    "url": job["url"],
                    "reason": reason,
                    "languages": job["languages"],
                    "min_years": job["min_years"],
                }
            )
        else:
            kept.append(job)

    for job in skipped:
        job["description"] = ""
        job["description_status"] = "skipped"
        job["languages"] = []
        job["min_years"] = None
        job["posted"] = ""
        job["criteria"] = []
        kept.append(job)

    kept.sort(key=lambda job: (job["date"], job["title"]), reverse=True)
    save_detail_cache()
    return kept, excluded, errors


def get_cached(key):
    with _cache_lock:
        entry = _cache.get(key)
        if entry and time.time() - entry[0] < CACHE_TTL:
            return entry[1]
    return None


def set_cached(key, value):
    with _cache_lock:
        _cache[key] = (time.time(), value)


class Handler(BaseHTTPRequestHandler):
    server_version = "JobFinder/1.0"

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self.send_file("index.html", "text/html; charset=utf-8")
            return
        if parsed.path == "/manifest.webmanifest":
            self.send_file("manifest.webmanifest", "application/manifest+json")
            return
        if parsed.path in (
            "/icon.svg",
            "/icon-192.png",
            "/icon-512.png",
            "/apple-touch-icon.png",
        ):
            content_type = (
                "image/svg+xml" if parsed.path == "/icon.svg" else "image/png"
            )
            self.send_file(parsed.path.lstrip("/"), content_type)
            return
        if parsed.path == "/api/jobs":
            self.handle_jobs(parsed.query)
            return
        if parsed.path == "/api/archived":
            self.handle_archived_list()
            return
        self.send_error(404, "Not found")

    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        if parsed.path == "/api/archive":
            self.handle_archive(body)
            return
        if parsed.path == "/api/unarchive":
            self.handle_unarchive(body)
            return
        self.send_error(404, "Not found")

    def handle_jobs(self, query_string):
        params = urllib.parse.parse_qs(query_string)
        keywords = params.get("keywords", [""])[0].strip()
        location = params.get("location", [DEFAULT_LOCATION])[0].strip() or DEFAULT_LOCATION
        try:
            days = int(params.get("days", ["30"])[0])
        except ValueError:
            days = 30
        days = max(1, min(days, 31))
        level = params.get("level", [DEFAULT_LEVEL])[0].strip() or DEFAULT_LEVEL
        if level not in LEVEL_QUERIES:
            level = DEFAULT_LEVEL
        english_only = params.get("english_only", ["0"])[0] not in ("0", "false", "off")
        no_experience = params.get("no_experience", ["0"])[0] not in ("0", "false", "off")

        key = (
            normalize(keywords),
            normalize(location),
            days,
            level,
            english_only,
            no_experience,
        )
        cached = get_cached(key)
        started = time.time()
        if cached is not None:
            payload = dict(cached)
            payload["cached"] = True
            payload["took"] = round(time.time() - started, 2)
            payload = self.apply_archived(payload)
            self.send_json(200, payload)
            return

        try:
            jobs, excluded, errors = search_jobs(
                keywords, location, days, english_only, no_experience, level
            )
        except Exception as exc:  # noqa: BLE001
            self.send_json(502, {"error": str(exc), "jobs": [], "count": 0})
            return

        payload = {
            "count": len(jobs),
            "jobs": jobs,
            "excluded": excluded,
            "excluded_count": len(excluded),
            "errors": errors,
            "keywords": keywords,
            "location": location,
            "days": days,
            "level": level,
            "english_only": english_only,
            "no_experience": no_experience,
        }
        set_cached(key, payload)
        payload = dict(payload)
        payload["cached"] = False
        payload["took"] = round(time.time() - started, 2)
        payload = self.apply_archived(payload)
        self.send_json(200, payload)

    @staticmethod
    def apply_archived(payload):
        jobs = payload.get("jobs", [])
        excluded = payload.get("excluded", [])
        hidden = set()
        stale = set()
        for job in jobs + excluded:
            entry = find_archive_entry(job)
            if not entry:
                continue
            if is_repost(job, entry):
                stale.add(str(entry.get("id")))
            else:
                hidden.add(job.get("id"))
        if stale:
            with _cache_lock:
                for job_id in stale:
                    _archived.pop(job_id, None)
            save_archived()
        if not hidden:
            return payload
        jobs = [job for job in jobs if job.get("id") not in hidden]
        excluded = [job for job in excluded if job.get("id") not in hidden]
        payload["jobs"] = jobs
        payload["excluded"] = excluded
        payload["count"] = len(jobs)
        payload["excluded_count"] = len(excluded)
        return payload

    def handle_archive(self, body):
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            self.send_json(400, {"error": "JSON invalid"})
            return
        job = data.get("job") if isinstance(data.get("job"), dict) else data
        job_id = str(job.get("id") or "").strip()
        if not job_id:
            self.send_json(400, {"error": "lipsește id"})
            return
        signature = archive_signature(job)
        entry = {
            "id": job_id,
            "title": job.get("title", ""),
            "company": job.get("company", ""),
            "location": job.get("location", ""),
            "date": job.get("date", ""),
            "url": job.get("url") or f"https://www.linkedin.com/jobs/view/{job_id}",
            "signature": signature,
            "archived_at": datetime.now().isoformat(timespec="seconds"),
        }
        with _cache_lock:
            for old_id, old_entry in list(_archived.items()):
                if old_id != job_id and old_entry.get("signature") == signature:
                    del _archived[old_id]
            _archived[job_id] = entry
        save_archived()
        self.send_json(200, {"ok": True, "id": job_id, "count": len(archived_ids())})

    def handle_unarchive(self, body):
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            self.send_json(400, {"error": "JSON invalid"})
            return
        job_id = str(data.get("id") or "").strip()
        if not job_id:
            self.send_json(400, {"error": "lipsește id"})
            return
        with _cache_lock:
            _archived.pop(job_id, None)
        save_archived()
        self.send_json(200, {"ok": True, "id": job_id, "count": len(archived_ids())})

    def handle_archived_list(self):
        with _cache_lock:
            items = list(_archived.values())
        items.sort(key=lambda item: item.get("archived_at", ""), reverse=True)
        self.send_json(200, {"count": len(items), "jobs": items})

    def send_file(self, filename, content_type):
        path = os.path.join(BASE_DIR, filename)
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            self.send_error(404, "Missing " + filename)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[jobfinder] " + fmt % args)


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    load_detail_cache()
    load_archived()
    server = ThreadingHTTPServer((host, port), Handler)
    print(
        f"Job Finder pornit pe http://{host}:{port}  (Ctrl+C pentru oprire)",
        flush=True,
    )
    if host in ("0.0.0.0", "::"):
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            lan_ip = probe.getsockname()[0]
            probe.close()
            print(
                f"Pe telefon (același Wi-Fi): http://{lan_ip}:{port}", flush=True
            )
        except OSError:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nOprit.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
