"""Merge two ColdMemory vaults into a new one, deterministically and without losing a decision.

A vault is a folder with Markdown notes under notes/ and the decision ledger under _ledger/<scope>/ (the layout
`coldmemory decide --store VAULT` writes). The owner's standing rules under _ledger/<scope>/rules/ merge the same way
as the decisions beside them. Per decision key, in order:

- same words, window, why-nots and depends in both: kept once (the locked one if only one is locked);
- one locked, the other not: the locked one stays and the unlocked one is saved to history/;
- one side's supersedes chain holds the other's words: the newer one stays, the older one is history;
- otherwise, the two differ: a conflict. Vault A's decision stays in force, B's is saved to history/, and both are
  listed in MERGE_CONFLICTS.json; the command exits 1.

A value set aside by the merge is saved with its window closed at the moment it was decided, so no as-of question
can serve it. A key forgotten in one vault stays forgotten when the other still holds the retracted words. Memory
controls in either vault carry over, the stricter mode winning, so a key one vault withheld, kept incognito or
forgot stays hidden; its files are copied as they are and never reported, the newest staying current. Notes that
differ at the same path keep A's file and save B's beside it as <name>.conflict-<hash>.md, also listed as a conflict.
A rule's turns.jsonl:<line> source follows its turn to the merged line; a rule file that does not load (a symlink,
not private, or without a header) is listed as skipped.
History files and turns.jsonl lines are unioned without duplicates; the winning side's history keeps its file names
so its supersedes chain stays intact. Conflicts listed in either vault's MERGE_CONFLICTS.json carry forward until
you remove them from that file. merge(A, A) == A and merging B again changes nothing. Runtime files (locks, write
receipts, views, access policy) are not merged. The vault files are written to a temporary folder and appear in OUT
with one rename; notes/ is then indexed there (the index records OUT's own path), so `coldmemory ask --store OUT
--local-unsigned` answers at once. Until indexing ends OUT holds a .merge-incomplete marker: if indexing fails, OUT
is removed again; if the run is killed, the marker stays and a later merge refuses OUT until you delete it. Nothing
the merge did not just create is ever deleted.
"""

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

from . import cartridge_spec as spec, ingest, ledger, memory_control, plain_error

CONFLICTS = "MERGE_CONFLICTS.json"
INDEX_ID = "vault"
EPOCH = "1970-01-01T00:00:00+00:00"
INCOMPLETE = ".merge-incomplete"
MODES = ("withhold", "incognito", "forget")
CITED = re.compile(r"^((?:source: )?turns\.jsonl:)(\d+)(?=\r?$)", re.M)


def _sha(data):
    return hashlib.sha256(data).hexdigest()[:8]


def _real(vault, *parts):
    """vault/parts as a folder, or None when it is missing or any step below vault is a symlink."""
    path = vault
    for part in parts:
        path = path / part
        if path.is_symlink() or not path.is_dir():
            return None
    return path


def _files(root):
    """{relative path: bytes} of regular, non-hidden files under root; symlinks are never followed."""
    found, skipped = {}, []
    if root is None:
        return found, skipped
    for folder, names, files in os.walk(root):
        names[:] = sorted(n for n in names if not n.startswith(".") and not (Path(folder) / n).is_symlink())
        for name in sorted(files):
            path = Path(folder) / name
            if name.startswith("."):
                continue
            if path.is_symlink() or not path.is_file():
                skipped.append(str(path))
                continue
            found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found, skipped


def _view(d):
    return {"quote": d.quote, "decided": d.decided, "locked": d.locked}


def _set_aside(plan, d, mark):
    """d's file text for history/, its window closed when it was decided so it is never in force again."""
    text = ledger._closed(d, (f"superseded_by: {d.key}", f"merge: {mark}"), d.valid_from or d.decided or EPOCH)
    return plan.cited(d.path, text.encode())


def _renumber(text, moved):
    return CITED.sub(lambda m: f"{m[1]}{moved.get(int(m[2]), m[2])}", text)


def _stamp(d):
    return f"{d.key}@{''.join(c for c in d.decided if c.isdigit())[:14]}"


