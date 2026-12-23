"""Find redundant notes and archive only those whose every fact survives in a newer active note
(`coldmemory dedup-notes`).

A fact is one statement plus where it stands: its headings, parent bullets, table header and lead-in line. The same
words about another subject are another fact. An old fact counts as superseded only when the newer note says it
replaces the old one and gives the same field or sentence a new value. Anything unproven keeps the note and is listed.

Archived notes go to _archive/.dedup-<time>/ because ColdMemory skips dot folders; a plain _archive/ stays searchable."""

import contextlib
import copy
import hashlib
import json
import os
import re
import shlex
import sys
import time
import unicodedata
from collections import Counter, defaultdict, namedtuple
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path

from . import garden_cmd, ingest, ledger, redact, vault_audit
from .slim_cmd import _atomic

ARCHIVE = "_archive"
SAFE, PARTIAL, PROTECTED = "SAFE_TO_ARCHIVE", "PARTIAL_OVERLAP_KEEP", "PROTECTED_KEEP"
INACTIVE_DIRS = {ARCHIVE, "archive", "archived", "_ledger"}
COMMON_SIGNAL = 200

_BATCH = re.compile(r"dedup-\d{8}T\d{6}_\d{6}Z")
_LOCKED = re.compile(r"(?i)\[locked\]|(?<![a-z])locked[\"'*_`]*\s*[:=][\s\"'*_`]*(?!(?:false|no|off|0|null|none|~)?(?:[\s\"'*_`,;}\]]|$))")
_OPEN = re.compile(r"^\s*(`{3,}|~{3,})")
_ITEM = re.compile(r"^(\s*)(?:[-*+]\s+|(?=\d+[.)]\s))(\S.*)$")
_BOLD = re.compile(r"(?<!\w)\*\*(\S(?:.*?\S)?)\*\*(?!\w)")
_FIELD = re.compile(r"^([A-Za-z][\w /&'()-]{0,40}):\s+(\S.*)$")
_POINTS_BACK = re.compile(r"(?i)(?:it|its|this|that|these|those|they|them|their|he|she|his|her|same|also|but|however|"
                          r"then|there|which|both|neither|instead)\b")
_DAY = re.compile(r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?|january|february|march|april|may|june|july|august|"
                  r"september|october|november|december", re.I)
_FILE = re.compile(r"[^\s`()\[\]\"'<>|/]+\.(?:md|markdown|mdx|rst|txt)\b", re.I)
_VERBS = set("is are was were has have costs cost =".split())
_VALUE_AFTER = _VERBS | set("at to by on from until till before after every within under over above below than".split())
_BOOKKEEPING = {"date", "created", "created_time", "updated", "modified", "last_edited", "last_edited_time",
                "supersedes", "superseded_by", "cssclass", "cssclasses"}
_PLAIN_STATUS = ingest.STALE | {"active", "current", "draft", "scratch", "retracted", "stale"}
_LOOSE_FIELDS = set("decision decided rule note todo action update outcome resolution fact idea question answer "
                    "warning tip important reminder next".split())
_FILLER_NAMES = set("copy old new older newer scratch draft tmp temp backup bak dup duplicate wip final latest orig "
                    "original prev previous current note notes inbox archive untitled projects project clients client "
                    "docs areas resources misc general daily the and of for".split())

_END_DOT = re.compile(r"\w\.$")
_ENDS = re.compile(r"[.!?]$")
_ENDS_COLON = re.compile(r"[.!?:]$")
_BOLD_LEAD = re.compile(r"\s*\*\*[^*]+\*\*:?\s*")
_UNDERLINE = re.compile(r"=+|-+")
_RULE = re.compile(r"(?:[-*_]\s*){3,}")
_TABLE_RULE = re.compile(r"[|:\s-]+")
_DIGIT = re.compile(r"\d")
_YEAR = re.compile(r"(?:19|20)\d\d")
_UNIT = re.compile(r"[$€£%:]|\d(?:am|pm)$")
_WORD = re.compile(r"\w+")
_NAME_WORD = re.compile(r"[^\W_]+")
_STATUS_LINE = re.compile(r"[\W_]*status[\W_]*:[\W_]*([a-z]+)[\W_]*", re.I)

