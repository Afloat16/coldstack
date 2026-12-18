"""Facts that ordinary sentences state: about whom, which attribute, what value, and the day it held from.

These are wording rules. No company, field name or value is built in. A sentence that is a question, a denial, a plan or
a guess states no value. A sentence about "this account", "it" or a bare attribute ("Status changed to paused") is about
whatever its section heading or note title names.
"""

import re
from collections import namedtuple

from .ingest import note_date
from .redact import MARK

# who: the name in the sentence, "" for the heading's subject. home: headings from the nearest one out to the title.
# field: "" when the sentence gives a value without naming its attribute; guess is then the fallback name.
# sort: value, kind, alias, event, said (a dated sentence kept whole), wrong (the value a correction replaces) or doubt (a
# denied or uncertain sentence).
Said = namedtuple("Said", "sort who home field value guess date line quote")

_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
           "december")
_MONTH = "(?:" + "|".join(f"{m[:3]}(?:{m[3:]})?" if len(m) > 3 else m for m in _MONTHS) + r"|sept)\.?"
_YEAR = r"(?:19|20)\d\d"
WHEN = (rf"(?:{_YEAR}-\d\d(?:-\d\d)?(?!\d)|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+{_YEAR}\b"
        rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH},?\s+{_YEAR}\b|{_MONTH}\s+{_YEAR}\b|Q[1-4](?:,?\s+(?:of\s+)?{_YEAR})?\b"
        rf"|{_YEAR}\b(?!-))")
_LEAD = re.compile(rf"^(?:(?:on|in|as of|since|from|effective|starting|during|back in)\s+)?({WHEN})\s*(?:[:,|\u2013\u2014]|-(?=\s))?\s+", re.I)
_INNER = re.compile(rf"\s*(?:\b(?:effective from|effective|as of|back in|starting|since|during|from|on|in|dated)\s+({WHEN})"
                    rf"|\(\s*({WHEN})\s*\))", re.I)
_SPAN = re.compile(rf"{WHEN}\s*(?:to|until|till|through|[-\u2013\u2014])\s*{WHEN}", re.I)

_PART = r"[A-Z0-9][\w&.-]*(?:['’](?!s\b)\w+)*"
NAME = rf"(?:[A-Z][\w&.-]*(?:['’](?!s\b)\w+)*)(?:\s+(?:(?:of|and|the|de|&)\s+)?{_PART})*"
CODE = r"(?:[A-Z]{1,8}[-_/]?\d[\w-]*|\d+[-_]?[A-Z][\w-]*|[A-Z]{2,8}(?:-[A-Z0-9]+)*)"
AMOUNT = r"(?:[$€£]\s?\d[\d,]*(?:\.\d+)?(?:\s?(?:[kKmM]|million|thousand)\b)?|\d[\d,]*(?:\.\d+)?(?:\s?%|\s?(?:USD|EUR|GBP)\b)?)"
_ATTR = r"[a-z][\w/-]*(?:\s+[a-z][\w/-]*){0,3}?"
_STOP_AT = (r"(?=\s*$|\s*[,;()](?!\d)|\s+(?:because|since|after|while|when|which|who|whose|so|but|and|with|for|following|due|as|at"
            r"|in|on|by|under|per|plus|until|from|where|that|\u2013|\u2014|-)\s)")
_VAL = rf"((?:[^,;.()]|[.,](?=\d))+?){_STOP_AT}"
_OWN = r"(?:account|client|customer|company|project|vendor|supplier|partner|team|firm|business|organi[sz]ation|program(?:me)?|product)"
_BE = r"(?:is|are|was|were|became|becomes|remains|remained|stands at|stood at|equals|totals|totaled)"
_SHIFT = (r"(?:upgraded|downgraded|moved|switched|changed|converted|transitioned|went|reassigned|transferred|promoted|migrated"
          r"|updated|set|raised|lowered|increased|decreased|reduced|rose|fell|grew|dropped|expanded|reclassified|bumped)")
