"""Chew: what the studio's Chew portal read from a screenshot, triaged into Search.

  POST /api/chew/match     {rows: [{title, company}]}       what's already here, per row
  POST /api/chew/website   {name}                           a company's primary website (discovery)
  POST /api/chew/company   {name, website}                  add it to Landscape (name + website only)
  POST /api/chew/position  {title, company, website, ...}   add it to Survey as a lead to verify
  GET  /api/chew/leads                                      Survey's "To verify" list
  POST /api/chew/leads/{id}/verify   {url}                  found on the careers site: a Saved application
  POST /api/chew/leads/{id}/dismiss                         not listed there
  POST /api/chew/leads/{id}/remove                          off the list, not wanted (× in Survey)
  POST /api/chew/leads/{id}/reopen                          undo either
  POST /api/chew/orgs      {orgs: [{name, domain}]}         people seen in mail: their Landscape
                                                            company and its open applications

A lead is a position seen somewhere else (a LinkedIn screenshot) and not yet found on
the company's own careers site. It isn't a Job: the scraper closes and prunes Jobs by
what each board lists, and a lead has no posting address yet. Verifying makes it one.
"""
import re
from urllib.parse import urlparse
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import SessionLocal, get_db
from discover import company_key
from models import Company, Job, Lead, PipelineJob
from api.pipeline import saved_from_job
from posting import fetch_posting_text
from api.discovery import cached, run_many

router = APIRouter(prefix="/api/chew", tags=["chew"])