Fact = namedtuple("Fact", "line where text head raw")


def _norm(text):
    text = _BOLD.sub(r"\1", " ".join(unicodedata.normalize("NFC", text).split()))
    return text[:-1] if _END_DOT.search(text) else text


def _front_facts(lines, end):
    """Frontmatter facts. Inline `[a, b]` and `- a` lists read the same; dates and replacement links are not facts."""
    facts, titles, stack = [], set(), []
    for number, raw in enumerate(lines[1:end - 1], 2):
        text = raw.strip()
        if not text:
            continue
        depth = 2 * (len(raw) - len(raw.lstrip()))
        if text.startswith("- "):
            text, depth = text[2:].strip(), depth + 1
        while stack and stack[-1][0] >= depth:
            stack.pop()
        key, sep, value = text.partition(":")
        name, value = key.strip().lower().replace(" ", "_").replace("-", "_"), value.strip()
        is_key = bool(sep) and (not value or text[len(key) + 1:len(key) + 2].isspace())
        where = ("---", *(t for _, t in stack))
        top = stack[0][1] if stack else name if is_key else ""
        stack.append((depth, name if is_key and not value else text))
        if top in _BOOKKEEPING or (depth == 0 and name == "status" and value.strip("\"'").lower() in _PLAIN_STATUS):
            continue
        if is_key and not value:
            continue
        if is_key and depth == 0 and name == "title":
            titles.add(_norm(ingest._scalar(value)))
            continue
        if is_key and value.startswith("[") and value.endswith("]") and not value.startswith("[["):
            facts += [Fact(number, (*where, name), _norm(item), None, (raw,)) for item in ingest._items(value)]
        else:
            text = f"{name}: {ingest._scalar(value)}" if is_key else ingest._scalar(text)
            facts.append(Fact(number, where, _norm(text), None, (raw,)))
    return facts, titles


def _is_bookkeeping(line):
    """`Superseded by [[New]]` and `Status: archived` say where the note stands, not what it knows."""
    if found := ingest._REPLACES.match(line):
        rest = ingest._MDLINK.sub("", ingest._WIKI.sub("", found[2]))
        return rest != found[2] and not re.search(r"\w", rest)
    found = _STATUS_LINE.fullmatch(line)
    return bool(found) and found[1].lower() in _PLAIN_STATUS