_HOLD = r"(?:manages|owns|leads|runs|handles|oversees|supports|supervises|covers)"
_DEAL = (r"(?:signed|placed|closed|booked|approved|paid|bought|purchased|ordered|renewed|won|raised|received|issued|sent|agreed"
         r"|awarded|committed to|filed|submitted|invoiced|refunded|secured)")
_DUE = r"(?:renews?|expires?|ends?|starts?|begins?|closes?|launches|matures?|lapses)"
_STATE = (r"(?:active|inactive|live|open|closed|down|overdue|late|dormant|pending|complete|completed|paused|suspended|cancelled|canceled"
          r"|churned|renewed|terminated|onboarded|archived|blocked|escalated|resolved|retired|frozen|approved|rejected|delinquent|idle)")
_VERB = (rf"(?:{_BE}|{_SHIFT}|{_HOLD}|{_DEAL}|{_DUE}|{_STATE}|has|have|had|pays?|spends?|uses?|holds?|based|located|headquartered"
         r"|reports|belongs|sits|falls|operates|joined|took over|takes over|costs?|employs|charges|comes|serves)")
_CLAUSE = re.compile(rf"(?:,\s+(?:and\s+)?|;\s+|\s+and\s+)(?={_VERB}\b)")
_UNSURE = re.compile(
    r"\b(?:not|never|nobody|nothing|no|neither|nor|without|if|unless|whether|would|could|might|(?-i:may)|should|will|shall|wants?|wanted"
    r"|hopes?|hoped|expects?|expected|(?:they|we|it|and) plan to|plans to|planned|planning|consider\w*|propos\w*|discuss\w*|ask(?:s|ed|ing)?|request\w*"
    r"|likely|maybe|perhaps|probably|possibly|rumou?r\w*|draft\w*|until|till|used to|previously|formerly|originally|mistaken\w*"
    r"|incorrect\w*|wrong\w*|almost|nearly|about to|supposed|rather than|instead of|tentative\w*)\b|n['’]t\b|\?", re.I)
_HEARSAY = re.compile(r"\b(?:told|thought|think|thinks|believe[sd]?|heard|hears?|said|says|claim(?:s|ed)?|guess(?:es|ed)?|reckon\w*|assum\w+"
                      r"|apparently|allegedly|reportedly|recall(?:s|ed)?|remember(?:s|ed)?)\b", re.I)
_FIX = re.compile(r"^(?:correction|update|fix)\s*:\s*", re.I)
_NOT = re.compile(r",?\s+(?:and\s+)?not\s+(?P<old>[^,;]+?)[.\s]*$")
_MID = re.compile(rf"\s+(?:from|as of|since|effective|on|in)\s+(?P<day>{WHEN})(?=\s+{_BE}\b)", re.I)
_MOVED = re.compile(rf"^(?:[Ww]e|[Tt]hey|I|{NAME})\s+(?P<verb>{_SHIFT})\s+(?P<what>this\s+{_OWN}|(?:the\s+)?{NAME}(?:\s+{_OWN})?)\s+(?=from\s|to\s)")
_ADVERBS = re.compile(r"\b(?:now|currently|also|already|officially|formally|recently|then|later|still|just|today|subsequently|again"
                      r"|finally|successfully|fully|initially)\s+", re.I)
_SPLIT = re.compile(r"(?<!\bMr\.)(?<!\bMs\.)(?<!\bMrs\.)(?<!\bDr\.)(?<!\bSt\.)(?<!\bNo\.)"
                    r"(?<!\bvs\.)(?<=[.!?])\s+(?=[\"'“(*_]*[A-Z0-9])")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_BULLET = re.compile(r"^\s*(?:(?:[-*+]|\d{1,2}[.)]|>)\s+)+(?:\[[ xX]\]\s+)?")
_LABEL = re.compile(r"^[*_]{0,2}[A-Za-z][\w /&()-]{0,40}?[*_]{0,2}\s*:[*_]{0,2}\s+\S")
_NOT_NAMES = frozenset("""a an the this that these those it its they their we our he she his her you your i on in at by as of for from
    to with after before during while when where who what why how if since once both each all some any no not and or but so there here
    please today yesterday tomorrow""".split())

