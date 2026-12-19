"""Bounded deterministic packets from materialized live views."""

import json
import math
import os
import re
import stat
import time
from collections import Counter
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import claim_admission, cold_archive, ledger, live_cards, owner_memory, seen_links, session_brief, workspace_truth
from .hook_cmd import CLEAN_SLATE_PREFIX
from .limits import NOTICE, SAFETY_MS, noted
from .push import TOKEN_PATTERN, tokens

COMPACT_OWNER_INDEX = 'Owner rules (override defaults; rules/<name>.md:7 unless :N):'
TOPIC_ROOM = 250
CARD_ROOM = 160
TAP_SMALL = 100

_STOP = set('''a an the my i me you your we our is are was were do did does what which where when how any have has had to of for in on with and or about please tell show give sent gave last night overnight today yesterday this week create make build write draft suggest invent brainstorm ideas new help could would should can want need done finish finished status lol okay yeah hey still actually really
just like right now thing things going also already even all that there here them they their been being into from some
more very much many back then well good way time look looked know see saw doing using use at it its so if go no yes not
but too why who'''.split())


def parse_time_window(prompt, now=None, tz_name=None):
    text = prompt.casefold()
    if not re.search(r'\b(last night|overnight|today|yesterday|this week)\b', text):
        return None
    clock = now or datetime.now(timezone.utc)
    zone = tz_name or os.environ.get('COLDMEMORY_TZ') or os.environ.get('TZ')
    try:
        if zone:
            from zoneinfo import ZoneInfo
        clock = clock.astimezone(ZoneInfo(zone)) if zone else clock.astimezone()
    except (KeyError, ValueError):
        clock = clock.astimezone()
    day = clock.replace(hour=0, minute=0, second=0, microsecond=0)
    text = prompt.casefold()
    if re.search(r'\b(?:last night|overnight)\b', text):
        return day - timedelta(hours=6), day + timedelta(hours=8)
    if re.search(r'\byesterday\b', text):
        return day - timedelta(days=1), day
    if re.search(r'\btoday\b', text):
        return day, day + timedelta(days=1)
    if re.search(r'\bthis week\b', text):
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=7)
    return None


def _terms(text):
    return list(_term_tuple(text))


@lru_cache(maxsize=8192)
def _term_tuple(text):
    return tuple(dict.fromkeys(w for w in live_cards._words(text) if w not in _STOP and len(w) > 1))


def _compounds(prompt, snapshot):
    words = [word if len(word) > 1 else '' for word in re.findall(r'[^\W_]+', prompt.casefold())]
    known = (snapshot['streams'], snapshot['alias'], snapshot['frequencies'])
    found = set()
    for w1, w2 in zip(words, words[1:]):
        if not (w1 and w2) or (w1 in _STOP and w2 in _STOP):
            continue
        joined = w1 + w2
        options = [joined, f'{w1}-{w2}'] + ([joined[:-1]] if joined.endswith('s') and not joined.endswith('ss') else [])
        found.update(term for term in options if term not in _STOP and any(term in keys for keys in known))
    return found


def _in_window(card, window, slots):
    key = live_cards._stamp(window[0]) + '/' + live_cards._stamp(window[1])
    return (any(window[0] <= live_cards._date(item['timestamp']) < window[1] for slot in slots for item in card[slot])
            or card.get('milestone_counts', {}).get(key, 0) > 0)


def _size(*lines):
    return (sum(len(TOKEN_PATTERN.findall(line)) for line in lines), sum(map(len, lines)), len(lines))


@lru_cache(maxsize=4096)
def _measure(size, line):
    return size(line)


def _sized(line):
    return _measure(_size, line)


def _add(*sizes):
    return tuple(map(sum, zip(*sizes)))