class _Plan:
    def __init__(self):
        self.tree, self.moved = {}, {}
        self.report = {"added": [], "identical": 0, "superseded": [], "locked_kept": [], "retracted": [],
                       "conflicts": [], "skipped": []}

    def cited(self, path, data):
        """data, the bytes of the ledger file at path, with a rule's source line renumbered for the merged turns."""
        moved = self.moved.get(path.parent.parent if path.parent.name == "history" else path.parent)
        if not moved:
            return data
        head, end, body = data.partition(b"\n---")
        return _renumber(head.decode("utf-8", "surrogateescape"), moved).encode("utf-8", "surrogateescape") + end + body

    def read(self, path):
        return self.cited(path, path.read_bytes())

    def history(self, scope, name, data):
        """Add a history file unless the same bytes are already there; return its path."""
        prefix = f"_ledger/{scope}/history/"
        for rel, held in self.tree.items():
            if rel.startswith(prefix) and held == data:
                return rel
        rel, number = f"{prefix}{name}.md", 1
        while rel in self.tree:
            number += 1
            rel = f"{prefix}{name}-m{_sha(data)}{'' if number == 2 else f'-{number}'}.md"
        self.tree[rel] = data
        return rel


def _decisions(folder):
    current, history = {}, []
    if folder is not None:
        for path in sorted(folder.glob("*.md")):
            if not path.is_symlink() and (d := ledger._read(path)) and d.key == path.stem:
                current[d.key] = d
        if (past := _real(folder, "history")) is not None:
            history = [p for p in sorted(past.glob("*.md")) if p.is_file() and not p.is_symlink()]
    return current, history


def _descends(folder, newer, older):
    if _real(folder, "history") is None:
        return False
    return older.quote in {v.quote for v in ledger.chain(folder, newer)[1:]}


def _same(a, b):
    return (a.quote, a.why_not, a.valid_from, a.valid_until, a.depends) == \
        (b.quote, b.why_not, b.valid_from, b.valid_until, b.depends)


def _retracted(history, quote):
    for path in history:
        d = ledger._read(path)
        if d and d.retracted and d.quote == quote:
            return d
    return None


def _merge_key(plan, scope, key, a, b, fa, fb):
    """Choose the decision in force for key. Return (winning side, the set-aside decision and its mark, or None)."""
    entry = {"scope": scope, "key": key}
    if _same(a, b):
        win = b if b.locked and not a.locked else a
        plan.tree[f"_ledger/{scope}/{key}.md"] = plan.read(win.path)
        plan.report["identical"] += 1
        return ("b" if win is b else "a"), None
    if a.locked != b.locked:
        win, lose = (a, b) if a.locked else (b, a)
        plan.tree[f"_ledger/{scope}/{key}.md"] = plan.read(win.path)
        plan.report["locked_kept"].append({**entry, "kept_from": "a" if win is a else "b", "kept": _view(win),
                                           "rejected": _view(lose)})
        return ("a" if win is a else "b"), (lose, "rejected-unlocked", plan.report["locked_kept"][-1], "saved_to")
    a_newer, b_newer = _descends(fa, a, b), _descends(fb, b, a)
    if a_newer and b_newer:
        a_newer = ledger._seconds(a.decided) >= ledger._seconds(b.decided)
        b_newer = not a_newer
    if a_newer != b_newer:
        win, lose = (a, b) if a_newer else (b, a)
        plan.tree[f"_ledger/{scope}/{key}.md"] = plan.read(win.path)
        plan.report["superseded"].append({**entry, "kept_from": "a" if a_newer else "b", "kept": _view(win),
                                          "retired": _view(lose)})
        return ("a" if a_newer else "b"), None
    plan.tree[f"_ledger/{scope}/{key}.md"] = plan.read(a.path)
    plan.report["conflicts"].append({**entry, "kind": "decision", "a": _view(a), "b": _view(b), "in_force": "a"})
    return "a", (b, "conflict", plan.report["conflicts"][-1], "b_saved_to")