_ONE_LINE = re.compile(rf"^(?P<who>{NAME})(?:\s*\(\s*(?P<alias>{CODE})\s*\))?\s*(?:[:\u2013\u2014]|\s-)\s+(?P<items>.+)$")
_PERIOD = frozenset("day week month quarter year time morning afternoon note document page section list table call meeting email is was means".split())
_THIS = re.compile(rf"^(?:(?:this|that)\s+(?P<noun>[a-z]+)|(?:the|our)\s+{_OWN}|it|they)(?P<own>['’]s)?\s+", re.I)
_OF = re.compile(rf"^(?:(?:[Tt]he|[Oo]ur)\s+)?(?P<attr>[A-Za-z][\w/-]*(?:\s+[a-z][\w/-]*){{0,3}}?)\s+(?:of|for|at)\s+(?:(?:this|the)\s+{_OWN}|(?P<who>{NAME}))\s+(?={_BE}\b|{_SHIFT}\b)")
_OWNED = re.compile(rf"^(?:(?P<who>{NAME})['’]s?|[Ii]ts|[Tt]heir|[Tt]he|[Oo]ur)\s+(?P<attr>{_ATTR})\s+(?={_BE}\b|{_SHIFT}\b)")
_NAMED = re.compile(rf"^(?:(?:[Tt]he|[Oo]ur)\s+(?:{_OWN}\s+)?)?(?P<who>{NAME})(?:\s+(?P<noun>{_OWN}))?(?:\s*\([^)]*\)|\s*,\s(?P<is>[^,]*),)?\s+(?=(?:[a-z]+ly\s+)?{_VERB}\b)")
_BARE = re.compile(rf"^(?P<attr>[A-Z][a-z]+(?:\s+[a-z][\w/-]*){{0,3}}?)\s+(?={_BE}\b|{_SHIFT}\b)")
_IMPLIED = re.compile(rf"^(?:{_SHIFT}|{_DEAL}|{_STATE}|{_DUE})\b", re.I)

_ATTR_VALUE = re.compile(rf"^(?:{_BE}\s+(?:set\s+(?:to|at)\s+)?|(?:{_BE}\s+)?{_SHIFT}\s+(?:from\s+.+?\s+)?(?:to|at)\s+)(?:(?:in|at|on)\s+)?{_VAL}")
_TO = re.compile(rf"^(?:{_BE}\s+)?(?P<verb>{_SHIFT})(?:\s+(?:its|their|the|his|her)\s+(?P<attr>{_ATTR}))?(?:\s+from\s+.+?)?\s+(?:on)?to\s+{_VAL}")
_KIND = re.compile(rf"^(?:{_BE}|joined as)\s+(?:an?|our|one of our|another)\s+(?P<np>[\w$&/-]+(?:\s+[\w$&/-]+){{0,5}}?){_STOP_AT}")
_ROLE = re.compile(rf"^(?:{_BE}|serves as|t(?:ook|akes) over as)\s+(?:the\s+|an?\s+|our\s+)?(?P<role>{_ATTR})\s+(?:of|for|on|at)\s+(?:the\s+)?(?:this\s+{_OWN}|(?P<whom>{NAME}))")
_HOLDS = re.compile(rf"^(?P<verb>{_HOLD}|t(?:ook|akes) over)\s+(?:the\s+)?(?:this\s+{_OWN}|(?P<whom>{NAME}(?:(?:,\s+(?:and\s+)?|\s+and\s+){NAME})*))")
_PLACED = re.compile(rf"\b(?P<how>based|located|headquartered|operates|sits|falls|is|are|and|client|customer|account|company|,)\s+(?:out of|in|within)\s+(?P<np>(?:the\s+)?[A-Z0-9][\w&-]*(?:\s+[A-Z0-9][\w&-]*)*(?:\s+[a-z]+)?){_STOP_AT}")
_UNDER = re.compile(rf"\b(?:on|under|at|in|with|uses?|holds?|has|have)\s+(?:the\s+|an?\s+|our\s+)?(?P<np>[A-Z0-9][\w&-]*(?:\s+[A-Z0-9][\w&-]*)*\s+[a-z][\w-]*(?:\s+[a-z][\w-]*)?){_STOP_AT}")
_BY = re.compile(rf"\b(?P<how>[a-z]+ed|run|led|overseen)\s+by\s+(?P<who>{NAME})")
_WITH = re.compile(rf"\b(?P<how>assigned|reports|belongs|allocated)\s+to\s+(?P<who>{NAME})")
_MONEY = re.compile(rf"\b(?P<verb>[a-z]+)\s+(?:(?:an?|the|its|about|around|roughly|approximately|over|for|of|at|worth)\s+)*(?P<sum>{AMOUNT})"
                    rf"(?P<np>(?:[ -](?!(?:and|or|in|on|with|for|from|to|at|by|of|as|which|that|but|after|since|when|because)\b)[a-z][\w-]*){{0,4}})")
