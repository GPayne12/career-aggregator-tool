"""Read one job posting from its URL alone: title, company, location, salary
and the full description. Used by POST /api/pipeline/drop (the phone's
`job drop <url>`), which turns a shared link into a Pipeline application.

Order of attempts, most reliable first:
  1. The applicant tracking system's own public API, when the URL names one
     (Greenhouse, Lever, Ashby, Workday, SmartRecruiters). Structured, no guessing.
  2. The page's schema.org JobPosting JSON-LD, which most careers sites embed
     for search engines.
  3. The page's Open Graph / <title> tags, for the title and company only;
     the description then comes from posting.fetch_posting_text (which can
     render JavaScript pages in a headless browser).
"""
import html as htmllib
import json
import logging
import re
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse

import requests
from bs4 import BeautifulSoup

from posting import _clean, fetch_posting_text
from scraper import HEADERS

logger = logging.getLogger(__name__)
TIMEOUT = 15


def _text(html: Optional[str]) -> Optional[str]:
    if not html:
        return None
    text = _clean(BeautifulSoup(htmllib.unescape(html), "html.parser").get_text("\n"))
    return text or None


def _pretty(slug: str) -> str:
    """'grow-therapy' -> 'Grow Therapy' (a fallback name when the ATS gives none)."""
    return " ".join(w.capitalize() for w in re.split(r"[-_\s]+", slug) if w)


def _get_json(url: str):
    r = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


# --- 1. ATS APIs ------------------------------------------------------------

def _greenhouse(u, q, hints=()) -> Optional[Dict]:
    host = u.hostname or ""
    parts = [p for p in u.path.split("/") if p]
    job_id = (q.get("gh_jid") or [None])[0]
    slug = None
    if host.endswith("greenhouse.io"):
        # boards.greenhouse.io/<slug>/jobs/<id>, job-boards.greenhouse.io/<slug>/jobs/<id>,
        # or the embed form ...?for=<slug>&token=<id>
        if len(parts) >= 3 and parts[1] == "jobs":
            slug, job_id = parts[0], job_id or parts[2]
        slug = slug or (q.get("for") or [None])[0]
        job_id = job_id or (q.get("token") or [None])[0]
    if not (job_id and job_id.isdigit()):
        return None
    # A company's own domain hides which Greenhouse board it uses: try the board
    # the URL names, then the ones Search already knows for this company, then
    # the domain's own name ("careers.airbnb.com" -> "airbnb").
    core = re.sub(r"^(www|careers|jobs)\.", "", host).split(".")[0]
    tries = [slug, (q.get("board") or [None])[0], *hints, core, core.replace("-", "")]
    j = None
    for slug in dict.fromkeys(t for t in tries if t):
        try:
            j = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?pay_transparency=true")
            break
        except requests.RequestException:
            continue
    if not j:
        return None
    pay = None
    for p in j.get("pay_input_ranges") or []:
        lo, hi = p.get("min_cents"), p.get("max_cents")
        if lo and hi:
            pay = f"${lo // 100:,}–${hi // 100:,} {p.get('currency_type') or ''}".strip()
            break
    return {
        "title": j.get("title"),
        "company": j.get("company_name") or _pretty(slug),
        "location": (j.get("location") or {}).get("name"),
        "salary": pay,
        "description": _text(j.get("content")),
        "source": "greenhouse",
        "ats_slug": slug,
    }


def _lever(u, q) -> Optional[Dict]:
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2:
        return None
    slug, job_id = parts[0], parts[1]
    j = _get_json(f"https://api.lever.co/v0/postings/{slug}/{job_id}")
    sections = [j.get("descriptionPlain") or ""]
    for lst in j.get("lists") or []:
        sections.append((lst.get("text") or "") + "\n" + (_text(lst.get("content")) or ""))
    sections.append(j.get("additionalPlain") or "")
    pay = j.get("salaryRange") or {}
    salary = None
    if pay.get("min") and pay.get("max"):
        salary = f"${pay['min']:,}–${pay['max']:,} {pay.get('currency') or ''}".strip()
    return {
        "title": j.get("text"),
        "company": _pretty(slug),
        "location": (j.get("categories") or {}).get("location"),
        "salary": salary,
        "description": _clean("\n\n".join(s for s in sections if s.strip())) or None,
        "source": "lever",
        "ats_slug": slug,
    }