def _controls(scope, fa, fb, turns, moved):
    """Both vaults' memory controls, their sources renumbered for the merged turns; the stricter mode wins. Only the
    private scope has controls."""
    union = {}
    for folder, lines in zip((fa, fb), moved) if scope == "private" else ():
        for key, rule in (memory_control.policy(folder) if folder is not None else {}).items():
            held = union.setdefault(key, {"mode": rule["mode"], "sources": [], "hashes": [], "rules": []})
            held["mode"] = max(held["mode"], rule["mode"], key=MODES.index)
            held["sources"] += [_renumber(source, lines) for source in rule.get("sources", ())]
            held["hashes"] = sorted({*held["hashes"], *rule.get("hashes", ())})
            held["rules"] = list(dict.fromkeys([*held["rules"], *rule.get("rules", ())]))
    for key, rule in union.items():
        rule["sources"] = sorted({*rule["sources"], *(f"turns.jsonl:{n}" for n, line in enumerate(turns, 1)
                                                      if memory_control.blocked({key: rule}, _said(line)))})
    return union


def _field(data, name):
    head = data.decode("utf-8", "replace").split("\n---", 1)[0]
    return next((line[len(name) + 2:] for line in reversed(head.splitlines()) if line.startswith(f"{name}: ")), "")


def _keep_controlled(plan, scope, key, fa, fb):
    """Copy a controlled key's current files as they are, since the ledger hides them from the merge: the newest
    stays current and any other copy goes to history/."""
    found = [plan.read(path) for folder in (fa, fb) if folder is not None for path in [folder / f"{key}.md"]
             if path.is_file() and not path.is_symlink()]
    newest = sorted(dict.fromkeys(found), key=lambda data: -ledger._seconds(_field(data, "decided")))
    for data in newest[:1]:
        plan.tree[f"_ledger/{scope}/{key}.md"] = data
    for data in newest[1:]:
        plan.history(scope, f"{key}@{_sha(data)}", data)


def _hiding(controls, key, source):
    """The controls that hide this rule file, as memory_control.hidden decides it."""
    return [rule for name, rule in controls.items() if key == name or key in rule["rules"] or source in rule["sources"]]


def _controlled_rules(plan, controls, fa, fb):
    """The rule keys to copy unreported: one vault's current file, or all it still has of the key, is hidden. A copy
    the other vault still shows is hidden too, by adding the key to the controls that hide the first."""
    found, shown = {}, set()
    for folder in (fa, fb):
        for sub in (folder, _real(folder, "history")) if folder is not None else ():
            for path in sorted(sub.glob("*.md")) if sub is not None else ():
                key = path.stem.partition("@")[0]
                if path.is_symlink() or not path.is_file() or (sub != folder and (folder / f"{key}.md").is_file()):
                    continue
                hiding = _hiding(controls, key, _field(plan.read(path), "source"))
                if hiding:
                    found.setdefault(key, []).extend(hiding)
                elif sub == folder:
                    shown.add(key)
    for key in sorted(found.keys() & shown):
        for rule in found[key]:
            if key not in rule["rules"]:
                rule["rules"].append(key)
    return found.keys()


def _said(line):
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row.get("quote") if isinstance(row, dict) else None


def _merge_turns(fa, fb):
    """The merged turns.jsonl lines, and for each vault {its line number: the merged one}."""
    turns, moved = [], []
    for folder in (fa, fb):
        path = folder / "turns.jsonl" if folder is not None else None
        lines = path.read_bytes().splitlines() if path and path.is_file() and not path.is_symlink() else []
        held, numbers = {}, {}
        for number, line in enumerate(turns, 1):
            held.setdefault(line, []).append(number)
        for number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            if line in held:
                numbers[number] = held[line].pop(0) if len(held[line]) > 1 else held[line][0]
            else:
                turns.append(line)
                numbers[number] = len(turns)
        moved.append(numbers)
    return turns, moved


