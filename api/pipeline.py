from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy import and_
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
import json
import re
from urllib.parse import urlparse
from database import SessionLocal, get_db
from posting import fetch_posting_text
from drop import read_posting
from models import PipelineJob, Job, Company, Digest
from digest_store import LIVE_STATUSES, PIPELINE_SOURCE, phase_out, phased_out_count

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])

# Everything before applying is saved; how far Render's preparation has got is
# the checklist (the arc on Pipeline's dots), not a stage.
# rejected ("Phased out") is a move, never a stored stage: phasing out digests the
# application (digest_store.phase_out) and it leaves the Pipeline. Undo is the digest's undo.
STATUSES = list(LIVE_STATUSES) + ["rejected"]
MAX_WORK_BYTES = 2_000_000


class PipelineJobResponse(BaseModel):
    id: int
    job_id: Optional[int]
    company: str
    title: str
    location: Optional[str]
    salary: Optional[str]
    url: str
    status: str
    saved_date: str
    applied_date: Optional[str]
    notes: Optional[str]
    posting_text: Optional[str] = None
    posting_state: Optional[str] = None
    company_id: Optional[int] = None
    stage_changed_date: Optional[str] = None
    # When the posting went up (from the source job), and when we first found it:
    # the earlier of the job's fetched_at and the day it was saved here (the
    # scheduler refreshes fetched_at on every re-scrape, so alone it means last seen).
    posted_date: Optional[str] = None
    found_date: Optional[str] = None
    # Progress on the application, for list views (the work itself is on the item).
    has_suggestions: bool = False
    has_letter: bool = False
    checklist: Optional[dict] = None
    # Set when this move phased the application out: the digest it became (DELETE
    # /api/digests/{digest_id} puts it back).
    digest_id: Optional[int] = None


class PipelineSaveRequest(BaseModel):
    job_id: int


class PipelineUpdateRequest(BaseModel):
    status: str
    notes: Optional[str] = None


class PipelineAddRequest(BaseModel):
    title: str
    company: str
    url: str
    status: str = "saved"
    salary: Optional[str] = None
    notes: Optional[str] = None
    posting_text: Optional[str] = None
    # For history imports (e.g. past LinkedIn applications): the real dates, and
    # no posting fetch (the page is gone or behind a login).
    applied_date: Optional[str] = None
    saved_date: Optional[str] = None
    fetch_posting: bool = True


class PostingRequest(BaseModel):
    posting_text: str


class PipelineItemResponse(PipelineJobResponse):
    work: Optional[dict] = None


class WorkRequest(BaseModel):
    work: dict


class ChecklistRequest(BaseModel):
    checklist: dict


class PipelineResponse(BaseModel):
    saved: List[PipelineJobResponse]
    applied: List[PipelineJobResponse]
    rejected: List[PipelineJobResponse]
    interviewing: List[PipelineJobResponse]
    offer: List[PipelineJobResponse]


def get_pipeline_job_response(pipeline_job: PipelineJob, db: Session) -> PipelineJobResponse:
    """Convert PipelineJob to response format"""
    company = db.query(Company).filter(Company.id == pipeline_job.company_id).first()
    job = db.query(Job).filter(Job.id == pipeline_job.job_id).first() if pipeline_job.job_id else None
    found = min((d for d in (job.fetched_at if job else None, pipeline_job.saved_date) if d), default=None)
    return PipelineJobResponse(
        id=pipeline_job.id,
        job_id=pipeline_job.job_id,
        company=company.name if company else "Unknown",
        title=pipeline_job.title,
        location=pipeline_job.location,
        salary=pipeline_job.salary_range,
        url=pipeline_job.url,
        status=pipeline_job.status,
        saved_date=pipeline_job.saved_date.isoformat() if pipeline_job.saved_date else None,
        applied_date=pipeline_job.applied_date.isoformat() if pipeline_job.applied_date else None,
        notes=pipeline_job.notes,
        posting_text=pipeline_job.posting_text,
        posting_state=pipeline_job.posting_state,
        company_id=pipeline_job.company_id,
        stage_changed_date=pipeline_job.stage_changed_date.isoformat() if pipeline_job.stage_changed_date else None,
        posted_date=job.posted_date.isoformat() if job and job.posted_date else None,
        found_date=found.isoformat() if found else None,
        **_progress(pipeline_job),
    )


