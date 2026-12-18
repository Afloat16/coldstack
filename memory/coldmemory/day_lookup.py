"""Answer "what was I working on on <date>?" from the timestamped records, or say plainly that the date is empty."""

import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import ledger
from .cartridge_spec import _check_private
from .redact import scrub

_MONTHS = {name: number for number, names in enumerate(
    ("jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july", "aug august",
     "sep sept september", "oct october", "nov november", "dec december"), 1) for name in names.split()}
_MONTH = "(" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\.?"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?:,?\s+(\d{4}))?"
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_INTENT = re.compile(
    r"\b(?:what|anything|which)\b.*?\b(?:worked|working on|did|done|happened|decided|shipped|built|changed|said"
    r"|talked|discussed|fixed|merged|went on)\b|\brecap\b", re.I)
_AHEAD = re.compile(r"\b(?:should|shall|will|would|could|gonna|going to|need to|plan to|planning to)\b", re.I)


def now():
    return datetime.now(timezone.utc)


def _zone(tz_name=None):
    name = tz_name or os.environ.get("COLDMEMORY_TZ") or os.environ.get("TZ")
    if not name:
        return None
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError):
        return None


def _local(stamp, zone):
    try:
        moment = datetime.fromisoformat(str(stamp))
        moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(zone) if zone else moment.astimezone()
    except (TypeError, ValueError, OverflowError):
        return None


def _yearless(month, day, today):
    for year in range(today.year, today.year - 8, -1):
        try:
            found = date(year, month, day)
        except ValueError:
            continue
        if found <= today:
            return found
    return None


def _explicit(text, today):
    if m := re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        year, month, day = map(int, m.groups())
    elif m := re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{4}|\d{2}))?\b", text):
        month, day = int(m[1]), int(m[2])
        year = None if m[3] is None else int(m[3]) + (2000 if len(m[3]) == 2 else 0)
    elif m := re.search(rf"\b{_MONTH}\s+{_DAY}\b{_YEAR}", text):
        month, day, year = _MONTHS[m[1]], int(m[2]), m[3] and int(m[3])
    elif m := re.search(rf"\b{_DAY}\s+(?:of\s+)?{_MONTH}(?!\w){_YEAR}", text):
        month, day, year = _MONTHS[m[2]], int(m[1]), m[3] and int(m[3])
    else:
        return None
    if not year:
        return _yearless(month, day, today)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _relative(text, today):
    if re.search(r"\btoday\b", text):
        return today, today, "today"
    if re.search(r"\byesterday\b", text):
        return today - timedelta(days=1), today - timedelta(days=1), "yesterday"
    if m := re.search(r"\blast (" + "|".join(_WEEKDAYS) + r")\b", text):
        back = (today.weekday() - _WEEKDAYS.index(m[1])) % 7 or 7
        return today - timedelta(days=back), today - timedelta(days=back), m[0]
    monday = today - timedelta(days=today.weekday())
    if re.search(r"\bthis week\b", text):
        return monday, today, "this week"
    if re.search(r"\blast week\b", text):
        return monday - timedelta(days=7), monday - timedelta(days=1), "last week"
    if (m := re.search(r"\b(?:past|last) (\d{1,3}) days\b", text)) and 0 < int(m[1]) <= 366:
        return today - timedelta(days=int(m[1]) - 1), today, m[0]
    return None


def parse(query, clock=None, tz_name=None):
    """(first day, last day, label) when the query asks what happened on a past day or window, else None."""
    text = " ".join(str(query).casefold().split())
    if not _INTENT.search(text) or _AHEAD.search(text):
        return None
    local = (clock or now()).astimezone(_zone(tz_name)) if _zone(tz_name) else (clock or now()).astimezone()
    today = local.date()
    if found := _relative(text, today):
        return found
    day = _explicit(text, today)
    return (day, day, day.isoformat()) if day and day <= today else None


def _span(first, last):
    return first.isoformat() if first == last else f"{first.isoformat()} to {last.isoformat()}"


def _clean(text, limit=160):
    return scrub(" ".join(ledger._visible(str(text)).split()))[:limit]


def _events(store, zone):
    path = Path(store).expanduser().absolute() / "_ledger" / "private" / "events.sqlite"
    try:
        _check_private(path)
    except (OSError, ValueError):
        return []
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT eid, event_time, text, tier, provider, thread_id FROM event "
                              "WHERE deleted=0 AND tier IN (0, 2) AND text != '' AND event_time != ''").fetchall()
        finally:
            db.close()
    except sqlite3.Error:
        return []
    found = []
    for eid, when, text, tier, provider, thread in rows:
        moment = _local(when, zone)
        if moment:
            who = "owner" if tier == 0 else f"agent {provider or ''}".strip()
            cite = f"t3:{thread}" if thread and len(thread) <= 48 else f"eid:{eid[:12]}"
            found.append((moment, f"_ledger/private/events.sqlite {cite} ({who})", text))
    return found


def records(store, scopes, *, events=False, tz_name=None):
    """(local time, source, text) of every owner turn, ledger decision and (with events) private event the given
    non-public scopes hold."""
    zone, found = _zone(tz_name), []
    for scope in dict.fromkeys(scopes):
        if scope == "public":
            continue
        folder = ledger.book(store, scope)
        for row in ledger._turns(folder):
            if (moment := _local(row.get("when"), zone)) and row.get("quote"):
                found.append((moment, f"_ledger/{scope}/turns.jsonl:{row['line']}", row["quote"]))
        paths = [*folder.glob("*.md"), *(folder / "history").glob("*.md")] if folder.is_dir() else []
        for path in paths:
            d = ledger._read(path)
            if d and not d.retracted and (moment := _local(d.decided, zone)):
                found.append((moment, f"_ledger/{scope}/{path.relative_to(folder)}:{d.line} decided {d.key}", d.quote))
    if events and "private" in scopes:
        found += _events(store, zone)
    return found


def lines_for(day, found):
    """The answer lines for one parsed day or window: a heading, then each record on it oldest first with its source,
    or one honest line naming the recorded range."""
    first, last, label = day
    hits, seen = [], set()
    for moment, source, text in sorted(found, key=lambda item: (item[0], item[1])):
        quote = _clean(text)
        if first <= moment.date() <= last and quote.casefold()[:120] not in seen:
            seen.add(quote.casefold()[:120])
            hits.append((moment, source, quote))
    window = _span(first, last)
    if not hits:
        dates = sorted(moment.date() for moment, _, _ in found)
        history = (f"recorded history runs {dates[0].isoformat()} to {dates[-1].isoformat()}." if dates
                   else "nothing is recorded yet.")
        return [f"No records on {window}; {history}"]
    named = window if label == window else f"{label} ({window})"
    head = [f"On {named}: {len(hits)} record{'s' if len(hits) != 1 else ''} (oldest first)."]
    return head + [f'- {source} [{moment.strftime("%Y-%m-%d %H:%M")}]\n  "{quote}"' for moment, source, quote in
                   ((moment, scrub(source), quote) for moment, source, quote in hits)]


def fit(lines, fits):
    """The heading and as many record lines, oldest first, as fits() allows, with a count of the rest."""
    if not lines or not fits(lines[:1]):
        return []
    kept = lines[:1]
    for index in range(1, len(lines)):
        rest = len(lines) - index - 1
        if not fits(kept + [lines[index]] + ([f"({rest} more not shown)"] if rest else [])):
            more = f"({len(lines) - index} more not shown)"
            return kept + [more] if fits(kept + [more]) else kept
        kept.append(lines[index])
    return kept