def _merge_book(plan, scope, fa, fb, controlled):
    """Merge one folder of decisions and its history/: a scope's own, or its rules/."""
    cur_a, hist_a = _decisions(fa)
    cur_b, hist_b = _decisions(fb)
    for key in sorted(controlled):
        _keep_controlled(plan, scope, key, fa, fb)
    winners, set_aside = {}, []
    for key in sorted((cur_a.keys() | cur_b.keys()) - controlled):
        a, b = cur_a.get(key), cur_b.get(key)
        if a and b:
            winners[key], aside = _merge_key(plan, scope, key, a, b, fa, fb)
            set_aside += [aside] if aside else []
            continue
        only, side, other_history = (a, "a", hist_b) if a else (b, "b", hist_a)
        winners[key] = side
        gone = _retracted([p for p in other_history if p.stem.partition("@")[0] == key], only.quote)
        if gone:
            plan.report["retracted"].append({"scope": scope, "key": key, "retracted_in": "b" if side == "a" else "a",
                                             "quote": only.quote, "retracted_at": gone.retracted_at})
            continue
        plan.tree[f"_ledger/{scope}/{key}.md"] = plan.read(only.path)
        plan.report["added"].append({"kind": "decision", "scope": scope, "key": key, "from": side})
    sides = [("a", p) for p in hist_a] + [("b", p) for p in hist_b]
    sides.sort(key=lambda s: (s[0] != winners.get(s[1].stem.partition("@")[0], "a"),))
    for _, path in sides:
        plan.history(scope, path.stem, plan.read(path))
    for d, mark, item, field in set_aside:
        item[field] = plan.history(scope, _stamp(d), _set_aside(plan, d, mark))


def _merge_rules(plan, scope, fa, fb, controls, moved):
    plan.moved.update((folder, lines) for folder, lines in zip((fa, fb), moved) if folder is not None)
    controlled = _controlled_rules(plan, controls, fa, fb)
    for folder in (fa, fb):
        if folder is not None:
            loaded = _decisions(folder)[0]
            plan.report["skipped"] += [str(path) for path in sorted(folder.glob("*.md"))
                                       if path.stem not in loaded and path.stem not in controlled]
    _merge_book(plan, f"{scope}/rules", fa, fb, controlled)


def _merge_scope(plan, scope, fa, fb):
    turns, moved = _merge_turns(fa, fb)
    controls = _controls(scope, fa, fb, turns, moved)
    _merge_book(plan, scope, fa, fb, controls.keys())
    rules_a, rules_b = (_real(folder, "rules") if folder is not None else None for folder in (fa, fb))
    _merge_rules(plan, scope, rules_a, rules_b, controls, moved)
    if turns:
        plan.tree[f"_ledger/{scope}/turns.jsonl"] = b"\n".join(turns) + b"\n"
    if controls:
        plan.tree[f"_ledger/{scope}/{memory_control.STATE}"] = json.dumps(controls, sort_keys=True).encode()


def _conflict_name(rel, data, taken):
    stem, dot, suffix = rel.rpartition(".")
    head, tail = (stem, f".{suffix}") if dot else (rel, "")
    name, number = f"{head}.conflict-{_sha(data)}{tail}", 1
    while taken.get(name, data) != data:
        number += 1
        name = f"{head}.conflict-{_sha(data)}-{number}{tail}"
    return name


def _merge_notes(plan, a, b):
    notes_a, skipped_a = _files(_real(a, "notes"))
    notes_b, skipped_b = _files(_real(b, "notes"))
    plan.report["skipped"] += skipped_a + skipped_b
    taken = {**notes_b, **notes_a}
    for rel in sorted(notes_a.keys() | notes_b.keys()):
        da, db = notes_a.get(rel), notes_b.get(rel)
        if da is not None and db is not None:
            plan.tree[f"notes/{rel}"] = da
            if da == db:
                plan.report["identical"] += 1
                continue
            copy = _conflict_name(rel, db, taken)
            taken[copy] = db
            plan.tree[f"notes/{copy}"] = db
            plan.report["conflicts"].append({"kind": "note", "path": f"notes/{rel}", "in_force": "a",
                                             "a_sha256": hashlib.sha256(da).hexdigest(),
                                             "b_sha256": hashlib.sha256(db).hexdigest(), "b_saved_to": f"notes/{copy}"})
        else:
            plan.tree[f"notes/{rel}"] = da if da is not None else db
            plan.report["added"].append({"kind": "note", "path": f"notes/{rel}", "from": "a" if da is not None else "b"})