def _ashby(u, q) -> Optional[Dict]:
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2:
        return None
    slug, job_id = parts[0], parts[1]
    j = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
    for job in j.get("jobs") or []:
        if job.get("id") == job_id or (job.get("jobUrl") or "").rstrip("/").endswith(job_id):
            comp = job.get("compensation") or {}
            return {
                "title": job.get("title"),
                "company": _pretty(slug),
                "location": job.get("location"),
                "salary": comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary"),
                "description": _clean(job.get("descriptionPlain") or "") or _text(job.get("descriptionHtml")),
                "source": "ashby",
                "ats_slug": slug,
            }
    return None


def _workday(u, q) -> Optional[Dict]:
    # <tenant>.wdN.myworkdayjobs.com/[en-US/]<site>/job/<location>/<title_id>
    tenant = (u.hostname or "").split(".")[0]
    parts = [p for p in u.path.split("/") if p and not re.fullmatch(r"[a-z]{2}(-[A-Za-z]{2})?", p)]
    if "job" not in parts or parts.index("job") == 0:
        return None
    i = parts.index("job")
    site, rest = parts[i - 1], "/".join(parts[i:])
    j = requests.get(f"https://{u.hostname}/wday/cxs/{tenant}/{site}/{rest}",
                     headers={**HEADERS, "Accept": "application/json"}, timeout=TIMEOUT)
    j.raise_for_status()
    j = j.json()
    info = j.get("jobPostingInfo") or {}
    org = (j.get("hiringOrganization") or {}).get("name")
    return {
        "title": info.get("title"),
        "company": org or _pretty(tenant),
        "location": ", ".join(x for x in (info.get("location"), info.get("remoteType")) if x) or None,
        "salary": None,
        "description": _text(info.get("jobDescription")),
        "source": "workday",
        "ats_slug": tenant,
    }


def _smartrecruiters(u, q) -> Optional[Dict]:
    # jobs.smartrecruiters.com/<Company>/<id>[-slug]
    parts = [p for p in u.path.split("/") if p]
    if len(parts) < 2 or not re.match(r"\d+", parts[1]):
        return None
    slug, job_id = parts[0], re.match(r"\d+", parts[1]).group(0)
    j = _get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job_id}")
    sections = ((j.get("jobAd") or {}).get("sections") or {})
    body = [f"{v.get('title') or ''}\n{_text(v.get('text')) or ''}" for v in sections.values() if isinstance(v, dict)]
    pay = j.get("compensation") or {}
    salary = None
    if pay.get("min") and pay.get("max"):
        salary = f"${pay['min']:,}–${pay['max']:,} {pay.get('currency') or ''}".strip()
    return {
        "title": j.get("name"),
        "company": (j.get("company") or {}).get("name") or _pretty(slug),
        "location": (j.get("location") or {}).get("fullLocation"),
        "salary": salary,
        "description": _clean("\n\n".join(b for b in body if b.strip())) or None,
        "source": "smartrecruiters",
        "ats_slug": slug,
    }


def _ats(url: str, hints=()) -> Optional[Dict]:
    u = urlparse(url)
    q = parse_qs(u.query)
    host = u.hostname or ""
    if "lever.co" in host:
        reader = _lever
    elif "ashbyhq.com" in host:
        reader = _ashby
    elif "myworkdayjobs.com" in host:
        reader = _workday
    elif "smartrecruiters.com" in host:
        reader = _smartrecruiters
    elif "greenhouse.io" in host or "gh_jid" in q:
        reader = _greenhouse
    else:
        return None
    try:
        return reader(u, q, hints) if reader is _greenhouse else reader(u, q)
    except (requests.RequestException, ValueError, KeyError) as e:
        logger.info("ATS read failed for %s: %s", url, e)
        return None


# --- 2 & 3. The page itself -------------------------------------------------

def _place(loc) -> Optional[str]:
    if isinstance(loc, list):
        names = [p for p in (_place(x) for x in loc) if p]
        return "; ".join(dict.fromkeys(names)) or None
    if not isinstance(loc, dict):
        return loc if isinstance(loc, str) else None
    a = loc.get("address") or {}
    if isinstance(a, str):
        return a
    bits = [a.get("addressLocality"), a.get("addressRegion"), a.get("addressCountry")]
    bits = [b.get("name") if isinstance(b, dict) else b for b in bits]
    return ", ".join(b for b in bits if b) or None


def _salary(pay) -> Optional[str]:
    if not isinstance(pay, dict):
        return None
    v = pay.get("value") or {}
    if not isinstance(v, dict):
        return None
    lo, hi = v.get("minValue"), v.get("maxValue")
    unit = (v.get("unitText") or "").lower()
    cur = pay.get("currency") or ""
    fmt = lambda n: f"${n:,.0f}" if isinstance(n, (int, float)) else str(n)  # noqa: E731
    if lo and hi:
        s = f"{fmt(lo)}–{fmt(hi)}"
    elif lo or hi or v.get("value"):
        s = fmt(lo or hi or v.get("value"))
    else:
        return None
    return " ".join(x for x in (s, cur, f"/ {unit}" if unit else "") if x)