def read_facts(text):
    """(facts, titles) of one note. Code blocks and comments stay whole, so quoted or hidden text proves nothing."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    start = ingest.frontmatter(lines)[1]
    facts, titles = _front_facts(lines, start) if start else ([], set())
    heads, bullets, buffer = [], [], []
    lead = intro = block = table = h1 = None
    closing = None

    def add(number, text, extra=(), raw=()):
        nonlocal block
        where = (*(h for _, h in heads), *([lead] if lead else []), *extra)
        if facts and _POINTS_BACK.match(text):
            where += (facts[-1].text,)
        facts.append(Fact(number, where, text, block, raw))
        block = block or text

    def flush():
        nonlocal buffer, lead, intro
        if not buffer:
            return
        number, indent, item, _ = buffer[0]
        raw = tuple(b[3] for b in buffer)
        text = _norm(" ".join([item or raw[0].strip(), *(r.strip() for r in raw[1:])]))
        buffer = []
        while bullets and bullets[-1][0] >= indent:
            bullets.pop()
        above = [t for _, t in bullets]
        if item:
            add(number, text, ([intro] if intro else []) + above, raw)
            bullets.append((indent, text))
            return
        if not above and (text.endswith(":") or _BOLD_LEAD.fullmatch(raw[0])):
            lead = None
            add(number, text, (), raw)
            lead = text
        else:
            add(number, text, above, raw)
        if not above:
            intro = None if text == lead or _ENDS.search(raw[-1].strip()) else text

    def heading(number, level, text, raw):
        nonlocal h1, lead, intro, block
        bullets.clear()
        lead = intro = block = None
        while heads and heads[-1][0] >= level:
            heads.pop()
        if level == 1 and h1 is None:
            h1 = text
            titles.add(text)
            return
        add(number, text, ("#" * level,), raw)
        heads.append((level, text))
        block = None

    for number, raw in enumerate(lines[start:], start + 1):
        line = raw.strip()
        if closing:
            closing[1].append(raw)
            if closing[0](line):
                add(closing[2], "\n".join(closing[1]), (), tuple(closing[1]))
                closing = None
            continue
        if fence := _OPEN.match(raw):
            flush()
            mark = fence[1]
            closing = (lambda s, m=mark: s.startswith(m) and not s.strip(m[0]), [raw], number)
            continue
        if raw.rfind("<!--") > raw.rfind("-->") or line.count("%%") % 2:
            flush()
            closing = ((lambda s: "-->" in s) if "<!--" in raw else (lambda s: "%%" in s), [raw], number)
            continue
        if not line:
            flush()
            block = table = None
            continue
        if buffer and buffer[0][2] is None and _UNDERLINE.fullmatch(line):
            text, first = _norm(" ".join(b[3].strip() for b in buffer)), buffer[0]
            buffer = []
            heading(first[0], 1 if line[0] == "=" else 2, text, (first[3],))
            continue
        if _is_bookkeeping(raw):
            flush()
            continue
        if found := ingest._HEADING.match(raw):
            flush()
            heading(number, len(raw) - len(raw.lstrip("#")), _norm(found[1]), (raw,))
            continue
        if _RULE.fullmatch(line):
            flush()
            bullets.clear()
            lead = intro = block = None
            continue
        if line.startswith("|"):
            flush()
            if not _TABLE_RULE.fullmatch(line):
                row = " | ".join(_norm(cell) for cell in line.strip("|").split("|"))
                add(number, row, (table,) if table else (), (raw,))
                table = table or row
            continue
        table = None
        indent = len(raw.expandtabs(4)) - len(raw.expandtabs(4).lstrip())
        if item := _ITEM.match(raw):
            flush()
            buffer = [(number, indent, item[2], raw)]
            continue
        if buffer and (_FIELD.match(_norm(line)) or _ENDS_COLON.search(buffer[-1][3].strip())
                       or _FIELD.match(_norm(buffer[-1][3]))) and (buffer[0][2] is None or indent == 0):
            flush()
        if not buffer and indent == 0:
            bullets.clear()
        buffer.append((number, indent, None, raw))
    flush()
    if closing:
        add(closing[2], "\n".join(closing[1]), (), tuple(closing[1]))
    return facts, titles


def _field(fact):
    found = _FIELD.match(fact.text)
    return (fact.where, found[1].casefold()) if found else None


def _shape(fact):
    """The statement with its values blanked, to see that only a value changed.

    A number is a value only after a word such as `at` or `is`, or with a currency, percent or time mark. Words ahead
    of the verb say what the sentence is about: `server 1` and `server 2`, or revenue for March and for April, stay
    different facts. So do years."""
    shape = []
    for sentence in ingest.sentences(fact.text):
        words = sentence.split()
        about = max([1, *(i for i, w in enumerate(words) if w.casefold() in _VERBS)])
        for i, word in enumerate(words):
            bare, before = word.strip(".,;:()"), words[i - 1].casefold() if i else ""
            if _DAY.fullmatch(bare):
                value = before not in {"for", "of", "in"}
            else:
                value = (_DIGIT.search(bare) and not _YEAR.fullmatch(bare)
                         and (before in _VALUE_AFTER or _UNIT.search(bare)))
            shape.append("\0" if value and i > about else word)
    return fact.where, tuple(shape)


class _Note:
    def __init__(self, note, text, now):
        self.key, self.rel, self.sha256 = note.key, note.rel, note.sha256
        self.size = note.signature[2]
        self.facts, self.titles = read_facts(text)
        self.locked = bool(_LOCKED.search(text))
        self.stale = note.stale or vault_audit._facts(text, now)[0] is not None
        self.parked = any(p.casefold() in INACTIVE_DIRS for p in note.rel.split("/")[:-1])
        modified = note.signature[0]
        day = note.date or datetime.fromtimestamp(modified / 1e9, timezone.utc).strftime("%Y-%m-%d")
        self.order = (day, modified, -len(note.rel), note.rel)
        self.mentions = {name.casefold() for name in _FILE.findall(text)}
        self.text = text
        self.at = defaultdict(list)
        self.fields = defaultdict(dict)
        for fact in self.facts:
            self.at[fact.where, fact.text].append(fact)
            if field := _field(fact):
                self.fields[field][fact.text] = fact
        words = _WORD.findall("\n".join([*sorted(self.titles), *(f.text for f in self.facts)]).casefold())
        self.words = Counter(words)
        self.signals = {tuple(words[i:i + 3]) for i in range(max(len(words) - 2, 1))} if words else set()
        self.name = set(_NAME_WORD.findall(os.path.splitext(note.rel)[0].casefold())) - _FILLER_NAMES
        self.title_words = {w for t in self.titles for w in _NAME_WORD.findall(t.casefold())}

    @cached_property
    def lines(self):
        return {_norm(line) for line in self.text.splitlines()}

    @cached_property
    def shapes(self):
        found = defaultdict(dict)
        for fact in self.facts:
            found[_shape(fact)][fact.text] = fact
        return found

    def holds(self, fact):
        """The fact, when this note states it. Under a field used for several records the record must match too."""
        field = _field(fact)
        for mine in self.at.get((fact.where, fact.text), ()):
            if not field or len(self.fields[field]) == 1 or mine.head == fact.head:
                return mine
        return None

    def replaces(self, fact, old):
        """This note's new value for a fact of a note it supersedes, or None when that is not certain."""
        shape = _shape(fact)
        mine = self.shapes.get(shape, {})
        if len(mine) == len(old.shapes[shape]) == 1:
            return next(iter(mine.values()))
        field = _field(fact)
        mine = self.fields.get(field, {}) if field else {}
        if not len(mine) == len(old.fields.get(field, ())) == 1:
            return None
        new = next(iter(mine.values()))
        if field[1] in _LOOSE_FIELDS:
            was, now = (ledger.words(f.text.partition(":")[2]) - garden_cmd._NEUTRAL_WORDS for f in (fact, new))
            if not was or 2 * len(was & now) < len(was):
                return None
        return new