_WORTH = re.compile(rf"\b(?:an?|the|its)\s+(?P<np>[a-z][\w-]*(?:\s+[a-z][\w-]*){{0,3}}?)\s+(?:worth|of|for|at|valued at|totaling)\s+(?P<sum>{AMOUNT})")
_IS_STATE = re.compile(rf"^(?:{_BE}\s+|went\s+)?(?:marked\s+(?:as\s+)?)?(?P<state>{_STATE})(?=\s*$|\s*[,;.(]|\s+(?:and|after|because|since|by|due|while|when)\b)", re.I)
_DUE_ON = re.compile(rf"^(?:{_BE}\s+)?(?P<verb>{_DUE}|due|up for renewal|scheduled)\s+(?:on|in|at|for)?\s*(?P<day>{WHEN})", re.I)
_IS_DAY = re.compile(rf"^(?:{_BE}|{_SHIFT}\s+to)\s+(?:set\s+for\s+|due\s+|on\s+|in\s+)?(?P<day>{WHEN})", re.I)

_CUE = r"(?:code ?name|nickname|alias|short ?hand|short name|former name|trading name)"
_ID = r"(?:code|id|number|no\.?|ticker(?: symbol)?|symbol|ref(?:erence)?|key|handle)"
_ALIAS = [
    re.compile(rf"(?P<who>{NAME})\s*\(\s*(?:[A-Za-z .]+?[:\s]\s*)?(?P<alias>{CODE})\s*\)"),
    re.compile(rf"^(?:[A-Za-z]+\s+)?(?:{_ID}\s+)?(?P<alias>{CODE})\s*(?:[:=|\u2013\u2014]|-\s|\bis\b|\bbelongs to\b|\brefers to\b|\bmeans\b|\bstands for\b|\bmaps to\b)"
               rf"\s*(?:the\s+)?(?:{_ID}\s+(?:of|for)\s+)?(?P<who>{NAME})[.\s]*$"),
    re.compile(rf"(?P<who>{NAME})(?:['’]s)?[^.;]{{0,30}}?\b{_ID}\s*(?:is|was|of|:|=)?\s*(?P<alias>{CODE})\b"),
    re.compile(rf"(?P<who>{NAME})(?:['’]s)?[^.;]{{0,30}}?\b(?:{_CUE}\s*(?:is|was|of|:|=)?|(?:known|referred to)(?: \w+)? as|goes by|called|dubbed|nicknamed|code-?named)"
               rf"\s*[\"“'*_]*(?P<alias>{NAME})"),
]


_NAMING = re.compile(rf"{_CUE}|(?:known|referred to)(?: \w+)? as|goes by|called|dubbed|named")
_CODES = re.compile(rf"\b{CODE}\b")


def day_of(text, year=""):
    """The first day, month or quarter in text as YYYY, YYYY-MM or YYYY-MM-DD; a bare quarter takes year."""
    found = re.search(WHEN, text, re.I)
    if found is None:
        return ""
    said = found[0]
    own = re.search(_YEAR, said)
    if quarter := re.match(r"Q([1-4])", said, re.I):
        year = own[0] if own else year
        return f"{year}-{int(quarter[1]) * 3 - 2:02d}" if year else ""
    if re.match(_YEAR, said):
        return note_date(said)
    month = next(n for n, m in enumerate(_MONTHS, 1) if m[:3] == re.search(r"[A-Za-z]{3}(?=[A-Za-z.]*[\s,])", said)[0].lower())
    day = re.search(r"(?<!\d)(\d{1,2})(?!\d)", said)
    return f"{own[0]}-{month:02d}" + (f"-{int(day[1]):02d}" if day and 0 < int(day[1]) < 32 else "")