def _progress(pj: PipelineJob) -> dict:
    try:
        work = json.loads(pj.work_json) if pj.work_json else {}
    except ValueError:
        work = {}
    try:
        checklist = json.loads(pj.checklist_json) if pj.checklist_json else None
    except ValueError:
        checklist = None
    return {
        # Render stores {jobDesc, result: {suggestions: [...]}} per job.
        # Signaling has read this posting (even when nothing was left to suggest).
        "has_suggestions": bool((work.get("suggestions") or {}).get("result")),
        "has_letter": bool((work.get("draft") or {}).get("doc")),
        "checklist": checklist,
    }


def _fetch_posting_into(pipeline_job_id: int, url: str):
    """Background task: fetch the posting and store it on the pipeline entry."""
    text, state = fetch_posting_text(url)
    db = SessionLocal()
    try:
        pj = db.query(PipelineJob).filter(PipelineJob.id == pipeline_job_id).first()
        if pj and pj.posting_state == "fetching":
            pj.posting_text = text
            pj.posting_state = state
            db.commit()
    finally:
        db.close()


@router.post("/add", status_code=201)
def add_pipeline_job_manual(request: PipelineAddRequest, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Manually add a job to the pipeline without a search result."""
    if request.status not in LIVE_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {request.status}")

    # Find or create the company record
    company = db.query(Company).filter(Company.name == request.company).first()
    if not company:
        company = Company(name=request.company, career_url="")
        db.add(company)
        db.flush()

    pipeline_job = PipelineJob(
        job_id=None,
        company_id=company.id,
        title=request.title,
        location=None,
        salary_range=request.salary,
        url=request.url,
        status=request.status,
        notes=request.notes,
        posting_text=(request.posting_text or "").strip() or None,
        posting_state="manual" if (request.posting_text or "").strip() else ("fetching" if request.url and request.fetch_posting else None),
    )
    for field in ("applied_date", "saved_date"):
        value = getattr(request, field)
        if value:
            try:
                setattr(pipeline_job, field, datetime.fromisoformat(value[:19]))
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Bad {field}: {value}")
    if request.status == "applied" and not pipeline_job.applied_date:
        pipeline_job.applied_date = datetime.utcnow()
    # A history import (a past application) last moved when it was sent, not today.
    if request.applied_date and pipeline_job.applied_date:
        pipeline_job.stage_changed_date = pipeline_job.applied_date
    db.add(pipeline_job)
    db.commit()
    db.refresh(pipeline_job)
    if pipeline_job.posting_state == "fetching":
        background.add_task(_fetch_posting_into, pipeline_job.id, request.url)
    return get_pipeline_job_response(pipeline_job, db)


class PipelineDropRequest(BaseModel):
    url: str
    via: Optional[str] = None  # where it came from, e.g. "phone"


_SUFFIX = re.compile(r"\b(inc|llc|ltd|limited|corp|corporation|co|company|technologies|group|the|plc|gmbh)\b")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _SUFFIX.sub("", (name or "").lower()))


def _ats_key(url: str) -> Optional[str]:
    """'greenhouse.io/figma', 'jj.wd5.myworkdayjobs.com' ...: what identifies a
    company's job board, so a posting finds the company Search already tracks."""
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    first = next((p for p in u.path.lower().split("/") if p), "")
    if "myworkdayjobs.com" in host:
        return host.split(".")[0] + ".myworkdayjobs"
    for board in ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com"):
        if host.endswith(board) and first:
            return f"{board}/{first}"
    return None


def _find_company(db: Session, url: str, name: Optional[str]) -> Optional[Company]:
    key = _ats_key(url)
    companies = db.query(Company).all()
    if key:
        for c in companies:
            if _ats_key(c.career_url) == key:
                return c
    want = _norm(name)
    if want:
        for c in companies:
            if _norm(c.name) == want:
                return c
    host = (urlparse(url).hostname or "").lower().removeprefix("www.").removeprefix("careers.")
    if host:
        for c in companies:
            for u in (c.website, c.career_url):
                h = (urlparse(u or "").hostname or "").lower().removeprefix("www.").removeprefix("careers.")
                if h and h == host:
                    return c
    return None


def _greenhouse_hints(db: Session, url: str) -> List[str]:
    """Greenhouse boards of companies on the same domain (Stripe's own page -> 'stripe')."""
    host = (urlparse(url).hostname or "").lower()
    out = []
    for c in db.query(Company).filter(Company.career_url.like("%greenhouse.io%")).all():
        site = (urlparse(c.website or "").hostname or "").lower()
        if site and (host.endswith(site.removeprefix("www.")) or site.endswith(host)):
            key = _ats_key(c.career_url)
            if key:
                out.append(key.split("/", 1)[1])
    return out


@router.post("/drop", status_code=201)
def drop_posting(request: PipelineDropRequest, db: Session = Depends(get_db)):
    """A posting's URL, alone, becomes an application: read the title, company,
    location, salary and full description from the page (drop.read_posting), file it
    under the company Search already tracks (or a new one), and save it to the
    Pipeline. The same URL twice returns the existing entry rather than a copy."""
    url = (request.url or "").strip()
    if not re.match(r"https?://", url):
        raise HTTPException(status_code=400, detail="Not a URL")

    existing = db.query(PipelineJob).filter(PipelineJob.url == url).first()
    if existing:
        return {**get_pipeline_job_response(existing, db).dict(), "existing": True}

    found = read_posting(url, hints=_greenhouse_hints(db, url))
    company = _find_company(db, url, found.get("company"))
    if not company:
        name = found.get("company") or (urlparse(url).hostname or "Unknown").removeprefix("www.")
        company = Company(name=name, career_url="")
        db.add(company)
        db.flush()

    scraped = db.query(Job).filter(Job.url == url).first()
    text = found.get("description")
    stamp = datetime.now().strftime("%Y-%m-%d")
    pj = PipelineJob(
        job_id=scraped.id if scraped else None,
        company_id=company.id,
        title=found.get("title") or f"Untitled posting ({urlparse(url).hostname})",
        location=found.get("location"),
        salary_range=found.get("salary"),
        url=url,
        status="saved",
        posting_text=text,
        # failed = Render asks for the text to be pasted in
        posting_state="ready" if text else "failed",
        notes=f"Added from {request.via}, {stamp}" if request.via else None,
    )
    db.add(pj)
    db.commit()
    db.refresh(pj)
    return {**get_pipeline_job_response(pj, db).dict(), "existing": False,
            "read_from": found.get("source")}


@router.post("/pursue")
def pursue_job(request: PipelineSaveRequest, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Survey's "Pursue in Render": find or make this posting's pipeline entry, move
    return its id for Render."""
    job = db.query(Job).filter(Job.id == request.job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    pj = db.query(PipelineJob).filter(PipelineJob.job_id == job.id).first()
    if not pj:
        save_job(request, background, db)
        pj = db.query(PipelineJob).filter(PipelineJob.job_id == job.id).first()
    return {"id": pj.id, "status": pj.status}


def saved_from_job(job: Job) -> PipelineJob:
    """A Saved application for this posting (not yet added to the session)."""
    # The scrape already has the full text for Greenhouse and Lever postings.
    full = bool(job.description and len(job.description) >= 400)
    return PipelineJob(
        job_id=job.id,
        company_id=job.company_id,
        title=job.title,
        location=job.location,
        salary_range=job.salary_range,
        url=job.url,
        status="saved",
        posting_text=job.description if full else None,
        posting_state="ready" if full else "fetching",
    )


@router.post("/save", status_code=201)
def save_job(request: PipelineSaveRequest, background: BackgroundTasks, db: Session = Depends(get_db)):
    """Save a job to the pipeline"""
    # Get the job
    job = db.query(Job).filter(Job.id == request.job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Check if already saved
    existing = db.query(PipelineJob).filter(
        and_(PipelineJob.job_id == request.job_id, PipelineJob.company_id == job.company_id)
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail="Job already saved to pipeline")

    pipeline_job = saved_from_job(job)
    db.add(pipeline_job)
    db.commit()
    db.refresh(pipeline_job)
    if pipeline_job.posting_state == "fetching":
        background.add_task(_fetch_posting_into, pipeline_job.id, job.url)

    return {"id": pipeline_job.id, "message": "Job saved to pipeline"}


def _item(pj: PipelineJob, db: Session) -> PipelineItemResponse:
    base = get_pipeline_job_response(pj, db).dict()
    load = lambda s: json.loads(s) if s else None  # noqa: E731
    return PipelineItemResponse(**base, work=load(pj.work_json))


def _get(pipeline_job_id: int, db: Session) -> PipelineJob:
    pj = db.query(PipelineJob).filter(PipelineJob.id == pipeline_job_id).first()
    if not pj:
        raise HTTPException(status_code=404, detail="Pipeline job not found")
    return pj


@router.get("/item/{pipeline_job_id}", response_model=PipelineItemResponse)
def get_pipeline_item(pipeline_job_id: int, db: Session = Depends(get_db)):
    """One pipeline entry with its posting, work and checklist (for the studio's Render tool)."""
    return _item(_get(pipeline_job_id, db), db)


@router.put("/item/{pipeline_job_id}/work", response_model=PipelineItemResponse)
def set_work(pipeline_job_id: int, request: WorkRequest, db: Session = Depends(get_db)):
    """Store Render's work on this application."""
    pj = _get(pipeline_job_id, db)
    data = json.dumps(request.work)
    if len(data) > MAX_WORK_BYTES:
        raise HTTPException(status_code=413, detail="That draft is too large to keep.")
    pj.work_json = data
    db.commit()
    db.refresh(pj)
    return _item(pj, db)


@router.put("/item/{pipeline_job_id}/checklist", response_model=PipelineItemResponse)
def set_checklist(pipeline_job_id: int, request: ChecklistRequest, db: Session = Depends(get_db)):
    """Store the application checklist (resume updated, letter exported, …)."""
    pj = _get(pipeline_job_id, db)
    pj.checklist_json = json.dumps(request.checklist)
    db.commit()
    db.refresh(pj)
    return _item(pj, db)


@router.put("/item/{pipeline_job_id}/posting", response_model=PipelineJobResponse)
def set_posting(pipeline_job_id: int, request: PostingRequest, db: Session = Depends(get_db)):
    """Store a pasted posting (when the fetch failed, or for a manual entry)."""
    pj = db.query(PipelineJob).filter(PipelineJob.id == pipeline_job_id).first()
    if not pj:
        raise HTTPException(status_code=404, detail="Pipeline job not found")
    pj.posting_text = request.posting_text.strip() or None
    pj.posting_state = "manual" if pj.posting_text else None
    db.commit()
    db.refresh(pj)
    return get_pipeline_job_response(pj, db)


@router.get("", response_model=PipelineResponse)
def get_pipeline(db: Session = Depends(get_db)):
    """Get all pipeline jobs grouped by status"""
    statuses = STATUSES
    result = {}

    for status in statuses:
        jobs = db.query(PipelineJob).filter(PipelineJob.status == status).all()
        result[status] = [get_pipeline_job_response(job, db) for job in jobs]

    return PipelineResponse(**result)


# ── The field: every application as a dot ─────────────────────────────────────
PREP_STEPS = 5   # posting, suggestions, resume updated, letter, letter exported (Render's checklist)


def _version(db: Session) -> str:
    n, top, changed = db.query(func.count(PipelineJob.id), func.max(PipelineJob.id),
                               func.max(PipelineJob.stage_changed_date)).one()
    return f"{n}-{top}-{changed.isoformat() if changed else ''}"


@router.get("/version")
def pipeline_version(db: Session = Depends(get_db)):
    """Cheap to poll: changes when an application is added, removed or moves stage."""
    return {"version": _version(db)}


@router.get("/field")
def pipeline_field(db: Session = Depends(get_db)):
    """Every application, light (no posting text or work), with its company's interest."""
    companies = {c.id: c for c in db.query(Company).all()}
    items = []
    for pj in db.query(PipelineJob).all():
        c = companies.get(pj.company_id)
        p = _progress(pj)
        check = p["checklist"] or {}
        prep = sum([bool(pj.posting_text), p["has_suggestions"], bool(check.get("resumeUpdated")),
                    p["has_letter"], bool(check.get("exported"))])
        items.append({
            "id": pj.id, "company_id": pj.company_id, "company": c.name if c else "Unknown",
            "interest": ((c.score_a or 0) + (c.score_m or 0) + (c.score_p or 0)) if c else 0,
            "title": pj.title, "location": pj.location, "salary": pj.salary_range, "url": pj.url,
            "status": pj.status, "notes": pj.notes, "posting_state": pj.posting_state,
            "saved_date": pj.saved_date.isoformat() if pj.saved_date else None,
            "applied_date": pj.applied_date.isoformat() if pj.applied_date else None,
            "stage_changed_date": pj.stage_changed_date.isoformat() if pj.stage_changed_date else None,
            "prep": prep, "prep_steps": PREP_STEPS,
            "has_suggestions": p["has_suggestions"], "has_letter": p["has_letter"],
            "has_posting": bool(pj.posting_text), "checklist": check,
        })
    # Phased out: digested applications, newest first. They left the Pipeline, but the
    # field lists them along its foot (and Undo there is the digest's undo). A flushed
    # one has been distilled into the Profile's triage and leaves Phased out.
    phased = []
    for ch in db.query(Digest).filter(Digest.source == PIPELINE_SOURCE).order_by(Digest.created_at.desc(), Digest.id.desc()).all():
        ctx = json.loads(ch.context_json or "{}")
        if ctx.get("flushed"):
            continue
        c = companies.get(ch.company_id)
        phased.append({
            "digest_id": ch.id, "title": ch.title, "company": c.name if c else "Unknown",
            "interest": ((c.score_a or 0) + (c.score_m or 0) + (c.score_p or 0)) if c else 0,
            "location": ch.location, "url": ch.url,
            "from": ctx.get("phased_out_from") or (ctx.get("pipeline") or {}).get("status"),
            "applied_date": (ctx.get("pipeline") or {}).get("applied_date"),
            "digested_at": ch.created_at.isoformat() if ch.created_at else None,
        })
    return {"version": _version(db), "items": items, "phased_out": len(phased), "phased_out_items": phased}


@router.get("/{status}", response_model=List[PipelineJobResponse])
def get_pipeline_by_status(status: str, db: Session = Depends(get_db)):
    """Get pipeline jobs by status"""
    valid_statuses = STATUSES
    if status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status: {status}")

    jobs = db.query(PipelineJob).filter(PipelineJob.status == status).all()
    return [get_pipeline_job_response(job, db) for job in jobs]


@router.put("/{pipeline_job_id}", response_model=PipelineJobResponse)
def update_pipeline_job(
    pipeline_job_id: int,
    request: PipelineUpdateRequest,
    db: Session = Depends(get_db),
):
    """Update a pipeline job status and notes"""
    pipeline_job = db.query(PipelineJob).filter(
        PipelineJob.id == pipeline_job_id
    ).first()
    if not pipeline_job:
        raise HTTPException(status_code=404, detail="Pipeline job not found")

    valid_statuses = STATUSES
    if request.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status: {request.status}")

    if request.status == "rejected":
        # Phased out: digested. The answer describes the entry as it leaves.
        if request.notes is not None:
            pipeline_job.notes = request.notes
        gone = get_pipeline_job_response(pipeline_job, db)
        c = phase_out(db, pipeline_job)
        db.commit()
        return gone.copy(update={"status": "rejected", "digest_id": c.id,
                                 "stage_changed_date": c.created_at.isoformat()})

    moved = pipeline_job.status != request.status
    pipeline_job.status = request.status
    if request.notes is not None:
        pipeline_job.notes = request.notes
    # Keep the first application date if a job is moved back and forth.
    if request.status == "applied" and not pipeline_job.applied_date:
        pipeline_job.applied_date = datetime.utcnow()
    # Moved back before applying (an undo, or a mistake): it wasn't sent.
    if request.status == "saved":
        pipeline_job.applied_date = None
    if moved:
        pipeline_job.stage_changed_date = datetime.utcnow()

    db.commit()
    db.refresh(pipeline_job)

    return get_pipeline_job_response(pipeline_job, db)


@router.delete("/{pipeline_job_id}", status_code=204)
def delete_pipeline_job(pipeline_job_id: int, db: Session = Depends(get_db)):
    """Remove a job from the pipeline"""
    pipeline_job = db.query(PipelineJob).filter(
        PipelineJob.id == pipeline_job_id
    ).first()
    if not pipeline_job:
        raise HTTPException(status_code=404, detail="Pipeline job not found")

    db.delete(pipeline_job)
    db.commit()