def _judge(note, covers, successors):
    """Split a note's facts into those the covering notes state, those they supersede and those only it holds."""
    same = [c for c in covers if c.key in successors or note.titles <= c.titles]
    unique, kept_by, replaced, present = [], [], [], 0
    if not same:
        unique = [dict(line=1, text=f"title: {t}") for t in sorted(note.titles)]
    pool = same or covers[:1]
    for fact in note.facts:
        holder = next((c for c in pool if c.holds(fact)), None)
        if holder:
            present += 1
            kept_by.append(holder.rel)
            continue
        new = next(((c, r) for c in pool if c.key in successors and (r := c.replaces(fact, note))), None)
        if new:
            kept_by.append(new[0].rel)
            replaced.append(dict(line=fact.line, text=redact.scrub(fact.text),
                                 by=f"{new[0].rel}:{new[1].line}", now=redact.scrub(new[1].text)))
            continue
        rows = [(fact.line + i, raw.strip()) for i, raw in enumerate(fact.raw) if raw.strip()]
        only = [row for row in rows if not any(_norm(row[1]) in c.lines for c in pool)]
        unique += [dict(line=n, text=redact.scrub(t)) for n, t in only or rows]
    if not any(c.key in successors for c in pool):
        names = set().union(*(c.name | c.title_words for c in pool))
        said = names.union(*(c.words for c in pool))
        lost = sorted(w for w in note.name if w not in (names if len(w) == 1 or re.search(r"\d", w) else said))
        if lost and not _numbered_copy(note, pool):
            unique.append(dict(line=0, text=f"file name: {note.rel} (only it says {', '.join(lost)})"))
    counts = Counter(kept_by or [pool[0].rel])
    return dict(unique=unique, superseded=replaced, present=present, facts=len(note.facts),
                covered_by=[rel for rel, _ in counts.most_common()])