def _tidy(text):
    return re.sub(r"^(?:the|an?|our|its|their)\s+", "", text.strip(" \t.*_\"'“”`"), flags=re.I)


def phrase(text):
    """(attribute, value) of a noun phrase: `Gold tier` and `tier 2` name both, `Gold` only the value."""
    words = re.sub(r"(?<=[A-Za-z0-9])-(?=(?:tier|level|plan|grade|class|priority|stage)\b)", " ", _tidy(text)).split()
    marked = [bool(re.match(r"[A-Z0-9$€£]", w)) for w in words]
    if not words or not any(marked) or all(marked):
        return "", " ".join(words)
    first, last = marked.index(True), len(marked) - marked[::-1].index(True)
    if last < len(words):
        return " ".join(words[last:]).lower(), " ".join(words[:last])
    return " ".join(words[:first]).lower(), " ".join(words[first:])


def _sentences(note):
    """(line number, headings around it, sentence) for every sentence outside frontmatter, code, tables and fields."""
    lines, fence, heads, held, at = note.lines, None, [], [], 0

    def flush():
        text = " ".join(" ".join(part for _, part in held).split())
        starts, size = [], 0
        for number, part in held:
            starts.append((size, number))
            size += len(" ".join(part.split())) + 1
        around, place = (*[h for _, h in reversed(heads)], note.title or ""), 0
        for sentence in _SPLIT.split(text) if text else ():
            place = text.find(sentence, place)
            yield next(n for s, n in reversed(starts) if s <= place), around, sentence
        held.clear()

    if lines and lines[0].strip() == "---":
        at = next((n + 1 for n, line in enumerate(lines[1:], 1) if line.strip() in ("---", "...")), 0)
    for number in range(at, len(lines)):
        line = lines[number]
        mark = _FENCE.match(line)
        if fence or mark:
            yield from flush()
            fence = (None if mark and mark[1] == fence else fence) if fence else mark[1]
            continue
        head = _HEADING.match(line) if line.startswith("#") else None
        bullet = _BULLET.match(line)
        if head or bullet or not line.strip() or line.lstrip().startswith("|"):
            yield from flush()
        if head:
            heads = [h for h in heads if h[0] < len(head[1])] + [(len(head[1]), head[2])]
        elif line.strip() and not line.lstrip().startswith("|") and MARK not in line:
            body = line[bullet.end():] if bullet else line.strip()
            if _LABEL.match(body) and not one_line(body) and not _NOT.search(body) and len(body.split()) <= 14 and not _LEAD.match(body):
                yield from flush()
                continue
            held.append((number + 1, body))
    yield from flush()


def _subject(text, dated):
    """(who, attribute, whether who may itself be the attribute, the rest) or None."""
    if found := _THIS.match(text):
        rest = text[found.end():]
        if found["own"]:
            attr = re.match(rf"({_ATTR})\s+(?={_BE}\b|{_SHIFT}\b)", rest)
            return ("", attr[1], False, rest[attr.end():]) if attr else None
        return "", "", False, rest
    if (found := _OF.match(text)) and found["attr"].split()[0].lower() not in _NOT_NAMES:
        return found["who"] or "", found["attr"].lower(), False, text[found.end():]
    if found := _OWNED.match(text):
        who = found["who"] or ""
        if not who or who[:1].isupper():
            return who, found["attr"].lower(), False, text[found.end():]
    if (found := _NAMED.match(text)) and found["who"].split()[0].lower() not in _NOT_NAMES:
        apart = f"is {found['is']}, " if re.match(r"(?:an?|our)\s", found["is"] or "") else ""
        return found["who"], "", " " not in found["who"], apart + text[found.end():]
    if (found := _BARE.match(text)) and found["attr"].split()[0].lower() not in _NOT_NAMES:
        return "", found["attr"].lower(), False, text[found.end():]
    if dated and _IMPLIED.match(text):
        return "", "", False, text[:1].lower() + text[1:]
    return None


