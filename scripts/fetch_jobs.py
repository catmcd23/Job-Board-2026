#!/usr/bin/env python3
"""Job Radar fetcher.

Reads companies.json, pulls open roles from each company's public
Greenhouse / Lever / Ashby job board, keeps sales/partnerships/GTM-ops
roles in NYC or US-remote, scores them, and writes data.json for the page.

Standard library only, so it runs on GitHub Actions with no installs.
"""
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPANIES = ROOT / "companies.json"
STATUS = ROOT / "status.json"
DATA = ROOT / "data.json"
SEEN = ROOT / "seen.json"

UA = {"User-Agent": "job-radar/1.0 (personal job search dashboard)"}
STALE_DAYS = 90

# ---------------------------------------------------------------- fetching

def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError):
        return None


def plain(h):
    """HTML (possibly entity-escaped, as Greenhouse sends it) -> plain text."""
    if not h:
        return ""
    t = html.unescape(html.unescape(h))
    t = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", t, flags=re.I)
    t = re.sub(r"<li[^>]*>", "\n• ", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"[ \t\xa0]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def ms_to_iso(ms):
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except Exception:
        return None


def from_greenhouse(slug):
    d = get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
    if not d or "jobs" not in d:
        return None
    out = []
    for j in d["jobs"]:
        out.append({
            "id": f"gh-{slug}-{j.get('id')}",
            "title": j.get("title", ""),
            "url": j.get("absolute_url", ""),
            "location": (j.get("location") or {}).get("name", "") or "",
            "remote_flag": False,
            "country": "",
            "workplace": "",
            "desc": plain(j.get("content")),
            "pay_hint": "",
            "posted": j.get("first_published") or j.get("updated_at"),
        })
    return out


def lever_pay(r):
    try:
        lo, hi, cur = r.get("min"), r.get("max"), r.get("currency") or "USD"
        if lo and hi and cur == "USD":
            return f"${int(lo)//1000}K–${int(hi)//1000}K"
    except Exception:
        pass
    return ""


def from_lever(slug):
    d = get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if not isinstance(d, list):
        return None
    out = []
    for j in d:
        cats = j.get("categories") or {}
        locs = cats.get("allLocations") or [cats.get("location") or ""]
        out.append({
            "id": f"lv-{slug}-{j.get('id')}",
            "title": j.get("text", ""),
            "url": j.get("hostedUrl", ""),
            "location": " / ".join(l for l in locs if l),
            "remote_flag": (j.get("workplaceType") == "remote"),
            "country": j.get("country") or "",
            "workplace": (j.get("workplaceType") or "").lower(),
            "desc": "\n".join([j.get("descriptionPlain") or plain(j.get("description"))]
                              + [f"{(l or {}).get('text','')}\n{plain((l or {}).get('content'))}" for l in (j.get("lists") or [])]
                              + [j.get("additionalPlain") or plain(j.get("additional"))]).strip(),
            "pay_hint": lever_pay(j.get("salaryRange")),
            "posted": ms_to_iso(j.get("createdAt")),
        })
    return out


def from_ashby(slug):
    d = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
    if not d or "jobs" not in d:
        return None
    out = []
    for j in d["jobs"]:
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""]
        locs += [(s or {}).get("location", "") for s in (j.get("secondaryLocations") or [])]
        addr = ((j.get("address") or {}).get("postalAddress") or {})
        out.append({
            "id": f"ab-{slug}-{j.get('id')}",
            "title": j.get("title", ""),
            "url": j.get("jobUrl", ""),
            "location": " / ".join(l for l in locs if l),
            "remote_flag": bool(j.get("isRemote")) or j.get("workplaceType") == "Remote",
            "country": addr.get("addressCountry") or "",
            "workplace": (j.get("workplaceType") or "").lower().replace("onsite", "on-site"),
            "desc": j.get("descriptionPlain") or plain(j.get("descriptionHtml")),
            "pay_hint": ((j.get("compensation") or {}).get("compensationTierSummary") or ""),
            "posted": j.get("publishedAt"),
        })
    return out