def _scopes(vault):
    root = _real(vault, "_ledger")
    if root is None:
        return set()
    return {p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink() and p.name != "public"
            and ledger.KEY.fullmatch(p.name)}


def _open_conflicts(vault):
    """The conflict records an earlier merge left in vault, which stay until the owner removes them."""
    path = vault / CONFLICTS
    if path.is_symlink() or not path.is_file():
        return []
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []


def _moved(tree, vault, rel):
    """Where the file an earlier conflict record names in vault ended up in the merged tree, or None."""
    parts = Path(rel).parts if isinstance(rel, str) else ()
    if not parts or Path(rel).is_absolute() or any(p in ("", ".", "..") for p in parts):
        return None
    folder = _real(vault, *parts[:-1])
    path = folder / parts[-1] if folder is not None else None
    if path is None or path.is_symlink() or not path.is_file():
        return None
    data = path.read_bytes()
    if tree.get(rel) == data:
        return rel
    return next((name for name in sorted(tree) if tree[name] == data), None)


def _by_digest(tree, rel, digest):
    """rel when it still holds the bytes with this SHA-256 in the merged tree, else where they are now, or None."""
    def held(name):
        return hashlib.sha256(tree[name]).hexdigest() == digest
    if isinstance(rel, str) and rel in tree and held(rel):
        return rel
    return next((name for name in sorted(tree) if held(name)), None)


def plan(vault_a, vault_b):
    result = _Plan()
    _merge_notes(result, vault_a, vault_b)
    for scope in sorted(_scopes(vault_a) | _scopes(vault_b)):
        _merge_scope(result, scope, _real(vault_a, "_ledger", scope), _real(vault_b, "_ledger", scope))
    conflicts = result.report["conflicts"]
    for vault in (vault_a, vault_b):
        for item in _open_conflicts(vault):
            for field in ("b_saved_to", "saved_to"):
                if field in item:
                    item[field] = _moved(result.tree, vault, item[field])
            if item.get("kind") == "note" and "a_sha256" in item:
                item["path"] = _by_digest(result.tree, item.get("path"), item["a_sha256"])
            if item not in conflicts:
                conflicts.append(item)
    return result


def _check_paths(a, b, out):
    for vault in (a, b):
        if not vault.is_dir():
            raise ValueError(f"{vault} is not a folder")
        if not (os.path.lexists(vault / "notes") or os.path.lexists(vault / "_ledger")):
            raise ValueError(f"{vault} is not a vault: it has no notes/ or _ledger/ folder, so there is nothing to "
                             f"merge (move its Markdown notes into {vault / 'notes'} first)")
    for vault in (a, b):
        if out == vault or out.is_relative_to(vault) or vault.is_relative_to(out):
            raise ValueError("--out must be a new folder outside both vaults")
    if out.is_dir() and not out.is_symlink() and os.path.lexists(out / INCOMPLETE):
        raise ValueError(f"--out {out} holds an interrupted merge ({INCOMPLETE}); delete that folder and run again")
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise ValueError(f"--out {out} already exists and is not an empty folder; nothing was written")


def _indexable(notes):
    for rel in notes:
        try:
            ingest.check_rel(rel)
            return True
        except ingest.Refused:
            continue
    return False


def _index(out, notes):
    """Index out/notes inside out; None when no note is a document the index reads."""
    if not _indexable(notes):
        return None
    bundle = spec.compile_bundle(out, INDEX_ID, [ingest.parse_source(f"obsidian:{out / 'notes'}")])
    spec.warm_index(bundle)
    return bundle.manifest["counts"]["notes"]


