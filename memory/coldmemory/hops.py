"""Join unlinked notes: from a name in the question, through the names its current lines add, to the lines that answer.

Every step reads live lines that hold the whole name. A line that a newer one replaced is never followed or quoted."""

import heapq
import math
import re
from collections import namedtuple
from functools import lru_cache
from itertools import takewhile

from .ingest import meta_line, note_date

LINKS = 2
MAX_NOTES = 32
MAX_NAMES = 5
LIST = 3
MAX_VISITS = 24
MAX_FACTS = 3
ACCEPT = 0.3
SURE = 0.5

_CAPS = r"[A-Z][^\W_]*(?:-[^\W_]+)*"
_NAME = re.compile(rf"(?<![\w-]){_CAPS}(?: (?:& )?(?:{_CAPS}|\d+(?:\.\d+)*[^\W_]*))*(?:(?<=\d)|(?![\w-]))")
_CODE = re.compile(r"(?<![\w./-])[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+(?![\w/-])")
_NUMBER = re.compile(r"(?<![\w.,])[$€£]?\d[\d.,:]*\w*%?")
_MARKER = re.compile(r"^\s*(?:(?:[-*+>|]|\d+[.)])\s+)*")
_DAY = re.compile(r"\b(?:19|20)\d\d-\d\d-\d\d\b")
_WORD = re.compile(r"[a-z0-9]+")
_ENDS = re.compile(r"[.!?:;|]\W*$")
_BLOCK = re.compile(r"\s*(?:[-*+>|#]|\d+[.)]\s|```)")
_CHANGE = re.compile(r"\b(?:now|no longer|anymore|any more|chang\w+|switch\w+|mov(?:ed|ing)|migrat\w+|replac\w+|instead|"
                     r"updated|raised|lowered|up from|down from|took|taken|handed|reassigned|transferred|upgraded|"
                     r"downgraded|relocated|left|dropped|cancel\w+|stopped|ended|as of|new)\b", re.I)
_ENDED = re.compile(r"\b(?:no longer|stopped|ceased|anymore|any more)\b", re.I)
_FROM = re.compile(r"\bfrom (?:the |its |their |our )?$", re.I)
_TO = re.compile(r"^[^.;]*?\b(?:to|into|onto)\b", re.I)
_WAS = re.compile(r"\b(?:instead of|rather than|not|no longer(?: \w+){0,2}|replac(?:ed|es|ing)|off(?: of)?|left|"
                  r"out of|away from|was|were|formerly|previously|dropped|dropping|cancel(?:l?ed|l?ing)|quit|ended|"
                  r"stopped(?: \w+)?|sold by|retired) (?:the |its |their |our )?$", re.I)
_GONE = re.compile(r"^(?: (?!(?:was|is|were|are|has|had)\b)\w+)? (?:ended|expired|is gone|no longer|used to|was (?:dropped|retired)|"
                   r"passed|handed|gave|sold)\b", re.I)
_NOT_NAMES = frozenset("""a an and are as at for from he her his how i if in is it its my no not of on or our she that the
their there they this to under was we were what when where which who why will with you your january february march april
may june july august september october november december monday tuesday wednesday thursday friday saturday sunday jan feb
mar apr jun jul aug sep sept oct nov dec mon tue wed thu fri sat sun dr mr mrs ms""".split())


class Line(namedtuple("Line", "key section text context day names")):
    """One statement of one note. Two lines are equal only when they are the same one."""

    __slots__ = ()
    __eq__, __hash__ = object.__eq__, object.__hash__


Fact = namedtuple("Fact", "line name found")
Trail = namedtuple("Trail", "facts names found weight replaced")


@lru_cache(maxsize=1 << 12)
def _phrase(name):
    """Matches the whole name. One capitalized word must keep its case, so Storage is not every use of storage."""
    flags = 0 if " " not in name and name[:1].isupper() else re.I
    return re.compile(r"(?<![\w-])" + r"\s+".join(map(re.escape, name.split())) + r"(?!\w|-\w)", flags)


