"""Flush and the Profile's triage. See distill.py for what distilling means.

  GET  /api/distill/digest/{id}          what a digested posting offers to distil (the flush card)
  POST /api/distill/flush/{id}           {items: [{aspect, value}]}  flush it: off Phased out, ticked aspects to triage
  POST /api/distill/unflush/{id}         undo a flush: back in Phased out, its untriaged items withdrawn
  GET  /api/distill/job/{job_id}         what a Survey posting offers (the remove card)
  GET  /api/distill/triage               open items, by posting: worked (flushes), didn't work (removals)
  POST /api/distill/items/{id}/accept    {value?, to?}  into the Profile (see accept)
  POST /api/distill/items/{id}/dismiss   not this one
  POST /api/distill/groups/dismiss       {source, ref_id}  not any of this posting's
  GET  /api/distill/profile              the Profile's Where, Pay and Doesn't work lists
  POST /api/distill/profile/{name}       {value, aspect?}  add to one (where, pay, avoid)
  POST /api/distill/profile/{name}/remove {value, aspect?} take one off
"""
import json
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

import distill
from database import get_db
from digest_store import get_list, put_list
from models import Company, Digest, Distillate, Job, PipelineJob, Removal
from api.digests import TermBody, accept as accept_term
from api.settings import add_exclude_term, AddTermRequest

router = APIRouter(prefix="/api/distill", tags=["distill"])

WHERE, PAY, AVOID = "profile_where", "profile_pay", "profile_avoid"
LISTS = {"where": WHERE, "pay": PAY, "avoid": AVOID}


# ── Flush ────────────────────────────────────────────────────────────────────
def _context(c: Digest) -> dict:
    try:
        return json.loads(c.context_json or "{}")
    except json.JSONDecodeError:
        return {}


def is_flushed(c: Digest) -> bool:
    return bool(_context(c).get("flushed"))


def _salary_of(c: Digest, db: Session) -> Optional[str]:
    snap = _context(c).get("pipeline") or {}
    if snap.get("salary_range"):
        return snap["salary_range"]
    job = db.query(Job).filter(Job.id == c.job_id).first() if c.job_id else None
    return job.salary_range if job else None


def _company_name(db: Session, company_id: Optional[int]) -> str:
    c = db.query(Company).filter(Company.id == company_id).first() if company_id else None
    return c.name if c else ""