def post_json(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={**UA, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError):
        return None


def worth_details(job):
    """Cheap check before fetching a full description: right kind of role, right place
    (or a location we can't judge yet, like "3 Locations")."""
    if not categorize(job["title"])[0]:
        return False
    loc = job["location"] or ""
    return bool(location_tag(job)) or re.search(r"\d+ locations?", loc, re.I) or not loc.strip()


def from_smartrecruiters(slug):
    base = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    items, offset = [], 0
    while True:
        d = get_json(f"{base}?limit=100&offset={offset}")
        if not d or "content" not in d:
            if offset == 0:
                return None
            break
        items += d["content"]
        offset += 100
        if offset >= (d.get("totalFound") or 0) or not d["content"] or offset >= 2000:
            break
    if not items:
        return []  # board exists but empty, or unknown company (treated as not found unless ats is set)
    out = []
    for j in items:
        loc = j.get("location") or {}
        job = {
            "id": f"sr-{slug}-{j.get('id')}",
            "title": j.get("name", ""),
            "url": f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}",
            "location": loc.get("fullLocation") or ", ".join(x for x in [loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()] if x),
            "remote_flag": bool(loc.get("remote")),
            "country": (loc.get("country") or ""),
            "workplace": "remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else ""),
            "desc": "",
            "pay_hint": "",
            "posted": j.get("releasedDate"),
        }
        if worth_details(job):
            det = get_json(f"{base}/{j.get('id')}") or {}
            secs = ((det.get("jobAd") or {}).get("sections") or {})
            job["desc"] = "\n".join(plain((secs.get(k) or {}).get("text")) for k in
                                    ("jobDescription", "qualifications", "additionalInformation", "companyDescription")).strip()
            job["url"] = det.get("postingUrl") or job["url"]
            time.sleep(0.1)
        out.append(job)
    return out


WORKDAY_SEARCHES = ["account executive", "partner", "partnerships", "account manager", "sales",
                    "deal desk", "revenue operations", "sales operations", "gtm strategy", "sales strategy",
                    "business development", "alliances"]


def workday_parts(slug):
    """'acme.wd5.myworkdayjobs.com/External' (or a full careers URL) -> (host, tenant, site)."""
    s = re.sub(r"^https?://", "", slug.strip()).rstrip("/")
    host, _, path = s.partition("/")
    parts = [p for p in path.split("/") if p and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]
    if not host or not parts:
        return None
    return host, host.split(".")[0], parts[0]


def workday_posted(txt):
    t = (txt or "").lower()
    now = datetime.now(timezone.utc)
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\+?\s*days?", t)
        if not m:
            return None
        days = int(m.group(1))
    return datetime.fromtimestamp(now.timestamp() - days * 86400, tz=timezone.utc).isoformat()


def from_workday(slug):
    p = workday_parts(slug)
    if not p:
        return None
    host, tenant, site = p
    api = f"https://{host}/wday/cxs/{tenant}/{site}"
    found, ok = {}, False
    for q in WORKDAY_SEARCHES:
        for offset in range(0, 200, 20):
            d = post_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": q})
            if not d or "jobPostings" not in d:
                break
            ok = True
            for j in d["jobPostings"]:
                if j.get("externalPath"):
                    found.setdefault(j["externalPath"], j)
            if len(d["jobPostings"]) < 20:
                break
            time.sleep(0.1)
    if not ok:
        return None
    out = []
    for path, j in found.items():
        job = {
            "id": f"wd-{tenant}-{path.rsplit('_', 1)[-1]}",
            "title": j.get("title", ""),
            "url": f"https://{host}/{site}{path}",
            "location": j.get("locationsText") or "",
            "remote_flag": False,
            "country": "",
            "workplace": "",
            "desc": "",
            "pay_hint": "",
            "posted": workday_posted(j.get("postedOn")),
        }
        if not worth_details(job):
            continue  # Workday boards are huge; only keep what could make the cut
        det = (get_json(f"{api}{path}") or {}).get("jobPostingInfo") or {}
        if det:
            locs = [det.get("location") or ""] + list(det.get("additionalLocations") or [])
            job["location"] = " / ".join(l for l in locs if l) or job["location"]
            rt = (det.get("remoteType") or "").lower()
            job["remote_flag"] = "remote" in rt
            job["workplace"] = "remote" if "remote" in rt else ("hybrid" if "hybrid" in rt else ("on-site" if "site" in rt or "office" in rt else ""))
            job["country"] = ((det.get("country") or {}).get("descriptor") or "")
            job["desc"] = plain(det.get("jobDescription"))
            job["url"] = det.get("externalUrl") or job["url"]
            if det.get("startDate"):
                job["posted"] = det["startDate"]
        out.append(job)
        time.sleep(0.1)
    return out