def _alone(name, text, names):
    """Whether the text names `name` outside every longer name it holds, so Cold is not found in Cold Chain Rules."""
    phrase = _phrase(name)
    if name in names:
        return True
    for longer in sorted(names, key=len, reverse=True):
        if phrase.search(longer):
            text = _phrase(longer).sub(" ", text)
    return bool(phrase.search(text))


def names_in(text):
    """{name: True when it may only be a sentence's first word} for the capitalized names and dashed codes in text."""
    text = _MARKER.sub("", text)
    text = text[_DAY.match(text).end():].lstrip(" :-") if _DAY.match(text) else text
    found = []
    for match in _NAME.finditer(text):
        words = match.group().split()
        starts = not text[:match.start()].strip() or text[:match.start()].rstrip()[-1] in ".!?:"
        while words and words[0].lower() in _NOT_NAMES:
            words, starts = words[1:], False
        if not words or not any(w[0].isupper() for w in words):
            continue
        if starts and len(words) == 1 and text[match.end():].startswith(":"):
            continue
        found.append((match.end() - len(" ".join(words)), " ".join(words), starts and len(words) == 1 and words[0].isalpha()))
        if starts and len(words) > 1 and words[1][0].isupper():
            found.append((match.end(), " ".join(words[1:]), True))
    found += [(match.start(), match.group(), False) for match in _CODE.finditer(text)]
    names = {}
    for _, name, unsure in sorted(found, key=lambda f: f[0]):
        names.setdefault(name, unsure)
    return names


def numbers(line):
    """The numbers a line states, outside its names and dates."""
    text = _DAY.sub(" ", line.text)
    for name in sorted(line.names, key=len, reverse=True):
        text = text.replace(name, " ")
    return _NUMBER.findall(text)


def _past(text, name):
    """True when every mention of name in text says it is no longer so, as in "moved from NAME to another"."""
    spots = list(_phrase(name).finditer(text))
    return bool(spots) and all(_WAS.search(text[:m.start()]) or _GONE.match(text[m.end():]) or _ENDED.search(text[:m.start()])
                               or _FROM.search(text[:m.start()]) and (_TO.match(text[m.end():])
                                                                      or _CHANGE.search(text[:m.start()]))
                               for m in spots)


def _sentences(text):
    """Sentences of text. A short capitalized word with a dot, such as Dr. or St., does not end one."""
    parts = []
    for part in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", text.strip()):
        if parts and re.search(r"(?:^|\s)(?:[A-Z][a-z]{0,2}|[A-Z])\.$", parts[-1]):
            parts[-1] += " " + part
        else:
            parts.append(part)
    return [p for p in parts if p]


def _lines(note):
    """The note's statements. A wrapped sentence is one statement; a long paragraph is one statement per sentence."""
    lines, out = note.lines, []
    for begin, heading, end in note.sections:
        context = f"{note.title}\n{heading}" if heading != note.title else note.title
        number, header = begin, ""
        while number < end:
            first, text = number, lines[number]
            number += 1
            if not text.strip() or text.startswith("#") or meta_line(text):
                continue
            if text.lstrip().startswith("|"):
                header = header or text
            else:
                header = ""
                while (number < end and lines[number].strip() and not _ENDS.search(text)
                       and not _BLOCK.match(lines[number])):
                    text += " " + lines[number].strip()
                    number += 1
            said = _DAY.search(text)
            day = said[0] if said else note_date(heading) or note.date
            for part in _sentences(text):
                out.append(Line(note.key, (first, heading, number), part, f"{context}\n{header}", day, names_in(part)))
    return out