def _jsonld(soup) -> Optional[Dict]:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = item.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                org = item.get("hiringOrganization")
                remote = item.get("jobLocationType") == "TELECOMMUTE"
                place = _place(item.get("jobLocation"))
                return {
                    "title": htmllib.unescape(item.get("title") or "") or None,
                    "company": org.get("name") if isinstance(org, dict) else org if isinstance(org, str) else None,
                    "location": ("Remote" + (f" ({place})" if place else "")) if remote else place,
                    "salary": _salary(item.get("baseSalary")),
                    "description": _text(item.get("description")),
                    "source": "jsonld",
                }
    return None


# Separators careers sites put between a title and the company in <title>.
# "|", "at" and "@" are safe to split on; a dash only when one side is the company,
# since dashes are common inside job titles ("Director - Demand Generation").
_SAFE = re.compile(r"\s+(?:\||at|@)\s+")
_DASH = re.compile(r"\s+[–—-]\s+")


# "... - Careers", "... Job", "Careers at Airbnb", "Esri Career Opportunity"
_CLUTTER_T = re.compile(r"(\s*[|–—-]\s*)?\b(careers?|jobs?|job opening|job application)\s*$", re.I)
_CLUTTER_C = re.compile(r"^(careers|jobs) at\s+|\s+(careers?|jobs|career opportunit(y|ies))$", re.I)


def _host_company(url: str) -> Optional[str]:
    host = (urlparse(url).hostname or "").split(".")
    core = [h for h in host if h not in ("www", "careers", "jobs", "apply", "com", "org", "io", "co", "net")]
    return _pretty(core[0]) if core else None


def _meta(soup, url: str) -> Dict:
    def m(prop):
        t = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        return (t.get("content") or "").strip() if t else ""
    og = m("og:title")
    title = og or (soup.title.string.strip() if soup.title and soup.title.string else "")
    company = m("og:site_name") or None
    guess = company or _host_company(url)
    norm = lambda x: re.sub(r"[^a-z0-9]", "", (x or "").lower())  # noqa: E731

    def drop_company(bits):
        keep = [b for b in bits if norm(b) != norm(guess)]
        return keep, len(keep) < len(bits)

    bits = [b.strip() for b in _SAFE.split(title) if b.strip()]
    if len(bits) >= 2:
        keep, hit = drop_company(bits)
        if hit:
            title = " | ".join(keep)
        else:
            title, company = bits[0], company or bits[-1]
    bits = [b.strip() for b in _DASH.split(title) if b.strip()]
    if len(bits) >= 2:
        keep, hit = drop_company(bits)
        if hit:
            title = " - ".join(keep)
    title = _CLUTTER_T.sub("", title).strip()
    company = _CLUTTER_C.sub("", company or guess or "").strip() or None
    return {"title": title or None, "company": company, "location": None,
            "salary": None, "description": None, "source": "page"}


def read_posting(url: str, hints=()) -> Dict:
    """Everything we can learn from the URL. Keys: title, company, location,
    salary, description, source, ats_slug (any may be None). Never raises.
    hints: Greenhouse board names worth trying for a company's own domain."""
    found = _ats(url, hints)
    # A complete ATS answer needs no page read, unless it lacks a salary the
    # page's own JSON-LD often carries (Stripe publishes pay there, not in Greenhouse).
    if found and found.get("title") and found.get("description") and found.get("salary"):
        return _tidy(found)
    page = None
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=True)
        if resp.ok:
            soup = BeautifulSoup(resp.text, "html.parser")
            page = _jsonld(soup) or _meta(soup, resp.url)
    except requests.RequestException as e:
        logger.info("page read failed for %s: %s", url, e)
    # Merge: the ATS answer wins field by field, the page fills the gaps.
    out = {"title": None, "company": None, "location": None, "salary": None,
           "description": None, "source": None, "ats_slug": None}
    for src in (page, found):
        if src:
            out.update({k: v for k, v in src.items() if v})
    if not out["description"]:
        text, state = fetch_posting_text(url)  # renders JavaScript pages if needed
        if state == "ready":
            out["description"] = text
    return _tidy(out)


def _tidy(out: Dict) -> Dict:
    for k in ("title", "company", "location", "salary"):
        if out.get(k):
            out[k] = re.sub(r"\s+", " ", str(out[k])).strip()[:500] or None
    return out