JSEARCH = ROOT / "jsearch.json"
JSEARCH_QUERIES = ["account executive in New York, NY", "partnerships manager in New York, NY",
                   "deal desk OR revenue operations OR GTM strategy in New York, NY", "account executive remote",
                   "partnerships remote"]


JUNK_PUBLISHERS = re.compile(
    r"jobleads|talent\.com|trabajo|vizajobs|jobgether|ladders|jooble|recruit\.net|bebee|dailyremote|"
    r"npo\.net|idealist|simplyhired|adzuna|careerbuilder|lensa|jobright|salary\.com|monster|whatjobs|"
    r"learn4good|tallo|jobilize|snagajob|myjobhelper|clearancejobs|jobsora|jobrapido|neuvoo|getwork|"
    r"himalayas|remoterocketship|wellfound|builtin|^jobs$|hiring cafe|careerjet|jobvertise|teal|"
    r"selby jennings|robert half|recruiter|staffing", re.I)


def best_apply(j):
    """Pick a link that isn't a junk aggregator repost: the company's own site first,
    then LinkedIn/Indeed/ZipRecruiter/Glassdoor. Returns (publisher, link) or (None, None)."""
    opts = list(j.get("apply_options") or [])
    opts.append({"publisher": j.get("job_publisher"), "apply_link": j.get("job_apply_link"),
                 "is_direct": j.get("job_apply_is_direct")})
    good = [o for o in opts if o.get("apply_link") and not JUNK_PUBLISHERS.search(o.get("publisher") or "")]
    if not good:  # only on repost sites: keep it, just use the link we have
        good = [o for o in opts if o.get("apply_link")]
        if not good:
            return None, None
    big = re.compile(r"linkedin|indeed|ziprecruiter|glassdoor", re.I)
    good.sort(key=lambda o: (big.search(o.get("publisher") or "") is not None, not o.get("is_direct")))
    return good[0].get("publisher") or "Web", good[0]["apply_link"]