def _joined_tokens(*sizes):
    words, chars, count = _add(*sizes)
    return max(words, -(-(chars + max(0, count - 1)) // 3))


def _shorten(line, fits):
    """An agent milestone cut at a word so that it fits, its [citation] kept; '' when not even eight words do."""
    text, bracket, cite = line.rpartition(' [')
    words = text.split(' ')
    count = live_cards._most(len(words), lambda n: fits(' '.join(words[:n]) + '...' + bracket + cite))
    return ' '.join(words[:count]) + '...' + bracket + cite if count >= 8 else ''


def _rule_count(lines):
    more = live_cards.OWNER_MORE
    return sum(len([item for item in line[len(more):].split(', ') if not re.fullmatch(r'\+\d+ (?:more|omitted)', item)])
               if line.startswith(more) else line not in (live_cards.OWNER_INDEX, COMPACT_OWNER_INDEX) for line in lines)


def _owner_cite(line):
    """(name, or name:line off line 7, as the owner card names it; the rule text shown) for a rule line, else None."""
    inline = re.match(r'- ((?:\.\./)?[a-z0-9][a-z0-9-]*(?::\d+)?): (.*)', line)
    if inline:
        return inline[1], inline[2]
    full = re.match(r'- "(.*)" \(_ledger/private/(rules/)?([^()]+?)\.md:(\d+)\)$', line)
    return full and (('' if full[2] else '../') + full[3] + ('' if full[4] == '7' else ':' + full[4]), full[1])


_RULE_LINES = {}


def _rule_lines(path):
    """Lines of a rule file that is the owner's own 0600 regular file, as the ledger requires. A symlink, a FIFO,
    another owner or another mode raises OSError."""
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        seen = os.fstat(stream.fileno())
        if not stat.S_ISREG(seen.st_mode) or stat.S_IMODE(seen.st_mode) != 0o600 or seen.st_uid != os.getuid():
            raise PermissionError(path)
        key = (path, seen.st_ino, seen.st_size, seen.st_mtime_ns, seen.st_ctime_ns)
        if key not in _RULE_LINES:
            if len(_RULE_LINES) >= 1024:
                _RULE_LINES.clear()
            _RULE_LINES[key] = stream.read().decode('utf-8').splitlines()
        return _RULE_LINES[key]


def _owner_live(lines, folder):
    """(owner card lines, verified, checked) after reading again every rule file the inline card names: a rule whose
    file:line is gone or no longer says the text shown is dropped. Full-quote lines are kept and not counted."""
    more = live_cards.OWNER_MORE
    if live_cards.OWNER_INDEX not in lines:
        return lines, 0, 0

    def says(item, text=''):
        named = re.fullmatch(r'(\.\./)?([a-z0-9][a-z0-9-]*)(?::(\d+))?', item)
        if not named:
            return None
        try:
            found = _rule_lines(os.path.join(folder, '' if named[1] else 'rules', named[2] + '.md'))[int(named[3] or 7) - 1]
        except (OSError, UnicodeError, IndexError):
            return False
        found = ledger._visible(found)
        return found.startswith(text) or live_cards._rule_text(found) == text or live_cards._inline(found) == text
    kept, checks = [], []
    for line in lines:
        if line.startswith(more):
            items = [(item, says(item)) for item in line[len(more):].split(', ')]
            checks += [ok for _, ok in items]
            line = more + ', '.join(item for item, ok in items if ok is not False)
            kept += [line] if line != more else []
        else:
            cited = None if line.startswith('- "') else _owner_cite(line)
            checks.append(says(*cited) if cited else None)
            kept += [line] if checks[-1] is not False else []
    if kept == [live_cards.OWNER_INDEX]:
        kept = []
    return kept, checks.count(True), len(checks) - checks.count(None)


def _fit_owner(lines, room, query=frozenset(), keep=()):
    def priority(line):
        return _owner_cite(line)[0] not in keep, query.isdisjoint(live_cards._words(line))

    owner_memory.fit_card(lines, room, priority)


def _owner_all(snapshot, clock):
    """Every active rule and decision behind the owner card, (name, inline text), including the ones the card on
    disk folds into "+N omitted"."""
    return [(entry['item'], entry['line']) for entry in snapshot.get('owner_all') or []
            if isinstance(entry, dict) and isinstance(entry.get('item'), str) and isinstance(entry.get('line'), str)
            and claim_admission.in_window(entry.get('valid_from'), entry.get('valid_until'), clock)]


def _lift(lines, everything, prompt, cwd=None):
    """(lines, names of the rules the prompt is about, see owner_memory.rank_rules). Those not already shown in full go
    to the top of an inline owner card, best first, taken off the "Read before acting" line or out of "+N omitted"."""
    head, more = live_cards.OWNER_INDEX, live_cards.OWNER_MORE
    if head not in lines:
        return lines, ()
    named = {re.sub(r'^\.\./|:\d+$', '', item): (item, text) for item, text in everything}
    best = owner_memory.rank_rules([(name, text) for name, (_, text) in named.items()], prompt, cwd)[:owner_memory.RANKED]
    shown = {cited[0] for line in lines if (cited := _owner_cite(line))}
    ranked = tuple(named[name][0] for name in best)
    picked = [(item, f'- {item}: {text}') for item, text in everything
              if item not in shown and (not item.startswith('../') or item in ranked)]
    if not picked:
        return lines, ranked
    names, extra = [], 0
    if lines[-1].startswith(more):
        names = [name for name in lines[-1][len(more):].split(', ') if name]
        counted = names and re.fullmatch(r'\+(\d+) (?:more|omitted)', names[-1])
        names, extra = (names[:-1], int(counted[1])) if counted else (names, 0)
    for item, _ in picked:
        if item in names:
            names.remove(item)
        else:
            extra = max(0, extra - 1)
    rest = [line for line in lines if line != head and not line.startswith(more)]
    tail = names + ([f'+{extra} omitted'] if extra else [])
    return [head, *(line for _, line in picked), *rest] + ([more + ', '.join(tail)] if tail else []), ranked


def _trim_tap(tap, room):
    """The tap lines cut from the end to room tokens, never leaving a heading without lines under it."""
    tap = list(tap)
    while tap and (tokens('\n'.join(tap)) > room or not tap[-1].startswith(('- ', '  '))):
        tap.pop()
    return tap


def _make_room(lines, room, query=frozenset(), *, best_effort=False, keep=()):
    trial = list(lines)
    _fit_owner(trial, room, query, keep)
    fits = tokens('\n'.join(trial)) <= room
    if fits or best_effort:
        lines[:] = trial
    return fits


def _clean_slate(owner, limit):
    lines = owner.splitlines()
    _fit_owner(lines, limit - tokens('[ColdMemory: 495 tok | L0:99 rules | L1:0 streams | L2:0 cards | clean-slate]') - 1)
    if lines:
        body = '\n'.join(lines)
        rules = _rule_count(line for line in lines if line.startswith(('- ', live_cards.OWNER_MORE)))
        receipt = f'[ColdMemory: 0 tok | L0:{rules} rules | L1:0 streams | L2:0 cards | clean-slate]'
        for _ in range(3):
            receipt = re.sub(r': \d+ tok', f': {tokens(body + chr(10) + receipt)} tok', receipt, count=1)
        return body + '\n' + receipt
    return ''


def _cover_query(items, query):
    remaining = [(item, set(_terms(item['quote'] + ' ' + item.get('rule_key', '')))) for item in items]
    uncovered, ordered = set(query), []

    def rank(pair):
        item, terms = pair
        return (len(uncovered & terms), len(query & terms), item.get('rule_key', '').startswith('owner-memory:'),
                item.get('timestamp', ''), item.get('rule_key', ''))

    while remaining:
        best = max(remaining, key=rank)
        if uncovered.isdisjoint(best[1]):
            ordered.extend(item for item, _ in sorted(remaining, key=rank, reverse=True))
            break
        remaining.remove(best)
        uncovered -= best[1]
        ordered.append(best[0])
    return ordered


def _beyond_owner(items, query, owner_lines, stat_cache):
    """Slot A rules that earn L2 room in a packet whose owner card is owner_lines. A rule the owner card already
    quotes in full on the same file:line is not quoted twice. Once a rule answers the prompt, a rule that shares no
    word with the prompt and is named on the owner index line stays there by name instead of filling the card."""
    prefixes = (live_cards.OWNER_MORE, live_cards.OWNER_INDEX)
    named = {name for line in owner_lines for prefix in prefixes
             if line.startswith(prefix) and len(line) > len(prefix)
             for name in line[len(prefix):].split(', ') if name}
    owner_set = set(owner_lines)
    kept, answered = [], False
    for item in items:
        spans = item.get('spans')
        if not spans:
            kept.append(item)
            continue
        relevant = bool(query & set(_terms(item['quote'] + ' ' + item.get('rule_key', ''))))
        source_path = spans[0]['source_path']
        in_ledger = '/_ledger/private/' in source_path
        filler = answered and not relevant and in_ledger and live_cards._index_item(item) in named
        answered = answered or relevant
        if filler:
            continue
        quote = live_cards._live_quote(item, stat_cache)
        if quote is None:
            continue
        inline = f"- {live_cards._index_item(item)}: {live_cards._inline(quote)}" if in_ledger else ''
        if inline and inline in owner_set and live_cards._inline(quote) == ' '.join(quote.split()):
            continue
        citation = '_ledger/private/' + source_path.split('/_ledger/private/', 1)[1] if in_ledger else source_path
        if f'- "{quote}" ({citation}:{spans[0]["line_lo"]})' in owner_set:
            continue
        kept.append(item)
    return kept


def empty_snapshot():
    return dict(streams={}, alias={}, owner='', world='', documents={}, frequencies=Counter(), average=1, seen_links={},
                owner_entries=[], ledger='', owner_all=[])


def load_owner(views_dir):
    """(owner card text, [{text, valid_from, valid_until}] per card entry). The text is rebuilt from the entries, so
    it always matches their windows. Views written before the entries file existed have no entries; an unreadable
    one gives no lines."""
    root = Path(views_dir)
    try:
        held = json.loads((root / live_cards.OWNER_CARD).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return (root / 'owner-card-global.txt').read_text(encoding='utf-8'), []
    except (OSError, ValueError):
        return '', []
    entries = held.get('entries') if isinstance(held, dict) else None
    if not (isinstance(entries, list) and all(isinstance(e, dict) and isinstance(e.get('text', e.get('item')), str)
                                              for e in entries)):
        return '', []
    return owner_memory.owner_card_text(entries), entries


def owner_in_force(owner, entries, clock):
    """The owner card rebuilt from the entries whose valid_from/valid_until window holds at clock. An entry that
    spans several lines stays or goes whole."""
    if not entries:
        return owner
    return owner_memory.owner_card_text([e for e in entries if claim_admission.in_window(e.get('valid_from'),
                                                                                       e.get('valid_until'), clock)])


def _view(path, empty):
    """A live view, or empty when it is damaged or missing. Views are rebuilt from the event log, so the next watch
    or sync rewrites it."""
    try:
        view = path.read_text(encoding='utf-8')
        if isinstance(empty, (dict, list)):
            view = json.loads(view)
        return view if isinstance(view, type(empty)) else empty
    except (OSError, ValueError):
        return empty


def _control_version(root):
    try:
        info = (root / '.control-generation').stat()
        return info.st_ino, info.st_mtime_ns
    except FileNotFoundError:
        return None


def load_views(views_dir, with_seen_links=True):
    root = Path(views_dir)
    version = _control_version(root)
    owner, owner_entries = load_owner(root)
    streams = _view(root / 'streams.json', {})
    snapshot = dict(version=version, with_seen_links=with_seen_links, streams=streams, owner=owner, owner_entries=owner_entries,
                    owner_all=_view(root / live_cards.OWNER_ALL, []),
                    ledger=str(root.parent) if root.parent.parent.name == '_ledger' else '',
                    alias=_view(root / 'alias.json', {}) if streams else {}, world=_view(root / 'world-map.txt', ''),
                    briefs=_view(root / session_brief.BRIEF_FILE, {}),
                    seen_links=(seen_links.load_index(root) or {}) if with_seen_links else {})

    documents = {sid: Counter(_terms(' '.join([card['name'], sid, ' '.join(card.get('search_terms', []))] +
                  [item.get('title', '') + ' ' + item['quote'] for slot in ('slot_a', 'slot_b', 'slot_c') for item in card[slot]])))
                 for sid, card in snapshot['streams'].items()}
    frequencies = Counter(term for doc in documents.values() for term in doc)
    snapshot.update(documents=documents, frequencies=frequencies,
                    average=sum(sum(doc.values()) for doc in documents.values()) / max(1, len(documents)) or 1)
    return snapshot


def _restricted(snapshot, allowed_scopes):
    streams = {sid: card for sid, card in snapshot['streams'].items() if card.get('scope') in allowed_scopes}
    active = sorted((card for card in streams.values() if card.get('state') == 'active'),
                    key=lambda card: (card.get('source_max_ts', 0), card['sid']), reverse=True)
    alias = {}
    for term, pairs in snapshot['alias'].items():
        kept = [pair for pair in pairs if pair[0] in streams]
        if kept:
            alias[term] = kept
    documents = {sid: snapshot['documents'][sid] for sid in streams}
    private = 'private' in allowed_scopes
    return dict(snapshot, owner=snapshot['owner'] if private else '', owner_all=snapshot.get('owner_all') if private else [],
                briefs=snapshot.get('briefs') if private else {},
                streams=streams, alias=alias,
                world=''.join(card['sid'] + '\n' for card in active), documents=documents,
                frequencies=Counter(term for doc in documents.values() for term in doc),
                average=sum(sum(doc.values()) for doc in documents.values()) / max(1, len(documents)) or 1)


def route_prompt(views_dir, prompt, cwd=None, turn_kind='turn', max_tokens=480,
                 deadline_ms=SAFETY_MS, now=None, tz_name=None, clean_slate=False, archive_path=None,
                 missed_hunt_path=None, open_tasks=None, allowed_scopes=None, verify_cap_ms=SAFETY_MS, whisper='',
                 excluded_paths=()):
    views = Path(views_dir)
    spare = archive_path or missed_hunt_path or open_tasks
    snapshot = (empty_snapshot() if spare and not (views / 'streams.json').is_file()
                else load_views(views, with_seen_links='://' in prompt))
    if excluded_paths:
        for card in snapshot["streams"].values():
            retired = {s["eid"] for s in card["spans"] if s["source_path"] in excluded_paths}
            if retired:
                for slot in ("spans", "slot_a", "slot_b", "slot_c"):
                    card[slot] = [item for item in card[slot] if item.get("eid") not in retired]
    return route_snapshot(snapshot, prompt, cwd, turn_kind, max_tokens, deadline_ms, now, tz_name, clean_slate,
                          archive_path, missed_hunt_path, open_tasks=open_tasks, allowed_scopes=allowed_scopes,
                          verify_cap_ms=verify_cap_ms, whisper=whisper)


def _named(name, sid, prompt):
    words = cold_archive._tokens(prompt)
    if cold_archive._name_hit(name, words) or cold_archive._name_hit(sid, words):
        return True
    name_words = set(cold_archive._tokens(name)) or set(cold_archive._tokens(sid))
    return len(set(words) & name_words) >= min(2, len(name_words)) > 0 and bool(set(_terms(prompt)) & name_words)


def _name_overlap(name, sid, prompt):
    return len(set(_terms(prompt)) & set(_terms(name + ' ' + sid)))


def _wake_dusty(archive_path, prompt, streams, end, stat_cache, deadline_ms, allowed_scopes=None, late=None):
    remaining = (end - time.monotonic()) * 1000
    if remaining <= 0 or not cold_archive.warm_reader(archive_path, timeout_ms=remaining):
        return []
    budget = min(max(5.0, deadline_ms * 0.5), (end - time.monotonic()) * 1000)
    if budget <= 0:
        return []
    cards = cold_archive.wake_archived_cards(archive_path, prompt, exclude_sids=set(streams), limit=3,
                                             deadline_ms=budget, stat_cache=stat_cache, allowed_scopes=allowed_scopes, late=late)
    return [card for card in cards
            if (card['spans'] or card['slot_a'] or card['slot_c']) and _named(card['name'], card['sid'], prompt)]


def route_snapshot(snapshot, prompt, cwd=None, turn_kind='turn', max_tokens=480,
                   deadline_ms=SAFETY_MS, now=None, tz_name=None, clean_slate=False, archive_path=None,
                   missed_hunt_path=None, open_tasks=None, allowed_scopes=None, verify_cap_ms=SAFETY_MS, whisper=''):
    """The packet for one prompt. When a time limit cut the work short, the packet starts with a line that says so, and
    so does a whisper that was cut short."""
    late = []
    if whisper.startswith(NOTICE):
        late.append('whisper')
        whisper = whisper[len(NOTICE):].lstrip()
    packet = _route(snapshot, prompt, cwd, turn_kind, max_tokens, deadline_ms, now, tz_name, clean_slate, archive_path,
                    missed_hunt_path, open_tasks, allowed_scopes, verify_cap_ms, whisper, late)
    return noted(packet) if late and max_tokens > 0 else packet


def _route(snapshot, prompt, cwd, turn_kind, max_tokens, deadline_ms, now, tz_name, clean_slate, archive_path,
           missed_hunt_path, open_tasks, allowed_scopes, verify_cap_ms, whisper, late):
    """With allowed_scopes set, cards, dusty archive cards, learned hints and the owner's private lines outside
    those scopes are dropped before scoring, and scores use only the allowed cards. A card with no scope is dropped.
    Normal turns may include an archive whisper at 300 tokens or a short matching milestone at any budget.
    Both must fit alongside protected owner rules. On a first turn the whisper is cut to TAP_SMALL."""
    limit = max(0, min(int(max_tokens), 150 if turn_kind == 'post_compact' else 495))
    clock = live_cards._date(now or datetime.now(timezone.utc))
    if snapshot.get('ledger') and 'version' in snapshot:
        root = Path(snapshot['ledger']) / 'views'
        if _control_version(root) != snapshot['version']:
            snapshot = load_views(root, with_seen_links=snapshot['with_seen_links'])
    if snapshot.get('owner_entries'):
        snapshot = dict(snapshot, owner=owner_in_force(snapshot['owner'], snapshot['owner_entries'], clock))
    hot_sids = snapshot['streams']
    if allowed_scopes is not None:
        private = 'private' in allowed_scopes
        snapshot = _restricted(snapshot, allowed_scopes)
        if not private:
            missed_hunt_path = None
    tap = (whisper.splitlines() if whisper and limit >= 300 and turn_kind in ('turn', 'first_turn')
           and (allowed_scopes is None or 'private' in allowed_scopes) else [])
    owner_valid = owner_total = 0
    keep = ()
    query = set(_terms(prompt)) | _compounds(prompt, snapshot)
    if snapshot['owner'] and snapshot.get('ledger'):
        owner_lines = snapshot['owner'].splitlines()
        clean = clean_slate or CLEAN_SLATE_PREFIX.match(prompt)
        owner_lines, keep = _lift(owner_lines, _owner_all(snapshot, clock), '' if clean else prompt, None if clean else cwd)
        if keep:
            def rank(line):
                if line == live_cards.OWNER_INDEX:
                    return -1
                cite = _owner_cite(line)
                return keep.index(cite[0]) if cite and cite[0] in keep else len(keep)
            owner_lines.sort(key=rank)
        live, owner_valid, owner_total = _owner_live(owner_lines, snapshot['ledger'])
        snapshot = dict(snapshot, owner='\n'.join(live))
    if clean_slate or CLEAN_SLATE_PREFIX.match(prompt):
        return _clean_slate(snapshot['owner'].strip(), limit)
    seen = [seen_links.header(url, entry) for url, entry in
            seen_links.lookup(snapshot.get('seen_links'), prompt, allowed_scopes=allowed_scopes)]
    end = time.monotonic() + max(0, deadline_ms) / 1000
    if re.search(r'\b(?:links?|articles?|papers?|sources?|references?)\b', prompt, re.I) and re.search(r'\b(?:share|shared|send|sent|give|gave|quote|cite|my)\b', prompt, re.I):
        query.add('links')
    window = parse_time_window(prompt, now, tz_name)
    personal = bool(re.search(r"\b(my|mine|I sent|I gave you|I shared)\b", prompt, re.I))
    streams = snapshot['streams']
    documents = snapshot['documents']
    average = snapshot['average']
    ranked = []
    here = {Path(cwd).name.casefold(), live_cards._slug(live_cards.project_name(cwd))} if cwd else set()
    roots = {term.removesuffix('s') for term in query}
    for sid, card in streams.items():
        if time.monotonic() >= end:
            late.append('ranking')
            break
        doc = documents[sid]
        overlap = query & doc.keys()
        opaque = bool(live_cards.UUID_LIKE.fullmatch(sid.rpartition('/')[2].removeprefix('dataset:')))
        alias = 0 if opaque else sum(1 for term in query if any(pair[0] == sid for pair in snapshot['alias'].get(term, [])))
        if not overlap and not alias and not (window and not query and card['slot_c']):
            continue
        name_hit = sid in query or bool(query.intersection(_terms(card['name'] + ' ' + sid)))
        score = 6.0 * name_hit + 2.0 * alias
        named = {term.removesuffix('s') for term in _terms(sid)}
        if named <= roots:
            score += 3.0 * len(named)
        for term in sorted(overlap):
            df = snapshot['frequencies'][term]
            idf = math.log(1 + (len(documents) - df + .5) / (df + .5))
            count = doc[term]
            score += idf * count * 2.2 / (count + 1.2 * (.25 + .75 * sum(doc.values()) / average))
        distinct = {term[:-1] if term[:-1] in overlap else term for term in overlap}
        floor = .5 if len(distinct) > 1 or any(snapshot['frequencies'][term] == 1 for term in overlap) else 1.2
        if window and overlap and floor > .5 and _in_window(card, window, ('slot_b', 'slot_c')):
            floor = .5
        if score < floor and not (window and not query) and not name_hit and not alias:
            continue
        if opaque:
            score *= .1
        if here & {sid.casefold(), card['name'].casefold()}:
            score += 2
        age = max(0, (clock - live_cards._date(card['source_max_ts'])).total_seconds() / 86400)
        score += math.exp(-age / 3)
        if personal and card.get('corpus') == 'owner':
            score += 10
        ranked.append((score, sid))
    verified_cache = {}
    stat_cache = {}
    verify_end = None

    def verified(sid):
        nonlocal verify_end
        if verify_end is None:
            verify_end = min(end, time.monotonic() + verify_cap_ms / 1000)
        left = max(0, (verify_end - time.monotonic()) * 1000)
        card = live_cards.verify_card_spans(streams[sid], deadline_ms=left, now=clock, stat_cache=stat_cache)
        if card.get('late'):
            late.append('quotes')
        return card
    ordered = sorted(ranked, key=lambda pair: (personal and streams[pair[1]].get('corpus') == 'third_party', -pair[0], pair[1]))
    selected = ordered[:3]
    if 'links' in query:
        def index_like(sid):
            return bool(re.search(r'index|reading|papers', streams[sid]['name'] + ' ' + sid, re.I))
        owner_links = 'links:owner' if any(streams.get('links:owner', {}).get(slot) for slot in ('slot_a', 'slot_b', 'slot_c', 'links')) else None
        def verified_index(sid):
            verified_cache[sid] = verified(sid)
            return any(item.get('spans') for item in verified_cache[sid]['slot_b'])
        curated = next((sid for _, sid in ordered if index_like(sid) and any(item.get('spans') for item in streams[sid]['slot_b'])
                        and verified_index(sid)), None)
        sources = [sid for sid in (curated, owner_links) if sid]
        if sources:
            target = next((sid for _, sid in ordered if sid not in sources and not index_like(sid) and sid != 'links:owner'), None)
            primary = [curated, target, owner_links] if curated else [owner_links, target]
            selected = [(0, sid) for sid in primary if sid]
    reminder = ""
    if (not tap and not window and selected and turn_kind in ('turn', 'first_turn')
            and (allowed_scopes is None or 'private' in allowed_scopes) and time.monotonic() < end):
        milestone_cards = [
            streams[sid] for _, sid in selected
            if streams[sid].get('state') == 'active' and streams[sid].get('scope') == 'private'
            and streams[sid].get('slot_c')
        ]
        if milestone_cards:
            from . import tap_shoulder
            reminder = tap_shoulder.milestone(milestone_cards, prompt, end)
            if reminder:
                tap = [reminder]
    if (archive_path and not reminder and _terms(prompt)
            and not any(_named(streams[sid]['name'], sid, prompt) for _, sid in selected)):
        woken = _wake_dusty(archive_path, prompt, hot_sids, end, stat_cache, deadline_ms, allowed_scopes, late)
        dusty = max(woken, key=lambda card: _name_overlap(card['name'], card['sid'], prompt), default=None)
        hot_best = max((_name_overlap(streams[sid]['name'], sid, prompt) for _, sid in selected), default=-1)
        if dusty and _name_overlap(dusty['name'], dusty['sid'], prompt) > hot_best:
            streams = {**streams, dusty['sid']: dict(dusty, spans=dusty['spans'] + dusty['invalid_spans'])}
            verified_cache[dusty['sid']] = dusty
            selected = [(0, dusty['sid'])] + selected[:2]
    hints = []
    if missed_hunt_path and time.monotonic() < end and Path(missed_hunt_path).is_file():
        from . import missed_hunt
        hints = missed_hunt.verified_hints(missed_hunt_path, prompt, deadline=end)
    if time.monotonic() >= end:
        late.append('lookup')
    active_tasks = list(open_tasks) if (turn_kind == 'post_compact' and open_tasks) else []
    truth = (workspace_truth.line(snapshot['ledger'], cwd, min(workspace_truth.LINE_TOKENS, limit // 2)) if snapshot.get('ledger')
             and (allowed_scopes is None or 'private' in allowed_scopes) else '')
    truth_room = tokens(truth) + 1 if truth else 0
    if not active_tasks:
        limit -= truth_room
    brief = (session_brief.pick(snapshot.get('briefs'), cwd)
             if turn_kind in ('session_start', 'first_turn') else '')
    if cwd and not selected and not brief and turn_kind in ('session_start', 'post_compact'):
        selected = [(0, sid) for sid in here if streams.get(sid, {}).get('state') == 'active'][:1]
    recall_room = CARD_ROOM if hints or any(sid != 'decisions:global' for _, sid in selected) else 0
    brief_room = 0
    if brief:
        suffix = 1 + tokens(' | brief:9 threads')
        brief_lines = brief.splitlines()
        while len(brief_lines) > 1 and tokens('\n'.join(brief_lines)) + suffix > min(session_brief.BRIEF_TOKENS, limit - session_brief.RULES_TOKENS - recall_room):
            brief_lines.pop()
        brief = '\n'.join(brief_lines) if len(brief_lines) > 1 else ''
        brief_room = tokens(brief) + suffix if brief else 0
        limit -= brief_room
    if not selected and not hints and not active_tasks and not seen and not tap and not brief and not truth and not snapshot['owner'].strip() and not any(card['state'] == 'active' for card in streams.values()):
        return ''
    if window and len(selected) > 1 and 'links' not in query:
        if any(_in_window(streams[sid], window, ('slot_c',)) for _, sid in selected):
            selected = [pair for pair in selected if _in_window(streams[pair[1]], window, ('slot_b', 'slot_c'))]
    owner = snapshot['owner'].strip()
    receipt_room = tokens('[ColdMemory: 495 tok | L0:8 rules | L1:99 streams | L2:3 cards | verified 99/99]') + 1
    task_lines = []
    owner_lines = owner.splitlines() if owner else []
    recall_room = min(recall_room, max(0, limit - receipt_room) // 2)
    if owner_lines:
        limit = owner_memory.context_limit(owner_lines, limit, receipt_room + (60 if active_tasks else recall_room // 2))
    whole_owner = list(owner_lines)
    saved = (tokens(live_cards.OWNER_INDEX) - tokens(COMPACT_OWNER_INDEX)
             if recall_room and (reminder or turn_kind == 'post_compact') and live_cards.OWNER_INDEX in owner_lines else 0)
    if limit - receipt_room - _joined_tokens(_sized(owner)) - 1 >= CARD_ROOM // 2:
        recall_room = 0
    if active_tasks:
        from . import wip_state
        if owner_lines and (limit - tokens(owner) - receipt_room - 1) < 60:
            max_task_room = max(0, limit - receipt_room)
            top_only = wip_state.render_compact_tasks(active_tasks[:1], max_task_room)
            min_task_room = tokens(top_only) + 1 if top_only else 0
            _fit_owner(owner_lines, limit - receipt_room - 1 - min_task_room, query, keep)
            owner = '\n'.join(owner_lines)
        avail_for_tasks = limit - (tokens(owner) + 1 if owner else 0) - receipt_room
        task_budget = min(140, max(0, avail_for_tasks))
        task_block = wip_state.render_compact_tasks(active_tasks, task_budget)
        if task_block:
            task_lines = task_block.splitlines()
    elif owner_lines:
        topic = turn_kind == 'turn' and limit >= 300 and bool(tap)
        reserve = min(TOPIC_ROOM, tokens('\n'.join(tap)) + 1) if topic else 0
        _fit_owner(owner_lines, saved + limit - receipt_room - min(reserve + recall_room, max(reserve, (limit - receipt_room) * 2 // 3)), query, keep)
        if topic:
            _make_room(owner_lines, limit - receipt_room - TOPIC_ROOM, query, best_effort=True, keep=keep)
        tap = tap if topic else _trim_tap(tap, TAP_SMALL)
        if tap:
            room = limit - receipt_room - tokens('\n'.join(tap)) - 1
            if not _make_room(owner_lines, room, query, keep=keep):
                saved = tokens(live_cards.OWNER_INDEX) - tokens(COMPACT_OWNER_INDEX)
                if reminder and live_cards.OWNER_INDEX in owner_lines and _make_room(owner_lines, room + saved, query, keep=keep):
                    owner_lines[owner_lines.index(live_cards.OWNER_INDEX)] = COMPACT_OWNER_INDEX
                else:
                    tap = []
        owner = '\n'.join(owner_lines)
    if saved:
        owner = owner.replace(live_cards.OWNER_INDEX, COMPACT_OWNER_INDEX)
    lines = [owner] if owner else []
    if task_lines:
        lines.extend(task_lines)
    lines.extend(seen)
    lines.extend(tap)
    rules = _rule_count(owner.splitlines()) if owner else 0
    world_count = 0
    world_text = None
    if turn_kind in ('session_start', 'post_compact', 'first_turn'):
        world = []
        for name in snapshot['world'].splitlines():
            if tokens('World: ' + ', '.join(world + [name])) <= 100:
                world.append(name)
        if world:
            world_text = 'World: ' + ', '.join(world)
            lines.append(world_text)
            world_count = len(world)
    used, valid, total = 0, owner_valid, owner_total
    l2 = []
    l2_size = _size()
    room = limit - _joined_tokens(_sized('\n'.join(lines))) - receipt_room
    withheld = bool(world_text and selected and (room < 80 or room - 1 < 280))
    if world_text and (withheld or room < 0):
        lines.remove(world_text)
        room = limit - tokens('\n'.join(lines)) - receipt_room
    card_budget = min(400, max(0, room - 1))
    any_evidence = False
    for card_index, (_, sid) in enumerate(selected):
        card = verified_cache.get(sid) or verified(sid)
        total += len(streams[sid].get('spans', []))
        valid += len(card['spans'])
        candidates = []
        summaries = set()
        for slot, label in (('slot_a', 'T0_OWNER'), ('slot_b', 'reality'), ('slot_c', 'agent says')):
            items = card[slot]
            if slot == 'slot_a':
                items = [item for item in items if claim_admission.in_window(item.get('valid_from'), item.get('valid_until'), clock)]
            if window and slot != 'slot_a':
                items = [item for item in items if window[0] <= live_cards._date(item['timestamp']) < window[1]]
            if window and slot in ('slot_b', 'slot_c'):
                noun = 'milestones' if slot == 'slot_c' else 'outcomes'
                count = len(items)
                if slot == 'slot_c':
                    key = live_cards._stamp(window[0]) + '/' + live_cards._stamp(window[1])
                    count = card.get('milestone_counts', {}).get(key, count)
                summaries.add(f'{count} {noun} in window')
                candidates.append(f'{count} {noun} in window')
            ordered = list(reversed(items))
            if slot == 'slot_a':
                ordered = _beyond_owner(_cover_query(ordered, query), query, owner_lines, stat_cache)
            if slot == 'slot_b':
                ordered = sorted(items, key=lambda i: (not bool(re.match(r'^\s*(?:\*\*)?(?:Verdict|Status)(?:\*\*)?\s*:', i['quote'], re.I)), -len(query.intersection(_terms(i['quote']))), i.get('spans', [{}])[0].get('line_lo', 0) if i.get('spans') else 0))[:3]
            if slot == 'slot_c':
                ordered = sorted(live_cards.dedupe_milestones(items), key=lambda i: i['timestamp'], reverse=True)
                asked = query.difference(_terms(card['name'] + ' ' + sid))
                ordered.sort(key=lambda i: (-len(asked.intersection(_terms(i.get('title', '') + ' ' + i['quote']))),
                                            live_cards.milestone_rank(i.get('title', '') + ' ' + i['quote'])))
            files_rendered = False
            for item in ordered:
                if slot == 'slot_c' and reminder and item.get('eid') and f"[eid:{item['eid'][:12]}]" in reminder:
                    continue
                if item.get('spans'):
                    evidence = live_cards.render_evidence(item, stat_cache=stat_cache)
                    if evidence:
                        candidates.append(evidence)
                    if item.get('files') and not files_rendered:
                        candidates.append('files: ' + ', '.join(item['files']))
                        files_rendered = True
                else:
                    tid = item.get('thread_id') or ''
                    cite = ('t3:' + tid) if (tid and len(tid) <= 48) else ('eid:' + item['eid'][:12])
                    attribution = ' '.join(str(item.get(key, '')) for key in ('provider', 'actor')).strip() if slot == 'slot_c' else ''
                    title = item.get('title') if slot == 'slot_c' else ''
                    quote = f"{title}: {item['quote']}" if title and title not in item['quote'] else item['quote']
                    candidates.append(f"{label} {attribution + ' ' if attribution else ''}{quote} [{cite}]")
        candidates += [f"{link['url']} [eid:{link['eid'][:12]}]" for link in card.get('links', [])]
        header = f"{sid} ({card.get('corpus', 'owner')}, {card['freshness']})"
        chunk = [header]
        if window:
            label = re.search(r'last night|overnight|yesterday|today|this week', prompt, re.I)[0].lower()
            chunk.append(f'{label} (overnight)' if label in ('last night', 'overnight') else label)
        chunk_size = _size(*chunk)
        has_evidence = False
        for candidate in candidates:
            candidate_size = _size(candidate)
            share = card_budget // min(2, len(selected)) if 'links' in query and len(selected) > 1 and card_index < 2 else card_budget
            cap = share
            if not has_evidence and card_index == 0 and len(selected) > 1:
                cap = max(share, card_budget - min(80, card_budget // 3)) if card_budget >= 200 else share
            elif not has_evidence:
                cap = card_budget

            def fits(size):
                return (_joined_tokens(l2_size, chunk_size, size) <= card_budget
                        and _joined_tokens(chunk_size, size) <= cap)
            if not has_evidence and candidate.startswith('agent says ') and not fits(candidate_size):
                candidate = _shorten(candidate, lambda line: fits(_size(line)))
                candidate_size = _size(candidate)
            if candidate and fits(candidate_size):
                chunk.append(candidate)
                chunk_size = _add(chunk_size, candidate_size)
                has_evidence = has_evidence or candidate not in summaries
        any_evidence = any_evidence or has_evidence
        if len(chunk) > 1 and (has_evidence or not tap):
            l2 += chunk
            l2_size = _add(l2_size, chunk_size)
            used += 1
    for hint in hints:
        if (tokens('\n'.join(l2 + [hint])) <= card_budget
                and tokens('\n'.join(lines + l2 + [hint])) + receipt_room <= limit):
            l2.append(hint)
    if withheld and not any_evidence and tokens('\n'.join(lines + [world_text] + l2)) + receipt_room <= limit:
        lines.append(world_text)
    if recall_room and not task_lines:
        rest = lines[1:] if owner else lines
        _fit_owner(whole_owner, saved + limit - receipt_room - tokens('\n'.join(rest + l2)) - 1, query, keep)
        refit = '\n'.join(whole_owner)
        if refit == snapshot['owner'].strip() or (_rule_count(whole_owner), tokens(refit)) > (rules, tokens(owner)):
            owner = refit
            if saved:
                owner = owner.replace(live_cards.OWNER_INDEX, COMPACT_OWNER_INDEX)
            lines = [owner, *rest]
            rules = _rule_count(whole_owner)
    lines += l2
    if brief:
        lines.insert(0, brief)
    if truth:
        lines.insert(0, truth)
    lead = [NOTICE] if late else []
    lines = lead + lines
    if not lines:
        return ''
    while True:
        if not lines:
            return ''
        used = sum(any(line.startswith(sid + ' (') for line in lines) for _, sid in selected) or int(bool(reminder) and reminder in lines)
        world_count = world_count if world_text in lines else 0
        rules = rules if owner in lines else 0
        body = '\n'.join(lines)
        briefed = bool(brief) and brief in lines
        receipt = (f'[ColdMemory: 0 tok | L0:{rules} rules | L1:{world_count} streams | L2:{used} cards | verified {valid}/{total}'
                   + (f" | brief:{sum(line.startswith('- ') for line in brief.splitlines())} threads]" if briefed else ']'))
        count = tokens(body + '\n' + receipt)
        for _ in range(3):
            receipt = re.sub(r': \d+ tok', f': {count} tok', receipt, count=1)
            # Replacing one number leaves the word count unchanged. Only the length bound can grow.
            length_bound = (len(body) + 1 + len(receipt) + 2) // 3
            if length_bound <= count:
                break
            count = length_bound
        text = (body + '\n' + receipt).lstrip()
        if lines in (lead + [owner], lead + [truth, owner]) or tokens(text) <= limit + truth_room + (brief_room if briefed else 0):
            return text
        if world_text in lines:
            lines.remove(world_text)
            world_count = 0
        elif briefed and lines[-1] == owner:
            lines.remove(brief)
        elif lines:
            lines.pop()
            if lines and (any(lines[-1].startswith(sid + ' (') for _, sid in selected)
                          or (task_lines and lines[-1] == task_lines[0])):
                lines.pop()
            if not lines:
                rules = used = world_count = 0
        else:
            return ''