def _numbered_copy(note, pool):
    """True for `Acme 1.md` beside a byte-identical `Acme.md` when the note names its own subject."""
    folder, stem = os.path.split(os.path.splitext(note.rel)[0])
    return bool(note.titles) and any(
        c.sha256 == note.sha256 and re.fullmatch(re.escape(os.path.splitext(c.rel)[0]) + r" \(?\d+\)?",
                                                 os.path.join(folder, stem)) for c in pool)


def _neighbours(notes):
    """{note key: [(share of its words found there, other)]}. Signals common to many notes are template text."""
    index = defaultdict(list)
    for note in notes:
        for signal in note.signals | {f"# {t}" for t in note.titles}:
            index[signal].append(note)
    near = {}
    for note in notes:
        shared = Counter()
        for signal in note.signals:
            if len(found := index[signal]) <= COMMON_SIGNAL:
                shared.update(found)
        titled = {o for t in note.titles if len(found := index[f"# {t}"]) <= COMMON_SIGNAL for o in found}
        close = []
        for other in {o for o, n in shared.items() if 10 * n >= 3 * len(note.signals)} | titled:
            if other is note:
                continue
            overlap = sum(min(n, other.words[w]) for w, n in note.words.items()) / sum(note.words.values())
            if overlap >= (0.5 if other in titled else 0.7):
                close.append((overlap, other))
        near[note.key] = close
    return near


def _read(root):
    """(corpus, parsed notes, skipped). Facts come from the raw bytes: a scrubbed note hides which secret it held."""
    corpus = ingest.Corpus([ingest.Source("obsidian", root.name, str(root))], load_cache=False)
    corpus.refresh()
    skipped = [dict(path="", reason=f"{reason} ({count})") for reason, count in sorted(corpus.skipped.items())]
    now, notes = datetime.now(timezone.utc), {}
    for key, note in corpus.notes.items():
        try:
            data, _ = ingest.read_bytes(str(root), note.rel)
            if hashlib.sha256(data).hexdigest() != note.sha256:
                raise ValueError("changed while being read")
            parsed = _Note(note, data.decode("utf-8-sig"), now)
        except (OSError, ValueError) as error:
            reason = "not UTF-8 text" if isinstance(error, UnicodeError) else str(error)
            skipped.append(dict(path=redact.scrub(note.rel), reason=reason))
            continue
        notes[key] = parsed
    return corpus, notes, skipped


def _protect_links(corpus, notes, safe):
    """Drop from safe every note another kept note links to or names, or whose absence would re-aim a link."""
    while True:
        kept = {k for k in corpus.notes if k not in safe}
        probe = copy.copy(corpus)
        probe.notes = {k: copy.copy(corpus.notes[k]) for k in kept}
        probe._link()
        blocked = {}
        for key in kept:
            before, after = corpus.notes[key], probe.notes[key]
            for old in safe.keys() & set(before.superseded_by):
                blocked[old] = f"it is what retires {before.rel}"
            for new in set(after.superseded_by) - set(before.superseded_by):
                for old in safe:
                    if new in corpus.notes[old].superseded_by:
                        blocked[old] = f"without it, {corpus.notes[new].rel} would retire {before.rel} instead"
        named = defaultdict(set)
        for key in kept & notes.keys():
            for name in notes[key].mentions:
                named[name].add(key)
        for old in safe:
            note = corpus.notes[old]
            last = os.path.basename(note.rel).casefold().split()[-1]
            users = ({*note.backlinks} & kept | named[last]) - {*note.superseded_by}
            if users:
                blocked[old] = "linked from " + ", ".join(sorted(corpus.notes[k].rel for k in users)[:3])
        if not blocked:
            return
        for old, reason in blocked.items():
            safe.pop(old)
            notes[old].protected = reason