def _values(rest, attr):
    """[(sort, field, value, guess, whom)] for what one predicate states."""
    found = []

    def put(field, value, guess="", sort="value", whom=None):
        value = _tidy(value)
        if value and len(value.split()) <= 6:
            found.append((sort, field, value, guess, whom))

    if attr:
        if match := _IS_DAY.match(rest):
            put(attr, day_of(match["day"]) or match["day"])
        elif match := _ATTR_VALUE.match(rest):
            put(attr, match[1])
        return found
    first, *more = _CLAUSE.split(rest)
    if more:
        return [value for clause in (first, *more) for value in _values(clause, "")]
    if match := _DUE_ON.match(rest):
        put({"up for renewal": "renewal", "due": "due date"}.get(match["verb"].lower(), match["verb"].lower()), day_of(match["day"]))
        rest = rest[match.end():]
    if match := _HOLDS.match(rest):
        taken = match["verb"].endswith("over")
        field = {"runs": "run by", "leads": "led by", "oversees": "overseen by"}.get(match["verb"], match["verb"][:-1].rstrip("e") + "ed by")
        for whom in re.split(r",\s+(?:and\s+)?|\s+and\s+", match["whom"]) if match["whom"] else [""]:
            found.append(("held", "" if taken else field, "", "managed by", whom))
        return found
    if match := _ROLE.match(rest):
        found.append(("held", match["role"].lower(), "", "", match["whom"] or ""))
        return found
    if match := _TO.match(rest):
        field, value = phrase(match[3])
        put(match["attr"] or field, value, match["verb"])
    if match := _KIND.match(rest):
        words = match["np"].split()
        found.append(("kind", "", words[-1].lower(), "", None))
        if len(words) > 1:
            put(*phrase(" ".join(words[:-1])), words[-1].lower())
    if match := _IS_STATE.match(rest):
        put("status", match["state"].lower())
    for match in _PLACED.finditer(rest):
        field, value = phrase(match["np"])
        put(field, value, "location")
    for match in _UNDER.finditer(rest):
        field, value = phrase(match["np"])
        if field and not re.fullmatch(AMOUNT, value) and match.start() not in {m.start("np") for m in _PLACED.finditer(rest)}:
            put(field, value)
    for pattern in (_BY, _WITH):
        for match in pattern.finditer(rest):
            put(f"{match['how']} {'by' if pattern is _BY else 'to'}", match["who"])
    for pattern in (_WORTH, _MONEY):
        for match in pattern.finditer(rest) if not any(f[0] == "event" for f in found) else ():
            unit = match["np"].strip(" -").lower()
            verb = match["verb"] if pattern is _MONEY else ""
            if re.match(rf"{_YEAR}$", match["sum"]) or not unit and (verb in ("to", "from", "by", "than") or not re.match(r"[$€£]", match["sum"])):
                continue
            per = re.match(r"(?:per|a|an|each|every)\s+(\w+)", unit)
            put(f"{verb} per {per[1]}" if per else unit or verb, match["sum"], sort="event" if re.match(rf"{_DEAL}\b", rest) and unit and not per else "value")
    return list({f[:3] + f[4:]: f for f in reversed(found)}.values())[::-1]


def unsure(text):
    """Whether text denies, plans, guesses or repeats what someone said, so it cannot settle a question by itself."""
    return bool(_UNSURE.search(text) or _HEARSAY.search(text))


def one_line(text):
    """(name, code, [(field, value)], day) of a compact record such as `Acme Labs (AC-4): region West, 40 seats, as of
    2025-02-01`, or None when fewer than two of its parts name an attribute and a value."""
    match = _ONE_LINE.match(text.strip().rstrip("."))
    if match is None:
        return None
    parts, day, pairs = re.split(r"[,;]\s+", match["items"]), "", []
    for part in parts:
        if dated := re.fullmatch(rf"(?:as of|since|from|updated|effective)\s+({WHEN})", part, re.I):
            day = day_of(dated[1])
        elif all(phrase(part)) and len(part.split()) <= 6:
            pairs.append(phrase(part))
    return (match["who"], match["alias"] or "", pairs, day) if len(pairs) > 1 and len(pairs) * 2 > len(parts) else None