def from_jsearch(exclude):
    """Open-web search (Google Jobs via RapidAPI's JSearch). Calls the API at most once
    every 20 hours to stay inside the free plan; other runs reuse the saved results."""
    import os
    key = os.environ.get("JSEARCH_API_KEY", "").strip()
    if not key:
        return []
    cache = load(JSEARCH, {})
    fresh = False
    try:
        fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(cache["fetched_at"])).total_seconds() < 20 * 3600
    except Exception:
        pass
    if not fresh:
        raw, paths = [], ["/search", "/job-search", "/search-v2"]
        for q in JSEARCH_QUERIES:
            for path in list(paths):
                url = (f"https://jsearch.p.rapidapi.com{path}?" +
                       urllib.parse.urlencode({"query": q, "country": "us", "date_posted": "week"}))
                req = urllib.request.Request(url, headers={**UA, "X-RapidAPI-Key": key, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"})
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        data = json.loads(r.read().decode("utf-8")).get("data")
                    # v5 returns {"jobs": [...], "cursor": ...}; older versions return a plain list
                    raw += (data.get("jobs") or []) if isinstance(data, dict) else (data or [])
                    paths = [path]  # remember the address that works
                    break
                except urllib.error.HTTPError as e:
                    print(f"  JSearch {path} '{q}': HTTP {e.code}", file=sys.stderr)
                    if e.code not in (404, 405):
                        break
                except Exception as e:
                    print(f"  JSearch {path} '{q}': {e}", file=sys.stderr)
                    break
            time.sleep(1)
        if raw:
            cache = {"fetched_at": datetime.now(timezone.utc).isoformat(), "jobs": raw}
            JSEARCH.write_text(json.dumps(cache))
    out, seen_ids = [], set()
    for j in cache.get("jobs", []):
        emp = (j.get("employer_name") or "").strip()
        if not emp or emp.lower() in exclude or j.get("job_id") in seen_ids:
            continue
        seen_ids.add(j.get("job_id"))
        loc = ", ".join(x for x in [j.get("job_city"), j.get("job_state")] if x)
        lo, hi = j.get("job_min_salary"), j.get("job_max_salary")
        pub, link = best_apply(j)
        if not link:
            continue  # only posted on aggregator/repost sites
        out.append((emp, pub, {
            "id": f"js-{j.get('job_id')}",
            "title": j.get("job_title") or "",
            "url": link,
            "location": ("Remote" + (f" ({loc})" if loc else "")) if j.get("job_is_remote") else loc,
            "remote_flag": bool(j.get("job_is_remote")),
            "country": j.get("job_country") or "",
            "workplace": "remote" if j.get("job_is_remote") else "",
            "desc": j.get("job_description") or "",
            "pay_hint": f"${int(lo)//1000}K–${int(hi)//1000}K" if lo and hi and (j.get("job_salary_period") or "YEAR") == "YEAR" else "",
            "posted": j.get("job_posted_at_datetime_utc"),
        }))
    return out


FETCHERS = {"greenhouse": from_greenhouse, "lever": from_lever, "ashby": from_ashby,
            "smartrecruiters": from_smartrecruiters, "workday": from_workday}
ATS_LABEL = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby",
             "smartrecruiters": "SmartRecruiters", "workday": "Workday"}
GUESSABLE = ["greenhouse", "lever", "ashby", "smartrecruiters"]  # Workday needs its full board address


def fetch_company(c):
    """Try the listed ATS first, then the others. Returns (ats, jobs) or (None, None)."""
    order = [c["ats"]] if c.get("ats") in FETCHERS else []
    order += [a for a in GUESSABLE if a not in order]
    for ats in order:
        jobs = FETCHERS[ats](c["slug"])
        # An empty board on the listed ATS still counts as "found";
        # an empty board on a guessed ATS is ignored (keeps looking).
        if jobs is not None and (jobs or ats == c.get("ats")):
            return ats, jobs
    return None, None

# ---------------------------------------------------------------- filtering

EXCLUDE = re.compile(
    r"\b(sdr|bdr|sales development|business development rep|intern|internship|"
    r"engineer|engineering|developer|scientist|designer|recruit|"
    r"vice president|vp|chief|svp|evp|counsel|accountant|marketing|"
    r"solutions consultant|sales consultant|support)\b", re.I)

OPS = "Deal Desk / Enablement / Biz Ops"
CATEGORIES = [
    # (label, regex, base points); first match wins
    (OPS, r"deal desk|enablement|field productivity", 50),
    ("GTM Strategy & Ops", r"\b(gtm|go[- ]to[- ]market)\b.*\b(operations|ops|strategy|planning)\b|"
                           r"\b(sales|revenue|commercial|field) (strategy|planning)\b|"
                           r"(?<!post )(?<!post-)\b(sales|revenue|commercial) (operations|ops)\b|\brev ?ops\b", 50),
    (OPS, r"sales operations|sales ops|business operations|biz ?ops|strategy (&|and) operations|"
          r"commercial operations", 50),
    ("Partnerships / BD", r"partner|alliance|channel|business development|\bbd\b", 50),
    ("Founding / SMB AE", r"founding|\bsmb\b|small business|startup|emerging", 50),
    ("Mid-Market AE", r"mid[- ]?market|commercial", 50),
    ("Enterprise AE", r"enterprise|strategic|major accounts|named accounts|global accounts", 50),
]
AE = re.compile(r"account executive|\bae\b|sales executive|account director|"
                r"account manager|upsell|expansion|sales lead|sales representative|seller", re.I)


def categorize(title):
    t = title.lower()
    if EXCLUDE.search(t):
        return None, 0
    # Ops and partnerships roles don't need "account executive" in the title.
    for label, rx, pts in CATEGORIES[:4]:
        if re.search(rx, t):
            return label, pts
    if not AE.search(t):
        return None, 0
    for label, rx, pts in CATEGORIES[4:]:
        if re.search(rx, t):
            return label, pts
    if re.search(r"account manager|upsell|expansion", t):
        return "Account Manager / Expansion", 35
    return "Account Executive", 40


NYC = re.compile(r"new york|\bnyc\b|brooklyn|manhattan|jersey city|hoboken", re.I)
REMOTE = re.compile(r"remote|anywhere|distributed", re.I)
NON_US = re.compile(r"\b(uk|united kingdom|london|ireland|dublin|germany|berlin|munich|france|paris|"
                    r"netherlands|amsterdam|spain|madrid|barcelona|portugal|lisbon|poland|sweden|stockholm|"
                    r"emea|apac|latam|india|bangalore|singapore|japan|tokyo|australia|sydney|"
                    r"canada|toronto|vancouver|brazil|mexico|israel|tel aviv|europe)\b", re.I)
US = re.compile(r"\b(us|u\.s\.|usa|united states|north america|americas|east coast|eastern)\b", re.I)


def location_tag(job):
    loc = job["location"]
    if NYC.search(loc):
        return "NYC"
    remote = job["remote_flag"] or REMOTE.search(loc)
    if not remote:
        return None
    country = (job["country"] or "").lower()
    if country and country not in ("us", "usa", "united states", "united states of america"):
        return None
    if NON_US.search(loc) and not US.search(loc):
        return None
    return "Remote"


def days_old(iso):
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).days
    except Exception:
        return None