def plan(root):
    """Read-only report: groups of redundant notes, each note with a verdict and the facts behind it."""
    root = Path(root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("expected a notes folder")
    corpus, notes, skipped = _read(root)
    usable = [n for n in notes.values() if not n.parked and (n.facts or n.titles)]
    near = _neighbours(usable)
    live, results, safe = {}, {}, {}
    by_key = {n.key: n for n in usable}
    for note in sorted(usable, key=lambda n: (not n.stale, n.order), reverse=True):
        note.protected = ""
        successors = {k for k in corpus.current(note.key) if k in live}
        covers = {by_key[k]: 2.0 for k in successors}
        for overlap, other in near[note.key]:
            if other.key in live and other.order > note.order:
                covers.setdefault(other, overlap)
        ranked = sorted(covers, key=lambda c: (covers[c], c.order), reverse=True)
        if ranked:
            result = results[note.key] = _judge(note, ranked, successors)
            result["kind"] = ("superseded" if successors else "exact" if any(
                c.sha256 == note.sha256 for c in ranked) else "near")
            if not result["unique"]:
                if note.locked:
                    note.protected = "holds a locked rule"
                else:
                    safe[note.key] = ranked
                    continue
        if not note.stale:
            live[note.key] = note
    _protect_links(corpus, notes, safe)

    members = defaultdict(list)
    hub = {}
    for key, result in results.items():
        hub[key] = f"{root.name}/{result['covered_by'][0]}"
    for key in results:
        top, seen = key, set()
        while top in hub and top not in seen:
            seen.add(top)
            top = hub[top]
        members[top].append(key)
    groups = []
    for top, keys in members.items():
        rows = []
        for key in sorted(keys, key=lambda k: by_key[k].order, reverse=True):
            note, result = by_key[key], results[key]
            verdict = SAFE if key in safe else PARTIAL if result["unique"] else PROTECTED
            reason = ("holds a locked rule" if note.locked else "") if verdict == PARTIAL else note.protected
            rows.append(dict(path=note.rel, verdict=verdict, reason=reason, sha256=note.sha256, bytes=note.size,
                             **result))
        groups.append(dict(keep=by_key[top].rel, notes=rows))
    groups.sort(key=lambda g: g["keep"])
    proof = {rel for g in groups for row in g["notes"] for rel in row["covered_by"]}
    counts = Counter(row["verdict"] for g in groups for row in g["notes"])
    return dict(vault=str(root), scanned=len(notes), skipped=skipped, groups=groups,
                cover_sha256={n.rel: n.sha256 for n in usable if n.rel in proof},
                counts={v: counts[v] for v in (SAFE, PARTIAL, PROTECTED)},
                archive_bytes=sum(r["bytes"] for g in groups for r in g["notes"] if r["verdict"] == SAFE))


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _inside(root, rel):
    path = garden_cmd._safe_contained_path(root, rel)
    if path is None:
        raise ValueError(f"refused a path outside the vault or through a symlink: {rel}")
    return path


def apply_archive(report):
    """Move the SAFE_TO_ARCHIVE notes. The manifest is on disk before the first move, so any stop can be undone."""
    root = Path(report["vault"])
    rows = [r for g in report["groups"] for r in g["notes"] if r["verdict"] == SAFE]
    if not rows:
        return dict(batch=None, moved=[], skipped=[])
    folder = root / ARCHIVE
    if folder.is_symlink():
        raise ValueError(f"{ARCHIVE} is a symlink; nothing was moved")
    batch = datetime.now(timezone.utc).strftime("dedup-%Y%m%dT%H%M%S_%fZ")
    made = not folder.exists()
    folder.mkdir(exist_ok=True)
    (folder / f".{batch}").mkdir()
    manifest = dict(batch=batch, vault=str(root), created=ledger.now_iso(), made_archive_folder=made, notes=[
        dict(path=r["path"], archived_to=f"{ARCHIVE}/.{batch}/{r['path']}", sha256=r["sha256"],
             facts_kept_in=r["covered_by"]) for r in rows])
    seen = report["cover_sha256"]
    record = folder / f"{batch}.json"
    _atomic(record, json.dumps(manifest, indent=2).encode())
    moved, skipped = [], []
    for entry in manifest["notes"]:
        try:
            source = _inside(root, entry["path"])
            if _sha(source) != entry["sha256"] or any(_sha(_inside(root, c)) != seen[c] for c in entry["facts_kept_in"]):
                raise ValueError("it or the note that keeps its facts changed after the scan")
            target = _inside(root, entry["archived_to"])
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(source, target)
            moved.append(entry)
        except (OSError, ValueError) as error:
            skipped.append(dict(path=entry["path"], reason=str(error)))
    manifest["notes"] = moved
    _atomic(record, json.dumps(manifest, indent=2).encode())
    return dict(batch=batch, manifest=str(record), moved=moved, skipped=skipped)


def undo(root, batch):
    """Put a batch back byte for byte. A changed archive copy or a taken path is left alone and reported."""
    root = Path(root).expanduser().resolve(strict=True)
    if not _BATCH.fullmatch(batch):
        raise ValueError(f"not an archive batch name: {batch}")
    record = _inside(root, f"{ARCHIVE}/{batch}.json")
    manifest = json.loads(record.read_text(encoding="utf-8"))
    restored, left = [], []
    for entry in manifest["notes"]:
        try:
            if not entry["archived_to"].startswith(f"{ARCHIVE}/.{batch}/"):
                raise ValueError("the manifest names a file outside its batch")
            source, target = _inside(root, entry["archived_to"]), _inside(root, entry["path"])
            if not os.path.lexists(source) and target.is_file() and _sha(target) == entry["sha256"]:
                continue
            if _sha(source) != entry["sha256"]:
                raise ValueError("the archived copy changed")
            if os.path.lexists(target):
                raise ValueError("another file is there now")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(source, target)
            restored.append(entry["path"])
        except (OSError, ValueError) as error:
            left.append(dict(entry, reason=str(error)))
    if left:
        manifest["notes"] = [{k: v for k, v in e.items() if k != "reason"} for e in left]
        _atomic(record, json.dumps(manifest, indent=2).encode())
    else:
        for folder, _, _ in os.walk(root / ARCHIVE / f".{batch}", topdown=False):
            with contextlib.suppress(OSError):
                os.rmdir(folder)
        record.unlink()
        if manifest["made_archive_folder"] and not any((root / ARCHIVE).iterdir()):
            (root / ARCHIVE).rmdir()
    return dict(batch=batch, restored=restored, left=[dict(path=e["path"], reason=e["reason"]) for e in left])


def _render(report, markdown):
    counts = report["counts"]
    bullet, title = ("- ", "## ") if markdown else ("  ", "")
    lines = ["# Redundant notes", ""] if markdown else []
    lines.append(f"{report['scanned']} notes scanned: {counts[SAFE]} safe to archive "
                 f"({report['archive_bytes'] / 1024:.1f} KB), {counts[PARTIAL]} overlap but hold facts found nowhere "
                 f"newer, {counts[PROTECTED]} protected.")
    for group in report["groups"]:
        lines += ["", f"{title}Keep {group['keep']}"]
        if markdown:
            lines.append("")
        for row in group["notes"]:
            lines.append(f"{bullet}{row['verdict']} {row['path']} ({row['kind']}; {row['present']} of {row['facts']} facts "
                         f"present, {len(row['superseded'])} superseded, in {', '.join(row['covered_by'])})"
                         + (f": {row['reason']}" if row["reason"] else ""))
            for fact in row["superseded"]:
                lines.append(f"  {bullet}superseded, line {fact['line']}: {fact['text']} -> {fact['by']}: {fact['now']}")
            for fact in row["unique"]:
                lines.append(f"  {bullet}only here" + (f", line {fact['line']}" if fact["line"] else "") + f": {fact['text']}")
    for item in report["skipped"]:
        lines.append(f"skipped {item['path']}: {item['reason']}" if item["path"] else f"skipped: {item['reason']}")
    return "\n".join(lines)


def _default_vault(store):
    store = Path(store).expanduser().resolve()
    roots = [root for root, allowed, _ in garden_cmd._resolve_vault_targets(store=store)
             if allowed is None and not root.is_relative_to(store)] if store.is_dir() else []
    if len(roots) != 1:
        raise ValueError("pass --vault /path/to/notes" + (f"; indexed folders: {', '.join(map(str, roots))}" if roots else ""))
    return roots[0]


def run(args, *, out=None):
    out = out or sys.stdout
    if (args.apply_archive or args.undo) and not args.vault:
        raise ValueError("--apply-archive and --undo need an explicit --vault")
    if args.undo:
        result = undo(args.vault, args.undo)
        text = [f"Restored {len(result['restored'])} note(s) from {args.undo}."]
        text += [f"left in the archive: {e['path']}: {e['reason']}" for e in result["left"]]
        print(json.dumps(result, indent=2) if args.json else "\n".join(text), file=out)
        return 1 if result["left"] else 0
    started = time.monotonic()
    report = plan(args.vault or _default_vault(args.store))
    report["seconds"] = round(time.monotonic() - started, 3)
    code = 0
    if args.apply_archive:
        report["archive"] = done = apply_archive(report)
        code = 1 if done["skipped"] else 0
    if args.json:
        print(json.dumps(report, indent=2), file=out)
        return code
    print(_render(report, args.markdown), file=out)
    if args.apply_archive:
        print(f"\nMoved {len(done['moved'])} note(s) to {ARCHIVE}/. Nothing was deleted.", file=out)
        for item in done["skipped"]:
            print(f"not moved: {item['path']}: {item['reason']}", file=out)
        if done["moved"]:
            print(f"Undo: coldmemory dedup-notes --vault {shlex.quote(report['vault'])} --undo {done['batch']}", file=out)
    elif report["counts"][SAFE]:
        print(f"\nNothing was changed. To move the safe notes into {ARCHIVE}/, add --apply-archive.", file=out)
    return code


def register(subparsers):
    from .hook_cmd import default_store

    sub = subparsers.add_parser("dedup-notes", help="find duplicate and superseded notes; archive only those whose "
                                                     "every fact survives in a newer note (read-only by default)")
    sub.add_argument("--vault", help="notes folder (default: the one folder indexed in --store)")
    sub.add_argument("--store", default=str(default_store()), help="default: %(default)s")
    shape = sub.add_mutually_exclusive_group()
    shape.add_argument("--json", action="store_true", help="print machine-readable JSON")
    shape.add_argument("--markdown", action="store_true", help="print a Markdown report")
    mode = sub.add_mutually_exclusive_group()
    mode.add_argument("--apply-archive", action="store_true",
                      help=f"move SAFE_TO_ARCHIVE notes into {ARCHIVE}/ and write an undo manifest")
    mode.add_argument("--undo", metavar="BATCH", help="put one archived batch back")
    sub.set_defaults(run=run)
    return sub
