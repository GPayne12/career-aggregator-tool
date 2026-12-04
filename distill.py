"""Distilling: what a posting comes down to, for the Profile's triage.

Two ways in, one triage on the Profile page:
  flush    a digested posting (a Phased out dot in the Pipeline) is flushed: it leaves
           Phased out, and the aspects George ticks as desirable (title, company,
           locations, salary, up to five responsibilities) wait in the triage as "worked".
           Only a digested posting can be flushed. The digest itself is kept: Survey
           still knows the posting (it never comes back) and the pile still reads it.
  remove   removing a posting from Survey asks which aspects did NOT work (title,
           location, salary, responsibilities; never the company); those wait in the
           triage as "didn't work".
Nothing here changes a score or hides a posting. Each item reaches the Profile only
when George accepts it there (api/distill.py).

No model calls: responsibilities are the posting's own bullet lines under a heading
like "Responsibilities" or "What you'll do", and George edits them in the card.
"""
import re
from typing import List, Optional

MAX_RESPONSIBILITIES = 5
ASPECTS = ("title", "company", "location", "salary", "responsibility")
AVOID_ASPECTS = ("title", "location", "salary", "responsibility")   # removal never asks about the company

_BULLET = re.compile(r"^\s*(?:[•●◦▪■·\-\*–—]|\d{1,2}[.)])\s+(.*\S)\s*$")
_DO = re.compile(r"\b(responsibilit\w*|what (?:you(?:'|’)ll|you will) (?:do|be doing|work on)|the (?:work|job|role)|"
                 r"in this role|your (?:role|impact|day|mission)|day[- ]to[- ]day|key (?:duties|accountabilities)|"
                 r"duties|what (?:we(?:'|’)re|we are) looking for you to do|you will)\b", re.I)
_STOP = re.compile(r"\b(qualifications?|requirements?|what (?:you(?:'|’)ll|you will) (?:bring|need|have)|"
                   r"who you are|about you|you have|you bring|nice to have|preferred|bonus|what we offer|"
                   r"benefits|perks|compensation|salary|about (?:us|the company)|why (?:join|work)|"
                   r"equal opportunity|our (?:values|culture))\b", re.I)
# "Skills" or "Experience" ends the section only as a heading of its own ("Skills &
# Experience"), not inside a sub-heading ("Skills-Based Enablement & Competency Development").
_STOP_SHORT = re.compile(r"^\W*(?:skills?|experience|education)(?:\W+(?:and|&)?\W*(?:skills?|experience|education))*\W*$", re.I)


def _stops(line: str) -> bool:
    return bool(_STOP.search(line) or _STOP_SHORT.match(line.strip().rstrip(":")))


def _heading(line: str) -> bool:
    """A short line that isn't a bullet or a sentence: a section heading."""
    s = line.strip().rstrip(":")
    return 0 < len(s) <= 60 and not _BULLET.match(line) and not s.endswith(".") and len(s.split()) <= 8


def responsibilities(text: Optional[str], n: int = MAX_RESPONSIBILITIES) -> List[str]:
    """Up to n bullet lines from the posting's responsibilities section; failing a
    heading, the first bullets that come before any requirements heading."""
    lines = [l for l in (text or "").splitlines() if l.strip()]
    if len(lines) <= 2:
        return _flat(text or "", n)          # the posting came flattened onto one line
    found, plain, inside, any_heading, sub = [], [], False, False, False
    for line in lines:
        if _heading(line):
            if _DO.search(line) and not _stops(line):
                inside, any_heading = True, True
            elif _stops(line):
                if inside and (found or plain):
                    break
                inside = False
            continue      # a sub-heading inside the section ("Program Design") keeps us in it
        m = _BULLET.match(line)
        if inside and m:
            sub = _take(found, m.group(1), sub)
            if len(found) == n:
                break
        elif inside and len(plain) < n:
            plain.extend(_sentences(line)[:n - len(plain)])   # a section written as lines, not bullets
    if found or plain:
        return found or plain
    if any_heading:
        return []
    # No responsibilities heading: the first bullets before the requirements start.
    for line in lines:
        if _heading(line) and _stops(line):
            break
        m = _BULLET.match(line)
        if m:
            sub = _take(found, m.group(1), sub)
            if len(found) == n:
                break
    return found


def _take(found: List[str], text: str, sub: bool) -> bool:
    """Add a bullet, but not the short items of a list a bullet introduced
    ("…skills, including:" then "Executive presence"). Returns whether such a list is open."""
    if sub and len(text) < 70:
        return True
    found.append(_tidy(text))
    return text.rstrip().endswith(":")


_FLAT_STARTS = [   # strongest first; a bare "you will" only when nothing better is there
    (re.compile(r"\b(?i:key responsibilities|responsibilities|what (?:you(?:'|’)ll|you will) do|in this role,? you will)"
                r"\s*[:\-–]?\s+(?=[A-Z0-9])"), 1),
    (re.compile(r"\byou will\s*:\s+", re.I), 2),
]
_FLAT_END = re.compile(r"\b(?:basic qualifications|minimum qualifications|preferred qualifications|qualifications|"
                       r"requirements|what (?:you(?:'|’)ll|you will) (?:bring|need)|who you are|about you|"
                       r"you have|benefits|what we offer|education)\b", re.I)


def _flat(text: str, n: int) -> List[str]:
    """A posting flattened to one line: the stretch after "Responsibilities" (or "In this
    role, you will:") up to the qualifications, cut into sentences or dash-separated items."""
    for rx, least in _FLAT_STARTS:
        for m in rx.finditer(text):
            rest = text[m.end():]
            end = _FLAT_END.search(rest)
            part = rest[:end.start()] if end else rest[:1500]
            items = [s for s in _sentences(part) if not _stops(s)]
            if len(items) >= least:
                return items[:n]
    return []


def _sentences(s: str) -> List[str]:
    """Pieces of a run of text: split at sentence ends, bullet marks and " - " items;
    kept only when they read like a piece of work (25 characters or more)."""
    bits = re.split(r"(?<=[.;!?])\s+(?=[A-Z])|\s+[•●▪]\s+|\s+[-–]\s+(?=[A-Z])|^\s*[-–]\s+", s.strip())
    return [_tidy(b) for b in bits if len(b.strip()) >= 25 and not re.match(r"^\d+%\s*$", b.strip())]


def _tidy(s: str, cap: int = 220) -> str:
    s = re.sub(r"\s+", " ", s).strip().rstrip(";,:")
    return s if len(s) <= cap else s[:cap].rsplit(" ", 1)[0] + "…"


def locations(text: Optional[str]) -> List[str]:
    """A location field can name several places: "Austin, TX; Remote, US" → two."""
    parts = re.split(r"\s*(?:;|\||/|\bor\b)\s*", text or "")
    out = []
    for p in parts:
        p = p.strip(" ,")
        if p and p.lower() not in {x.lower() for x in out} and not re.fullmatch(r"\d+ locations?", p, re.I):
            out.append(p)
    return out


def proposal(title: Optional[str], company: Optional[str], location: Optional[str],
             salary: Optional[str], text: Optional[str]) -> dict:
    """What a posting offers to distil: the card's starting values."""
    return {"title": (title or "").strip(), "company": (company or "").strip(), "locations": locations(location),
            "salary": (salary or "").strip(), "responsibilities": responsibilities(text),
            "has_text": bool((text or "").strip())}