def score(cat_pts, tag, age):
    s = cat_pts
    s += 30 if tag == "NYC" else 20
    if age is not None:
        if age <= 7:
            s += 20
        elif age <= 30:
            s += 10
        elif age > STALE_DAYS:
            s -= 30
    return max(0, min(100, s))

# ---------------------------------------------------------------- office days & pay

NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
N = r"(\d|one|two|three|four|five)"
OFFICE_WORDS = re.compile(r"office|on[- ]?site|in[- ]person|hybrid|in the hq|at hq|headquarters|onsite", re.I)
DAYS_PATTERNS = [
    re.compile(N + r"\s*(?:\+|or more)?\s*(?:(?:-|–|to)\s*(\d|two|three|four|five))?\s*days?\s*(?:a|per|/|each|every)?\s*(?:week|wk)", re.I),
    re.compile(N + r"\s*(?:\+\s*)?(?:(?:-|–|to)\s*(\d|two|three|four|five))?\s*days?\s*(?:in|at|from)\s*(?:the|our)?\s*(?:office|hq|nyc|on[- ]?site)", re.I),
    re.compile(r"(?:in[- ]office|on[- ]?site|in[- ]person)\s*(?:at least|minimum of|for)?\s*" + N + r"\s*(?:\+\s*)?days?", re.I),
    re.compile(N + r"x\s*(?:a|per|/)?\s*week", re.I),
]
FULL_OFFICE = re.compile(r"(fully|100%|full[- ]time)\s*(in[- ]person|in[- ]office|on[- ]?site)|"
                         r"in[- ]office\s*(full[- ]time|every day|daily)|"
                         r"(five|5) days (a|per) week|monday (through|thru|to|-|–) friday", re.I)
REMOTE_FIRST = re.compile(r"remote[- ]first|fully remote|100% remote|work from anywhere|distributed[- ]first", re.I)
WEEKDAYS = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|mon|tues?|wed|thurs?|fri)s?\b", re.I)


def office_days(desc, workplace, tag):
    """Returns (days or None, label, evidence sentence)."""
    sentences = re.split(r"(?<=[.!?])\s+|\n", desc or "")
    for snt in sentences:
        if not OFFICE_WORDS.search(snt):
            continue
        for rx in DAYS_PATTERNS:
            m = rx.search(snt)
            if m:
                n = m.group(1).lower()
                n = NUM.get(n, int(n) if n.isdigit() else 0)
                hi = (m.group(2) or "").lower() if m.re.groups > 1 else ""
                hi = NUM.get(hi, int(hi) if hi.isdigit() else 0)
                if 1 <= n <= 5:
                    label = f"{n}–{hi} days" if n < hi <= 5 else f"{n} days"
                    return n, label, snt.strip()[:220]
        if FULL_OFFICE.search(snt):
            return 5, "5 days", snt.strip()[:220]
        days = {d.group(1).lower()[:3] for d in WEEKDAYS.finditer(snt)}
        if len(days) >= 2 and re.search(r"office|on[- ]?site|in[- ]person", snt, re.I):
            return len(days), f"{len(days)} days", snt.strip()[:220]
    for snt in sentences:
        if REMOTE_FIRST.search(snt):
            return 0, "Remote", snt.strip()[:220]
    if workplace in ("on-site", "onsite"):
        return None, "On-site (days not stated)", ""
    if workplace == "hybrid":
        return None, "Hybrid (days not stated)", ""
    if workplace == "remote" or tag == "Remote":
        return 0, "Remote", ""
    if re.search(r"\bhybrid\b", desc or "", re.I):
        return None, "Hybrid (days not stated)", ""
    return None, "Not stated", ""


