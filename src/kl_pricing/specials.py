"""Read a posted special: weeks free, lease term it needs, end date, and whether every unit gets it.

A special that can't be read is flagged, never silently treated as no special. "1st Month Free",
"First full month free", "One month free" and "4 weeks free" all count.
"""
from __future__ import annotations

import re
from datetime import date
from statistics import median

_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "ten": 10, "twelve": 12, "half": 0.5}
# "First month free" is one month, whichever month it is.
_ORDINALS = {"1st", "2nd", "3rd", "first", "second", "third", "last", "final", "full", "your", "the", "free", "get", "of"}
_NUM = r"(?:(?P<n>\d+(?:\.\d+)?|[a-z0-9]+)[\s-]+)?(?:(?:full|whole)[\s-]+)?"
_UNIT = r"(?P<u>month|week)s?(?:'s|s'|')?"
FREE_RES = [
    re.compile(_NUM + _UNIT + r"\s+(?:of\s+)?(?:rent\s+)?(?:is\s+)?free\b", re.I),
    re.compile(_NUM + _UNIT + r"\s+(?:of\s+)?free\s+rent\b", re.I),
    re.compile(r"\bfree\s+(?P<u>month|week)\b(?!s)(?P<n>)", re.I),
]
HALF_RE = re.compile(r"\b(?:half|50\s*%)\s+off\s+(?:your\s+|the\s+)?(?:first|1st)\s+(?:full\s+)?month", re.I)
TERM_RE = re.compile(r"\b(\d{1,2})\s*\+?\s*(?:-|\s)?\s*months?\s+(?:or\s+longer\s+)?(?:lease|term)", re.I)
LIMIT_RE = re.compile(r"\b(?:select|selected|certain|specific|limited)\s+(?:units?|homes?|apartments?|townhomes?|floor\s*plans?)", re.I)
UP_TO_RE = re.compile(r"\bup\s+to\b", re.I)
DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
           "december")
LONG_DATE_RE = re.compile(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)
IN_MONTH_RE = re.compile(r"\b(?:in|by|before|through|until)\s+(" + "|".join(_MONTHS) + r")\b", re.I)
MAX_WEEKS = 26  # a bigger number means the text was misread


def special_text(s: dict) -> str:
    return " . ".join(str(s.get(k) or "") for k in ("header", "body", "footer")).strip(" .")


def _weeks(m: re.Match) -> float | None:
    word = (m.group("n") or "").lower()
    if not word or word in _ORDINALS:
        n = 1.0
    elif word in _WORDS:
        n = float(_WORDS[word])
    else:
        try:
            n = float(word)
        except ValueError:
            # "Move in now, month free": a word that is not a number says nothing about the count.
            # One month is safe to read; "several weeks free" is not.
            if m.group("u").lower() == "week":
                return None
            n = 1.0 if m.group(0).lower().rstrip().endswith("month free") else None
    if n is None:
        return None
    w = n * 52 / 12 if m.group("u").lower() == "month" else n
    return round(w, 2) if 0 < w <= MAX_WEEKS else None


def _dates(text: str) -> list[date]:
    out = []
    for mo, d, y in DATE_RE.findall(text):
        out.append((int(y) + (2000 if len(y) == 2 else 0), int(mo), int(d)))
    for mo, d, y in LONG_DATE_RE.findall(text):
        out.append((int(y), _MONTHS.index(mo.lower()) + 1, int(d)))
    good = []
    for t in out:
        try:
            good.append(date(*t))
        except ValueError:
            pass
    return good


def parse_special(text: str) -> dict:
    """weeks_free, lease_term_months, end_date (first dated limit), month_named, limited, unread."""
    found = [w for rx in FREE_RES for m in rx.finditer(text) if (w := _weeks(m)) is not None]
    if not found and HALF_RE.search(text):
        found = [round(0.5 * 52 / 12, 2)]
    dates = _dates(text)
    term = TERM_RE.search(text)
    named = IN_MONTH_RE.search(text)
    limits = []
    if UP_TO_RE.search(text):
        limits.append("up to")
    if LIMIT_RE.search(text):
        limits.append("select units")
    return {
        "weeks_free": max(found) if found else None,
        "lease_term_months": int(term.group(1)) if term else None,
        "end_date": min(dates).isoformat() if dates else None,
        "month_named": named.group(1).capitalize() if named and not dates else None,
        "limited": ", ".join(limits),
        "unread": bool(text.strip()) and not found,
    }


def current_special(specials: list[dict], today: date) -> dict:
    """The special new renters get today, plus anything a person should look at.

    Text is parsed again here so older snapshots, saved before these fields existed, read the same way.
    """
    best, flags = None, []
    for s in specials:
        if not s.get("active"):
            continue
        text = special_text(s)
        p = parse_special(text)
        if p["weeks_free"] is None and s.get("weeks_free"):
            p.update(weeks_free=s["weeks_free"], unread=False)
        name = s.get("header") or "special"
        if p["unread"]:
            flags.append(f'Special "{name}" is active but its value could not be read, so it is NOT in today\'s effective rent')
            continue
        if not p["weeks_free"]:
            continue
        if p["end_date"] and date.fromisoformat(p["end_date"]) < today:
            flags.append(f'Special "{name}" ended {p["end_date"]} but is still active in Entrata; not counted')
            continue
        if p["month_named"]:
            flags.append(f'Special "{name}" mentions {p["month_named"]} with no year; counted because it is active in Entrata')
        if p["limited"]:
            flags.append(f'Special "{name}" is limited ({p["limited"]}); counted in full, so effective rent is a low estimate')
        if best is None or p["weeks_free"] > best["weeks_free"]:
            best = {**p, "header": s.get("header")}
    return {"weeks_free": best["weeks_free"] if best else 0.0, "special": best, "flags": flags}


def recent_concessions(leases: list[dict], today: date, days: int = 90) -> dict:
    """What new leases signed lately were actually given, to compare with the posted special."""
    rows = []
    for l in leases:
        if l.get("status_id") not in (3, 4, 5) or l.get("interval_type") != "Application" or not l.get("rent"):
            continue
        d = l.get("signed_date")
        if d and 0 <= (today - date.fromisoformat(d)).days <= days:
            rows.append(float(l.get("concession_total") or 0) / float(l["rent"]) * 52 / 12)
    given = [w for w in rows if w > 0]
    return {"window_days": days, "new_leases": len(rows), "with_concession": len(given),
            "median_weeks_given": round(median(given), 1) if given else 0.0}


def lease_check_flags(weeks: float, rc: dict, min_leases: int = 3) -> list[str]:
    n, k = rc["new_leases"], rc["with_concession"]
    if n < min_leases:
        return []
    if weeks and k * 2 < n:
        return [f"A special is posted, but only {k} of the last {n} new leases got a concession"]
    if not weeks and k * 2 > n:
        return [f"No special counted, but {k} of the last {n} new leases got a concession "
                f"(median {rc['median_weeks_given']:g} weeks)"]
    return []