def read(note):
    """Every Said of a note, in order."""
    out = []
    for line, home, sentence in _sentences(note):
        if sentence.rstrip(" *_)\"'").endswith("?"):
            continue
        text = sentence.replace("**", "").replace("__", "").strip()
        quote = " ".join(sentence.split())

        def say(sort, who, field="", value="", guess="", date=""):
            out.append(Said(sort, who.rstrip("."), home, field, value.rstrip("."), guess, date, line, quote))

        if cues := _NAMING.search(text) or _CODES.search(text):
            for pattern in _ALIAS[3:] if cues.re is _NAMING else _ALIAS[:3]:
                if (match := pattern.search(text)) and match["who"].split()[0].lower() not in _NOT_NAMES and match["who"] != match["alias"]:
                    say("alias", match["who"], value=match["alias"])
                    break
        if compact := one_line(text):
            who, alias, pairs, day = compact
            for sort, field, value in [("alias", "", alias)] * bool(alias) + [("value", *pair) for pair in pairs]:
                say(sort, who, field, value, date=day)
            continue
        year = (note.date or day_of(" ".join(home)))[:4]
        lead = _LEAD.match(text)
        old = _NOT.search(text) if not _UNSURE.search(_NOT.sub("", text)) else None
        if old:
            text = _FIX.sub("", text[:old.start()])
            lead = _LEAD.match(text)
        body = text[lead.end():] if lead else text
        date = day_of(lead[1], year) if lead else ""
        if mid := _MID.search(body):
            date = date or day_of(mid["day"], year)
            body = body[:mid.start()] + body[mid.end():]
        body = _ADVERBS.sub("", body)
        body = re.sub(r"\b(?:has|have|had) been\b", "is", body)
        body = re.sub(rf"\b(?:has|have|had)\s+(?={_SHIFT}\b|{_DEAL}\b|{_STATE}\b)", "", body).rstrip(" .!")
        body = _MOVED.sub(lambda m: f"{m['what']} {m['verb']} ", body)
        held = _subject(body, bool(lead))
        if held is None:
            if date:
                say("said", next((m[0] for m in [re.match(NAME, body)] if m and m[0].split()[0].lower() not in _NOT_NAMES), ""), date=date)
            continue
        who, attr, either, rest = held
        noun = next((m["noun"] for m in (_THIS.match(body), _NAMED.match(body)) if m and m["noun"]), "").lower()
        if noun and noun not in _PERIOD:
            say("kind", who, value=noun)
        elif named := re.search(rf"\bthis\s+({_OWN})\b", body):
            say("kind", "", value=named[1])
        due = _DUE_ON.match(rest) or (attr and _IS_DAY.match(rest))
        if inner := _INNER.search(rest, due.end() if due else 0):
            date = date or day_of(inner[0], year)
            rest = (rest[:inner.start()] + rest[inner.end():]).strip()
        if date:
            say("said", who, attr, date=date)
        if unsure(text) or (re.search(r"\d|Q[1-4]", text) and _SPAN.search(text)):
            say("doubt", who, date=date)
            continue
        if re.match(r"(?:was|were|had)\b", rest) and not date and not re.match(rf"(?:was|were)\s+{_SHIFT}\b", rest):
            continue
        if either and who.isalpha() and (match := _ATTR_VALUE.match(rest)):
            say("either", who, who.lower(), _tidy(match[1]), date=date)
        stated = _values(rest, attr)
        if old and len(stated) == 1 and stated[0][0] == "value":
            say("wrong", who, stated[0][1], _tidy(old["old"]), date=date)
        for sort, field, value, guess, whom in stated:
            if sort == "held":
                if who:
                    say("value", whom, field, who, guess, date)
            else:
                say(sort, who, field, value, guess, date)
    return out