PAY = re.compile(r"\$\s?(\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d)?\s?[kK])\s*(?:USD)?\s*(?:-|–|—|to)\s*\$?\s?(\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d)?\s?[kK])")


def money(x):
    x = x.replace(",", "").replace(" ", "").lower()
    return int(float(x[:-1]) * 1000) if x.endswith("k") else int(x)


def pay_range(desc, hint):
    if hint:
        return hint
    best = None
    for m in PAY.finditer(desc or ""):
        lo, hi = money(m.group(1)), money(m.group(2))
        if 30000 <= lo < hi <= 1500000 and (best is None or hi > best[1]):
            best = (lo, hi)  # widest/highest range is usually OTE
    return f"${best[0]//1000}K–${best[1]//1000}K" if best else ""

# ---------------------------------------------------------------- main

def load(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def add_postings(postings, company, jobs, source, status, seen, first_run):
    for j in jobs:
        cat, pts = categorize(j["title"])
        if not cat:
            continue
        tag = location_tag(j)
        if not tag:
            continue
        age = days_old(j["posted"])
        n_days, office_label, evidence = office_days(j["desc"], j["workplace"], tag)
        postings.append({
            "id": j["id"],
            "company": company,
            "status": status.get(company, ""),
            "title": j["title"].strip(),
            "url": j["url"],
            "category": cat,
            "location": j["location"],
            "tag": tag,
            "office_days": n_days,
            "office": office_label,
            "office_quote": evidence,
            "pay": pay_range(j["desc"], j["pay_hint"]),
            "posted": (j["posted"] or "")[:10],
            "age_days": age,
            "stale": age is not None and age > STALE_DAYS,
            "source": source,
            "score": score(pts, tag, age),
            "new": (not first_run) and j["id"] not in seen,
        })


def main():
    companies = load(COMPANIES, {}).get("companies", [])
    status = {k: v for k, v in load(STATUS, {}).items() if not k.startswith("_")}
    seen = set(load(SEEN, []))
    first_run = not seen

    postings, coverage, missing = [], [], []
    for c in companies:
        ats, jobs = fetch_company(c)
        if ats is None:
            missing.append(c["name"])
            print(f"  not found: {c['name']} ({c['slug']})", file=sys.stderr)
            continue
        coverage.append({"company": c["name"], "ats": ATS_LABEL[ats], "slug": c["slug"], "open_roles": len(jobs)})
        add_postings(postings, c["name"], jobs, ATS_LABEL[ats], status, seen, first_run)
        time.sleep(0.2)  # be polite to the job boards

    cfg = load(COMPANIES, {})
    exclude = {n.lower() for n in cfg.get("exclude_companies", [])} | {c["name"].lower() for c in companies}
    web = from_jsearch(exclude)
    for emp, pub, j in web:
        add_postings(postings, emp, [j], f"Web · {pub}", status, seen, first_run)
    if web:
        print(f"  web search: {len(web)} postings from other companies")

    postings.sort(key=lambda p: (-p["score"], p["age_days"] if p["age_days"] is not None else 9999))
    out = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "postings": postings,
        "coverage": sorted(coverage, key=lambda x: x["company"].lower()),
        "missing": sorted(missing, key=str.lower),
    }
    DATA.write_text(json.dumps(out, indent=1))
    SEEN.write_text(json.dumps(sorted(seen | {p["id"] for p in postings})))
    print(f"{len(postings)} matching roles across {len(coverage)} boards; "
          f"{sum(p['new'] for p in postings)} new; {len(missing)} companies not found")


if __name__ == "__main__":
    main()