def _publish(tree, out, notes):
    """Write tree to out and index it; out is left as it was found unless every step succeeds."""
    existed = out.exists()
    tmp = out.with_name(f".{out.name}.merge-{os.getpid()}.tmp")
    tmp.mkdir(mode=0o700)
    try:
        for rel, data in sorted({**tree, INCOMPLETE: b""}.items()):
            path = tmp / rel
            ledger._mkdir(path.parent)
            spec._write(path, data)
        if existed:
            out.rmdir()
        os.rename(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    try:
        indexed = _index(out, notes)
        (out / INCOMPLETE).unlink()
        return indexed
    except BaseException as error:
        shutil.rmtree(out, ignore_errors=True)
        if existed:
            out.mkdir(mode=0o700)
        if isinstance(error, Exception):
            raise ValueError(f"could not index the merged notes ({error}); nothing was written") from error
        raise


def merge(vault_a, vault_b, out, dry_run=False):
    a, b = Path(vault_a).expanduser().resolve(), Path(vault_b).expanduser().resolve()
    out = Path(out).expanduser().absolute()
    out = out.parent.resolve() / out.name
    _check_paths(a, b, out)
    result = plan(a, b)
    report = {"vault_a": str(a), "vault_b": str(b), "out": str(out), "dry_run": dry_run, **result.report}
    if not dry_run:
        conflicts = json.dumps(report["conflicts"], indent=2, sort_keys=True) + "\n"
        notes = [rel.partition("/")[2] for rel in result.tree if rel.startswith("notes/")]
        report["indexed_notes"] = _publish({**result.tree, CONFLICTS: conflicts.encode()}, out, notes)
    return report


def _quote(view):
    return f'"{view["quote"]}"' + (" [locked]" if view["locked"] else "")


def _conflict_line(item):
    if item.get("kind") == "note":
        return f"  CONFLICT note {item.get('path')}: kept a; b saved to {item.get('b_saved_to')}"
    if isinstance(item.get("a"), dict) and isinstance(item.get("b"), dict):
        return (f"  CONFLICT {item.get('scope')}/{item.get('key')}: a {_quote(item['a'])} vs b {_quote(item['b'])}; "
                f"kept a in force, b saved to {item.get('b_saved_to')}")
    return f"  CONFLICT {json.dumps(item, sort_keys=True)}"


def render(report):
    verb = "would merge" if report["dry_run"] else "merged"
    lines = [f"{verb} {report['vault_a']} + {report['vault_b']} -> {report['out']}"]
    for item in report["added"]:
        name = item.get("path") or f"{item['scope']}/{item['key']}"
        lines.append(f"  add {item['kind']} {name} (from {item['from']})")
    for item in report["superseded"]:
        lines.append(f"  supersede {item['scope']}/{item['key']}: {_quote(item['retired'])} -> "
                     f"{_quote(item['kept'])} (newer in {item['kept_from']})")
    for item in report["retracted"]:
        lines.append(f"  keep forgotten {item['scope']}/{item['key']}: \"{item['quote']}\" "
                     f"(retracted in {item['retracted_in']})")
    for item in report["locked_kept"]:
        lines.append(f"  locked {item['scope']}/{item['key']}: kept {_quote(item['kept'])} from {item['kept_from']}; "
                     f"unlocked {_quote(item['rejected'])} saved to {item['saved_to']}")
    lines += [_conflict_line(item) for item in report["conflicts"]]
    for path in report["skipped"]:
        lines.append(f"  skipped (symlink, not a regular file, or a rule that does not load):{path}")
    lines.append(f"{len(report['added'])} added, {report['identical']} identical, {len(report['superseded'])} "
                 f"superseded, {len(report['locked_kept'])} locked kept, {len(report['retracted'])} kept forgotten, "
                 f"{len(report['conflicts'])} conflicts")
    if report["conflicts"]:
        lines.append(f"unresolved conflicts: see {CONFLICTS} in the merged vault; remove an entry once settled"
                     if not report["dry_run"] else "unresolved conflicts: nothing was written")
    return "\n".join(lines)


def run(args):
    try:
        report = merge(args.vault_a, args.vault_b, args.out, args.dry_run)
    except (OSError, ValueError) as error:
        print(f"coldmemory merge-vaults: {plain_error(error)}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render(report))
    return 1 if report["conflicts"] else 0


def register(commands):
    parser = commands.add_parser("merge-vaults", help="merge two vaults (notes/ + _ledger/) into a new one; exit 1 "
                                                      "when conflicts remain")
    parser.add_argument("vault_a", help="vault whose decision stays in force on a conflict")
    parser.add_argument("vault_b")
    parser.add_argument("--out", required=True, help="new or empty folder for the merged vault")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="show the merge without writing anything")
    parser.set_defaults(run=run)