@router.get("/digest/{digest_id}")
def digest_proposal(digest_id: int, db: Session = Depends(get_db)):
    c = db.query(Digest).filter(Digest.id == digest_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Not digested: only a digested posting can be flushed")
    p = distill.proposal(c.title, _company_name(db, c.company_id), c.location, _salary_of(c, db), c.description)
    return {**p, "digest_id": c.id, "flushed": is_flushed(c)}


class Item(BaseModel):
    aspect: str
    value: str


class FlushBody(BaseModel):
    items: List[Item] = []


def _clean(items: List[Item], allowed) -> List[Item]:
    out, resp = [], 0
    for it in items:
        v = (it.value or "").strip()
        if it.aspect not in allowed or not v:
            continue
        if it.aspect == "responsibility":
            resp += 1
            if resp > distill.MAX_RESPONSIBILITIES:
                continue          # five per posting, at most
        out.append(Item(aspect=it.aspect, value=v[:500]))
    return out


@router.post("/flush/{digest_id}")
def flush(digest_id: int, body: FlushBody, db: Session = Depends(get_db)):
    """Flush a digested posting: it leaves Phased out, and what George ticked as
    desirable waits in the Profile's triage. The digest itself stays (Survey still
    knows the posting, and the pile still reads it)."""
    c = db.query(Digest).filter(Digest.id == digest_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Not digested: only a digested posting can be flushed")
    if is_flushed(c):
        raise HTTPException(status_code=409, detail="Already flushed")
    ctx = _context(c)
    ctx["flushed"] = datetime.utcnow().isoformat()
    c.context_json = json.dumps(ctx)
    items = _clean(body.items, distill.ASPECTS)
    for it in items:
        db.add(Distillate(polarity="worked", source="flush", digest_id=c.id, job_id=c.job_id, company_id=c.company_id,
                          posting_title=c.title, aspect=it.aspect, value=it.value))
    db.commit()
    return {"flushed": c.id, "items": len(items)}


@router.post("/unflush/{digest_id}")
def unflush(digest_id: int, db: Session = Depends(get_db)):
    """Undo a flush: the dot returns to Phased out; items not yet triaged are withdrawn
    (ones already accepted into the Profile stay there)."""
    c = db.query(Digest).filter(Digest.id == digest_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Digest not found")
    ctx = _context(c)
    ctx.pop("flushed", None)
    c.context_json = json.dumps(ctx)
    n = db.query(Distillate).filter(Distillate.digest_id == c.id, Distillate.state == "open").delete()
    db.commit()
    return {"unflushed": c.id, "withdrawn": n}


# ── Removing from Survey ─────────────────────────────────────────────────────
@router.get("/job/{job_id}")
def job_proposal(job_id: int, db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return distill.proposal(job.title, _company_name(db, job.company_id), job.location, job.salary_range, job.description)


def record_removal(db: Session, removal: Removal, job: Job, aspects: List[str]) -> int:
    """What didn't work about a removed posting, into the triage. The caller commits."""
    aspects = [a for a in dict.fromkeys(aspects) if a in distill.AVOID_ASPECTS]
    values = []
    for a in aspects:
        if a == "title":
            values.append(("title", job.title))
        elif a == "location":
            values += [("location", l) for l in distill.locations(job.location)]
        elif a == "salary":
            values.append(("salary", job.salary_range))
        elif a == "responsibility":
            values += [("responsibility", r) for r in distill.responsibilities(job.description)]
    n = 0
    for aspect, v in values:
        if (v or "").strip():
            db.add(Distillate(polarity="didnt", source="removal", removal_id=removal.id, job_id=job.id,
                              company_id=job.company_id, posting_title=job.title, aspect=aspect, value=v.strip()[:500]))
            n += 1
    removal.learned_json = json.dumps({"didnt_work": aspects})
    return n


# ── The triage ───────────────────────────────────────────────────────────────
@router.get("/triage")
def triage(db: Session = Depends(get_db)):
    names = {c.id: c.name for c in db.query(Company).all()}
    groups = {}
    for d in db.query(Distillate).filter(Distillate.state == "open").order_by(Distillate.created_at.desc(), Distillate.id).all():
        ref = d.digest_id if d.source == "flush" else d.removal_id
        g = groups.setdefault((d.source, ref), {
            "source": d.source, "ref_id": ref, "polarity": d.polarity, "title": d.posting_title,
            "company": names.get(d.company_id, ""), "at": d.created_at.isoformat() if d.created_at else None, "items": []})
        g["items"].append({"id": d.id, "aspect": d.aspect, "value": d.value})
    order = {a: i for i, a in enumerate(distill.ASPECTS)}
    for g in groups.values():
        g["items"].sort(key=lambda i: order.get(i["aspect"], 9))
    out = list(groups.values())
    return {"worked": [g for g in out if g["polarity"] == "worked"],
            "didnt": [g for g in out if g["polarity"] == "didnt"],
            "open": sum(len(g["items"]) for g in out)}


class AcceptBody(BaseModel):
    value: Optional[str] = None    # edited in the triage (a responsibility trimmed to a phrase)
    to: Optional[str] = None       # a title that worked: learning or ai; one that didn't: note or leave_out


def _add_to(db: Session, key: str, entry) -> None:
    have = get_list(db, key)

    def same(x) -> bool:
        if isinstance(entry, str):
            return isinstance(x, str) and x.lower() == entry.lower()
        return isinstance(x, dict) and x.get("aspect") == entry["aspect"] and x.get("value", "").lower() == entry["value"].lower()
    if not any(same(x) for x in have):
        put_list(db, key, have + [entry])


@router.post("/items/{item_id}/accept")
def accept(item_id: int, body: AcceptBody, db: Session = Depends(get_db)):
    """Into the Profile. What worked:
         title → a What you want facet on the chosen track (as the Digested drawer does)
         responsibility → What you can do ("From the field"), as edited
         location → Where; salary → Pay; company → one more point of motivation (M) in Landscape
       What didn't work: noted under Doesn't work; a title can also go to Leave out (by hand: to=leave_out)."""
    d = db.query(Distillate).filter(Distillate.id == item_id).first()
    if not d or d.state != "open":
        raise HTTPException(status_code=404, detail="Not in the triage")
    value = (body.value if body.value is not None else d.value).strip()
    if not value:
        raise HTTPException(status_code=400, detail="Nothing to add")
    placed = ""
    if d.polarity == "worked":
        if d.aspect == "title":
            track = body.to if body.to in ("learning", "ai") else "learning"
            placed = accept_term(TermBody(term=value, kind="title", track=track), db)["facet"]
        elif d.aspect == "responsibility":
            placed = accept_term(TermBody(term=value, kind="language"), db)["facet"]
        elif d.aspect == "location":
            _add_to(db, WHERE, value)
            placed = "Where"
        elif d.aspect == "salary":
            _add_to(db, PAY, value)
            placed = "Pay"
        elif d.aspect == "company":
            c = db.query(Company).filter(Company.id == d.company_id).first()
            if not c:
                raise HTTPException(status_code=404, detail="That company isn't in Landscape")
            c.score_m = min(3, (c.score_m or 0) + 1)
            placed = f"Landscape: {c.name}, motivation {c.score_m}"
    else:
        _add_to(db, AVOID, {"aspect": d.aspect, "value": value, "from": d.posting_title})
        placed = "Doesn't work"
        if body.to == "leave_out" and d.aspect == "title":
            add_exclude_term(AddTermRequest(term=value), db)
            placed = "Doesn't work, and Leave out"
    d.state, d.value, d.placed, d.resolved_at = "accepted", value, placed, datetime.utcnow()
    db.commit()
    return {"accepted": d.id, "placed": placed}


@router.post("/items/{item_id}/dismiss")
def dismiss(item_id: int, db: Session = Depends(get_db)):
    d = db.query(Distillate).filter(Distillate.id == item_id).first()
    if not d or d.state != "open":
        raise HTTPException(status_code=404, detail="Not in the triage")
    d.state, d.resolved_at = "dismissed", datetime.utcnow()
    db.commit()
    return {"dismissed": d.id}


class GroupBody(BaseModel):
    source: str
    ref_id: int


@router.post("/groups/dismiss")
def dismiss_group(body: GroupBody, db: Session = Depends(get_db)):
    col = Distillate.digest_id if body.source == "flush" else Distillate.removal_id
    n = db.query(Distillate).filter(Distillate.source == body.source, col == body.ref_id, Distillate.state == "open") \
        .update({"state": "dismissed", "resolved_at": datetime.utcnow()}, synchronize_session=False)
    db.commit()
    return {"dismissed": n}


# ── The Profile's own lists ──────────────────────────────────────────────────
@router.get("/profile")
def profile_lists(db: Session = Depends(get_db)):
    return {name: get_list(db, key) for name, key in LISTS.items()}


class ListBody(BaseModel):
    value: str
    aspect: Optional[str] = None


@router.post("/profile/{name}")
def add_to_list(name: str, body: ListBody, db: Session = Depends(get_db)):
    if name not in LISTS or not body.value.strip():
        raise HTTPException(status_code=400, detail="where, pay or avoid; and a value")
    if name == "avoid":
        if body.aspect not in distill.AVOID_ASPECTS:
            raise HTTPException(status_code=400, detail="aspect: title, location, salary or responsibility")
        _add_to(db, AVOID, {"aspect": body.aspect, "value": body.value.strip()})
    else:
        _add_to(db, LISTS[name], body.value.strip())
    db.commit()
    return profile_lists(db)


@router.post("/profile/{name}/remove")
def remove_from_list(name: str, body: ListBody, db: Session = Depends(get_db)):
    if name not in LISTS:
        raise HTTPException(status_code=400, detail="where, pay or avoid")
    v = body.value.strip().lower()
    keep = [x for x in get_list(db, LISTS[name])
            if not ((x.lower() == v) if isinstance(x, str) else (x.get("value", "").lower() == v and x.get("aspect") == body.aspect))]
    put_list(db, LISTS[name], keep)
    db.commit()
    return profile_lists(db)