def _title_key(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def _company(db: Session, name: str) -> Optional[Company]:
    """The company by name: exact first, then the normalised key discovery uses."""
    name = (name or "").strip()
    if not name:
        return None
    hit = db.query(Company).filter(Company.name == name).first()
    if hit:
        return hit
    k = company_key(name)
    if not k:
        return None
    for c in db.query(Company).all():
        if company_key(c.name) == k:
            return c
    return None


def _posted(text: Optional[str], seen: datetime) -> Optional[datetime]:
    """'6 hours ago', '30 minutes ago', '6 days ago', '2 weeks ago' → when, roughly."""
    m = re.search(r"(\d+)\s*(minute|hour|day|week|month)s?\s+ago", (text or "").lower())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    return seen - {"minute": timedelta(minutes=n), "hour": timedelta(hours=n), "day": timedelta(days=n),
                   "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[unit]


def _where(db: Session, company: Optional[Company], title: str) -> Optional[str]:
    """Is this position already somewhere in Search? pipeline, survey (a posting) or lead."""
    if not company:
        return None
    k = _title_key(title)
    if any(_title_key(p.title) == k for p in db.query(PipelineJob).filter(PipelineJob.company_id == company.id).all()):
        return "pipeline"
    if any(_title_key(j.title) == k for j in db.query(Job).filter(Job.company_id == company.id, Job.is_active == True).all()):
        return "survey"
    if any(_title_key(l.title) == k for l in db.query(Lead).filter(Lead.company_id == company.id, Lead.state == "open").all()):
        return "lead"
    return None


def _company_out(c: Company) -> dict:
    return {"id": c.id, "name": c.name, "website": c.website, "career_url": c.career_url or None}


class Row(BaseModel):
    title: str = ""
    company: str = ""


class Rows(BaseModel):
    rows: List[Row]


@router.post("/match")
def match(body: Rows, db: Session = Depends(get_db)):
    out = []
    for r in body.rows:
        c = _company(db, r.company)
        hint = None if c else cached(db, r.company) if company_key(r.company) else None
        out.append({
            "company": _company_out(c) if c else None,
            # Not in Landscape yet: the website discovery already knows, if it does.
            "website": (c.website if c else (hint or {}).get("website")),
            "position": _where(db, c, r.title) if r.title else None,
        })
    return {"rows": out}


class Name(BaseModel):
    name: str


@router.post("/website")
def website(body: Name, db: Session = Depends(get_db)):
    c = _company(db, body.name)
    if c and c.website:
        return {"website": c.website}
    res = run_many(db, [body.name], limit=1)
    hit = res.get(company_key(body.name)) or {}
    return {"website": hit.get("website")}


class CompanyIn(BaseModel):
    name: str
    website: Optional[str] = None


def _ensure_company(db: Session, name: str, website: Optional[str]) -> (Company, bool):
    name = (name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="A company needs a name.")
    c = _company(db, name)
    site = (website or "").strip() or None
    if site and not re.match(r"^https?://", site):
        site = "https://" + site
    if c:
        if site and not c.website:
            c.website = site
        if not c.is_active:
            c.is_active = True       # deleted in Landscape once; added again on purpose
        return c, False
    c = Company(name=name, career_url="", website=site, url_status=None, url_source=None)
    db.add(c)
    db.flush()
    return c, True


@router.post("/company")
def add_company(body: CompanyIn, db: Session = Depends(get_db)):
    c, created = _ensure_company(db, body.name, body.website)
    db.commit()
    return {"company": _company_out(c), "created": created}


class PositionIn(BaseModel):
    title: str
    company: str
    website: Optional[str] = None
    location: Optional[str] = None
    salary: Optional[str] = None
    posted: Optional[str] = None     # as the screenshot said it: "6 hours ago"
    source: str = "screenshot"


@router.post("/position")
def add_position(body: PositionIn, db: Session = Depends(get_db)):
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="A position needs a title.")
    c, created = _ensure_company(db, body.company, body.website)
    where = _where(db, c, title)
    if where:
        db.commit()
        return {"lead": None, "already": where, "company": _company_out(c), "company_created": created}
    now = datetime.utcnow()
    lead = Lead(company_id=c.id, title=title, location=(body.location or "").strip() or None,
                salary=(body.salary or "").strip() or None, posted_text=(body.posted or "").strip() or None,
                posted_date=_posted(body.posted, now), source=body.source, state="open", created_at=now)
    db.add(lead)
    db.commit()
    return {"lead": {"id": lead.id}, "already": None, "company": _company_out(c), "company_created": created}


@router.get("/leads")
def leads(db: Session = Depends(get_db)):
    names = {c.id: c for c in db.query(Company).all()}
    out = []
    for l in db.query(Lead).filter(Lead.state == "open").order_by(Lead.created_at.desc(), Lead.id.desc()).all():
        c = names.get(l.company_id)
        out.append({"id": l.id, "title": l.title, "company": c.name if c else "Unknown",
                    "company_id": l.company_id, "website": c.website if c else None,
                    "career_url": (c.career_url or None) if c else None,
                    "location": l.location, "salary": l.salary, "posted": l.posted_text,
                    "source": l.source, "added": l.created_at.isoformat() if l.created_at else None})
    return out


class VerifyIn(BaseModel):
    url: str


def _describe(job_id: int, pipeline_job_id: int, url: str):
    """Read the posting once, for both the posting and its application."""
    text, state = fetch_posting_text(url)
    db = SessionLocal()
    try:
        j = db.query(Job).filter(Job.id == job_id).first()
        if j and text and not j.description:
            j.description = text
        pj = db.query(PipelineJob).filter(PipelineJob.id == pipeline_job_id).first()
        if pj and pj.posting_state == "fetching":
            pj.posting_text, pj.posting_state = text, state
        db.commit()
    finally:
        db.close()


@router.post("/leads/{lead_id}/verify")
def verify(lead_id: int, body: VerifyIn, background: BackgroundTasks, db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.state == "open").first()
    if not lead:
        raise HTTPException(status_code=404, detail="That lead isn't open.")
    url = (body.url or "").strip()
    if not re.match(r"^https?://\S+$", url):
        raise HTTPException(status_code=400, detail="Paste the posting's full address (https://…).")
    now = datetime.utcnow()
    job = db.query(Job).filter(Job.url == url).first()
    if job:
        job.is_active = True
        job.fetched_at = now
    else:
        job = Job(company_id=lead.company_id, title=lead.title, location=lead.location, salary_range=lead.salary,
                  url=url, posted_date=lead.posted_date or now, fetched_at=now, is_active=True)
        job.location_type = job.infer_location_type()
        db.add(job)
    db.flush()
    lead.state, lead.job_id, lead.resolved_at = "verified", job.id, now
    # It survived: straight to Saved in Applications, unless it's already in the Pipeline.
    pj = db.query(PipelineJob).filter((PipelineJob.job_id == job.id) | (PipelineJob.url == url)).first()
    already = pj is not None
    if not pj:
        pj = saved_from_job(job)
        db.add(pj)
    db.commit()
    if not job.description or pj.posting_state == "fetching":
        background.add_task(_describe, job.id, pj.id, url)
    return {"job_id": job.id, "pipeline_id": pj.id, "status": pj.status, "already": already}


@router.post("/leads/{lead_id}/remove")
def remove(lead_id: int, db: Session = Depends(get_db)):
    """Off the list, no verdict: not wanted. Kept as a row; reopen brings it back."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.state == "open").first()
    if not lead:
        raise HTTPException(status_code=404, detail="That lead isn't open.")
    lead.state, lead.resolved_at = "removed", datetime.utcnow()
    db.commit()
    return {"ok": True}


@router.post("/leads/{lead_id}/reopen")
def reopen(lead_id: int, db: Session = Depends(get_db)):
    """Undo a remove (or a Not listed): back on the list."""
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.state.in_(["removed", "not_listed"])).first()
    if not lead:
        raise HTTPException(status_code=404, detail="Nothing to bring back.")
    lead.state, lead.resolved_at = "open", None
    db.commit()
    return {"ok": True}


@router.post("/leads/{lead_id}/dismiss")
def dismiss(lead_id: int, db: Session = Depends(get_db)):
    lead = db.query(Lead).filter(Lead.id == lead_id, Lead.state == "open").first()
    if not lead:
        raise HTTPException(status_code=404, detail="That lead isn't open.")
    lead.state, lead.resolved_at = "not_listed", datetime.utcnow()
    db.commit()
    return {"ok": True}


# ── People seen in mail (Connections, through the studio's Chew) ──────────────
# Personal mail says nothing about where someone works.
FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
             "yahoo.com", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
             "protonmail.com", "gmx.com", "comcast.net", "hey.com", "fastmail.com"}
# A careers site on an applicant-tracking host isn't the company's own domain.
ATS_HOSTS = ("myworkdayjobs.com", "myworkdaysite.com", "greenhouse.io", "lever.co", "ashbyhq.com",
             "icims.com", "smartrecruiters.com", "jobvite.com", "workable.com", "bamboohr.com",
             "recruitee.com", "taleo.net", "successfactors.com", "oraclecloud.com", "rippling.com",
             "paylocity.com", "ultipro.com", "dayforcehcm.com", "applytojob.com", "breezy.hr")


def _domain(host: str) -> str:
    """mail.acme.co.uk → acme.co.uk; careers.acme.com → acme.com (good enough for matching)."""
    host = (host or "").lower().strip().strip(".").split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "ac", "gov"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _host(url: Optional[str]) -> str:
    if not url:
        return ""
    return urlparse(url if "://" in url else "https://" + url).hostname or ""


class Org(BaseModel):
    name: str = ""
    domain: str = ""


class Orgs(BaseModel):
    orgs: List[Org]


@router.post("/orgs")
def orgs(body: Orgs, db: Session = Depends(get_db)):
    """Where each person seen in mail works, among Landscape's companies: by their email
    domain first (against each company's website and its own careers domain), then by
    the organization name. With the company's applications still in the Pipeline."""
    by_domain = {}
    for c in db.query(Company).all():
        for u in (c.website, c.career_url):
            h = _host(u)
            if h and not any(h == a or h.endswith("." + a) for a in ATS_HOSTS):
                by_domain.setdefault(_domain(h), c)
    out = []
    for o in body.orgs:
        d = _domain(o.domain) if o.domain else ""
        c = by_domain.get(d) if d and d not in FREE_MAIL else None
        if not c and o.name:
            c = _company(db, o.name)
        apps = [] if not c else [
            {"id": p.id, "title": p.title, "status": p.status}
            for p in db.query(PipelineJob).filter(PipelineJob.company_id == c.id).all()
            if p.status != "rejected"
        ]
        out.append({"company": _company_out(c) if c else None, "applications": apps})
    return {"orgs": out}