class Finder:
    """Follows names for one question. `terms` splits text into search words the way the index does."""

    def __init__(self, engine, query, terms):
        self.engine, self.query, self.terms = engine, query, terms
        self.notes, self.index = engine.corpus.notes, engine._disk_index
        self.asked = set(terms(query))
        self.ids, self.lines, self.words, self.given, self.best, self.known, self.replaced = {}, {}, {}, {}, {}, {}, {}
        self.visits = 0
        self.rest_words = {}
        self.weights = {}
        self.weights = {t: engine._idf(t) for t in self.asked if self.index.term_df(t)}

    def weight(self, found):
        return math.fsum(self.weights.get(t, 0.0) for t in found)

    def holding(self, term):
        if term not in self.ids:
            row = self.index.term_row(term)
            self.ids[term] = set(self.index._uint32_pair(row[3], row[2])[0]) if row is not None and row[2] else set()
        return self.ids[term]

    def note_ids(self, name):
        words = [self.holding(t) for t in dict.fromkeys(self.terms(name))]
        return set.intersection(*sorted(words, key=len)) if words else set()

    def promise(self, name, left, via=None):
        """The most question weight that one current line about the name holds. Notes are checked first, so a name
        whose notes hold none of it is never read. The best two lines are kept, so skipping `via` costs no reread."""
        if not any(number in self.holding(t) for number in self.note_ids(name) for t in left):
            return 0.0
        key = name, frozenset(left)
        if key not in self.best:
            weighed = ((self.weight(self.said(line) & left), line) for line in self.about(name, left))
            self.best[key] = heapq.nlargest(2, weighed, key=lambda pair: pair[0])
        return next((weight for weight, line in self.best[key] if line is not via), 0.0)

    def about(self, name, left):
        """Current lines that hold the name, or sit in a note or section titled with it, and that no newer line
        replaced."""
        if name in self.known:
            return self.known[name]
        ids, phrase, found = self.note_ids(name), _phrase(name), []
        if len(ids) > MAX_NOTES:
            ranked = [h.key for h in self.engine.search(name, MAX_NOTES // 2, per_note=1)[0]]
            first = sorted(ids, key=lambda n: -self.weight(t for t in left if n in self.holding(t)))[:MAX_NOTES // 2]
            keys = list(dict.fromkeys([*ranked, *map(self.index.get_key, first)]))
        else:
            keys = [self.index.get_key(n) for n in sorted(ids)]
        for key in keys:
            if not self.engine.corpus.has(key) or self.notes[key].stale:
                continue
            if key not in self.lines:
                self.lines[key] = _lines(self.notes[key])
            lines = self.lines[key]
            found += [lines[at] for at in self.maybe(key, name)
                      if _alone(name, lines[at].text, lines[at].names) or phrase.search(lines[at].context)]
        self.known[name] = self.current(name, found)
        return self.known[name]

    def maybe(self, key, name):
        """Positions of the note's lines that may hold the name, in order. An ASCII line, with its context, that lacks
        one of an ASCII name's words cannot match it, so a long note is not read again for each name it holds."""
        lines = self.lines[key]
        if key not in self.words:
            words, held, other = {}, {}, set()
            for at, line in enumerate(lines):
                for each in line.names:
                    held.setdefault(each, set()).add(at)
                text = f"{line.text}\n{line.context}"
                if text.isascii():
                    for word in _WORD.findall(text.lower()):
                        words.setdefault(word, set()).add(at)
                else:
                    other.add(at)
            self.words[key] = words, held, other
        words, held, other = self.words[key]
        parts = _WORD.findall(name.lower())
        if not parts or not name.isascii():
            return range(len(lines))
        return sorted(set.intersection(*(words.get(p, set()) for p in parts)) | held.get(name, set()) | other)

    def current(self, name, lines):
        """Drop every line that a newer line about the same name replaced. A new line only replaces an old one holding
        a value it calls past, and an ASCII line can only call past a value whose last word it holds, so each new line
        reads just the old lines holding such a value."""
        gone = set()
        values = [[v for v in (*old.names, *numbers(old)) if v != name] for old in lines]
        holders, ends = {}, {}
        for at, held in enumerate(values):
            for value in held:
                holders.setdefault(value, set()).add(at)
        for value in holders:
            words = _WORD.findall(value.lower()) if value.isascii() else []
            ends.setdefault(words[-1] if words else None, []).append(value)
        for new in lines:
            if not _CHANGE.search(new.text) or not _phrase(name).search(f"{new.text}\n{new.context}"):
                continue
            olds = range(len(lines))
            if new.text.isascii():
                maybe = (v for word in {*_WORD.findall(new.text.lower()), None} for v in ends.get(word, ()))
                olds = sorted({at for v in maybe if _past(new.text, v) for at in holders[v]})
            for at in olds:
                old = lines[at]
                if old is new or old.day and new.day and old.day > new.day or not (
                        old.day and new.day and old.day < new.day or not _CHANGE.search(old.text) or
                        old.key == new.key and old.section < new.section):
                    continue
                said = [v for v in values[at] if _past(new.text, v)]
                if any(not _past(old.text, v) for v in said) and (
                        not _past(new.text, name) and (set(said) & set(old.names) or self.same_fact(name, old, new))):
                    gone.add(old)
                    self.replaced[old] = new
        rest = [line for line in lines if line not in gone]
        firsts = [line for line in rest if line.day and next(iter(line.names), None) == name
                  and len(self.values(name, line)) == 1]
        peers = {}
        for line in rest if len(firsts) > 1 else ():
            if len(given := self.values(name, line)) == 1:
                peers.setdefault((line.day, line.key), set()).add(given)
        newest = sorted(firsts, key=lambda n: n.day, reverse=True)
        for old in firsts:
            new = next((n for n in takewhile(lambda n: n.day > old.day, newest) if self.restates(name, old, n, peers)),
                       None)
            if new is not None:
                gone.add(old)
                self.replaced[old] = new
        return [line for line in rest if line not in gone]

    def rest(self, name, line):
        """The words of a line without the name, other names, numbers and dates."""
        if (name, line) not in self.rest_words:
            text = _DAY.sub(" ", line.text)
            for value in sorted([name, *line.names, *_NUMBER.findall(text)], key=len, reverse=True):
                text = text.replace(value, " ")
            self.rest_words[name, line] = set(self.terms(text))
        return self.rest_words[name, line]

    def same_fact(self, name, a, b):
        left, right = self.rest(name, a), self.rest(name, b)
        return len(left & right) * 2 >= max(1, min(len(left), len(right)))

    def values(self, name, line):
        """What the line says about the name: the other names it gives, else its numbers. Names the question uses
        are not answers."""
        if (name, line) not in self.given:
            self.given[name, line] = frozenset(v for v in line.names if v != name and not _past(line.text, v)
                                               and not set(self.terms(v)) <= self.asked) or frozenset(numbers(line))
        return self.given[name, line]

    def restates(self, name, old, new, peers):
        """True when a later dated line gives one other value for what `old` says about the name. A name that holds
        several such values at once, such as a team with many projects, keeps them all: `peers` holds the single
        values each (day, note) gives."""
        if not (old.day and new.day and old.day < new.day and next(iter(old.names), None) == name
                and next(iter(new.names), None) == name):
            return False
        was, now = self.values(name, old), self.values(name, new)
        if len(was) != 1 or len(now) != 1 or was == now:
            return False
        (a,), (b,) = was, now
        alike = set(a.lower().split()) & set(b.lower().split())
        left, right = self.rest(name, old), self.rest(name, new)
        if not alike and not (left and right and len(left & right) * 2 >= len(left | right)):
            return False
        return len(peers.get((old.day, old.key), ())) <= 1 or old.key == new.key

    def said(self, line):
        return self.asked & set(self.terms(f"{line.text}\n{line.context}"))

    def land(self, name, left):
        """Up to MAX_FACTS lines about the name that together hold the most of the question words in `left`."""
        pool = [(line, self.said(line) & left) for line in self.about(name, left) if not _past(line.text, name)]
        pool = [(line, found) for line, found in pool if found]
        facts, covered = [], set()
        while pool and len(facts) < MAX_FACTS:
            line, found = max(pool, key=lambda p: (round(self.weight(p[1] - covered), 6), bool(self.values(name, p[0])),
                                                   p[0].day, -len(p[0].text)))
            if not found - covered:
                break
            for other, held in pool:
                if (other is not line and held == found and other.day and line.day and other.day < line.day
                        and self.same_fact(name, other, line)):
                    self.replaced[other] = line
            facts.append(Fact(line, name, found))
            covered |= found
        return facts

    def explore(self, name, left, links, seen):
        """The best trail that starts at `name`, or None."""
        self.visits += 1
        own = self.land(name, left)
        covered = set().union(*(f.found for f in own))
        best = Trail(own, [name], covered, self.weight(covered), {}) if own else None
        if not links or not left - covered or self.visits >= MAX_VISITS:
            return best
        return self.follow(name, left, links, seen, best, own)

    def follow(self, name, left, links, seen, best, own):
        options = {}
        for order, line in enumerate(self.about(name, left)):
            if line.text.count("[[") >= LIST:
                continue
            for other, unsure in line.names.items():
                if any(other != longer and _phrase(other).search(longer) for longer in line.names):
                    continue
                if (other in seen or _phrase(name).search(other) or set(self.terms(other)) <= self.asked
                        or _past(line.text, other) or _past(line.text, name)):
                    continue
                if any(set(self.terms(other)) & set(self.terms(s)) and not _phrase(s).search(other) for s in seen):
                    continue
                if line not in self.about(other, left):
                    continue
                hope = self.promise(other, left, line)
                rank = (-hope, unsure, -len(self.said(line) & left), order)
                if (links > 1 or hope) and (other not in options or rank < options[other][0]):
                    options[other] = rank, line
        ranked = sorted(options.items(), key=lambda o: o[1][0])
        if len(ranked) > 1:
            (top, first), (next_, second) = ranked[0][1], ranked[1][1]
            if top[0] == next_[0] < 0 and first is second:
                return best
            if top[0] == next_[0] < 0 and self.same_fact(name, first, second):
                tied = [(o, line) for o, (rank, line) in ranked if rank[0] == top[0] and self.same_fact(name, first, line)]
                days = [line.day for _, line in tied]
                if not all(days) or len(set(days)) < len(days):
                    return best
                newest = max(tied, key=lambda t: t[1].day)
                for _, line in tied:
                    if line is not newest[1]:
                        self.replaced[line] = newest[1]
                ranked = [r for r in ranked if r[0] == newest[0] or r[1][1] not in {line for _, line in tied}]
        trails = []
        for other, (_, line) in ranked[:MAX_NAMES]:
            if self.visits >= MAX_VISITS:
                break
            after = self.explore(other, left - self.said(line), links - 1, {*seen, other})
            if after is None:
                continue
            found = after.found | self.said(line) & left
            extra = [f for f in own if f.found - found and f.line is not line]
            found = found.union(*(f.found for f in extra))
            trails.append(Trail([Fact(line, name, set()), *after.facts, *extra], [name, *after.names], found,
                                self.weight(found), {}))
        for trail in trails:
            link = trail.facts[0].line
            if best is None or trail.weight > best.weight + 1e-9 or (
                    len(best.names) > 1 and abs(trail.weight - best.weight) < 1e-9
                    and self.newer(name, best.facts[0].line, link)):
                best = trail
        return best

    def newer(self, name, old, new):
        if old.day and new.day and old.day < new.day:
            self.replaced[old] = new
            return True
        return False

    def subjects(self, hits):
        """Names the question uses that current notes hold, longest first."""
        found = dict.fromkeys(n for n, unsure in names_in(self.query).items() if not unsure)
        for hit in hits:
            if not self.engine.corpus.has(hit.key) or self.notes[hit.key].stale:
                continue
            if hit.key not in self.lines:
                self.lines[hit.key] = _lines(self.notes[hit.key])
            for line in self.lines[hit.key]:
                found.update((n, None) for n, unsure in line.names.items() if not unsure and n.lower() in self.query.lower()
                             and re.search(_phrase(n).pattern, self.query, re.I))
        if not found:
            words = re.findall(r"[\w-]+", self.query)
            for size in (3, 2, 1):
                for start in range(len(words) - size + 1):
                    phrase = " ".join(words[start:start + size])
                    ids = self.note_ids(phrase) if set(self.terms(phrase)) else set()
                    if not 0 < len(ids) <= MAX_NOTES:
                        continue
                    for number in sorted(ids)[:4]:
                        key = self.index.get_key(number)
                        if not self.engine.corpus.has(key):
                            continue
                        if key not in self.lines:
                            self.lines[key] = _lines(self.notes[key])
                        if self.notes[key].title.lower() == phrase.lower():
                            found[self.notes[key].title] = None
                        for line in self.lines.get(key, ()):
                            found.update((n, None) for n, unsure in line.names.items()
                                         if not unsure and n.lower() == phrase.lower() and n[:1].isupper())
        names = sorted((n for n in found if self.note_ids(n)), key=lambda n: (-len(n), n))
        if any(n[:1].isupper() for n in names):
            names = [n for n in names if n[:1].isupper()]
        return [n for i, n in enumerate(names) if not any(_phrase(n).search(longer) for longer in names[:i])]

    def named(self, name, facts):
        """Question words right after the name that its own lines also write right after it, as part of its name."""
        after = re.search(_phrase(name).pattern + r"((?:\s+[\w-]+){1,3})", self.query, re.I)
        words = after.group(after.lastindex).split() if after else []
        for size in range(len(words), 0, -1):
            longer = re.compile(_phrase(name).pattern + r"\s+" + r"\s+".join(map(re.escape, words[:size])) + r"\b", re.I)
            if any(longer.search(f.line.text) for f in facts):
                return set(self.terms(" ".join(words[:size])))
        return set()

    def trail(self, hits):
        """(best trail or None, the subjects, how much of the rest of the question the subjects' own lines hold)."""
        best, direct = None, 0.0
        subjects = self.subjects(hits)
        for name in sorted(subjects, key=lambda n: len(self.note_ids(n)))[:3]:
            left = self.asked - set(self.terms(name))
            total = self.weight(left)
            if not total:
                return None, subjects, 1.0
            own = self.land(name, left)
            named = self.named(name, own)
            rest = self.weight(left - named)
            held = self.weight(set().union(*(f.found - set(self.terms(self.notes[f.line.key].title))
                                             for f in own)) - named) / rest if rest else 1.0
            answered = held if any(self.values(name, f.line) for f in own) else 0.0
            direct = max(direct, held)
            found = self.follow(name, left, LINKS, {name}, None, [])
            if found is None or found.weight / total < ACCEPT or found.weight / total <= answered:
                continue
            ended = max((self.weight(self.said(line) & left) for line in self.about(name, left)
                         if _past(line.text, name)), default=0.0)
            if found.weight <= ended:
                continue
            said = "\n".join(f"{f.line.text}\n{f.line.context}" for f in found.facts)
            if not all(_phrase(other).search(said) or re.search(_phrase(other).pattern, said, re.I)
                       for other in subjects):
                continue
            share = found.weight / total
            best = found._replace(weight=share)
            break
        if best is not None:
            best = best._replace(replaced=dict(self.replaced))
        return best, subjects, direct
