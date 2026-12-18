"""Read-only decision checks and owner-selected replacements for private vaults."""

import hashlib
import json
import os
import re
import stat
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

from . import claim_admission, ingest, redact

APPROVALS = ".audit-approvals.jsonl"


def _normal(text):
    return " ".join(text.casefold().split())


def _expired(value, now):
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
            return date.fromisoformat(value) < now.date()
        return claim_admission.utc(value) <= now
    except ValueError:
        return False


def _facts(text, now):
    from . import garden_cmd

    meta, _, body, offset = garden_cmd._parse_frontmatter(text)
    for number, line in enumerate(text.splitlines()[:offset], 1):
        key, sep, raw = line.partition(":")
        key, value = key.strip().lower(), raw.strip().strip("\"'")
        if not sep or meta.get(key) != value:
            continue
        if ((key == "status" and value.lower() in ingest.STALE | {"retracted", "stale"})
                or (key == "superseded_by" and value)
                or (key in {"expires", "valid_until"} and _expired(value, now))):
            return (number, key), {}
    topic = meta.get("decision_key") or meta.get("topic")
    fields = defaultdict(list)
    fence = ""
    for number, line in enumerate(body.splitlines(), offset + 1):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if marker := re.match(r"(`{3,}|~{3,})", stripped):
            fence = marker[1]
            continue
        if stripped.startswith("# ") and not (meta.get("decision_key") or meta.get("topic")):
            topic = stripped[2:].strip()
        match = garden_cmd._KV_DECISION_RE.match(line)
        if not topic or not match or line.startswith(("    ", "\t")):
            continue
        field = _normal(match[1])
        if field not in garden_cmd._IGNORE_KV_KEYS and field not in {"expires", "valid_until"}:
            fields[_normal(topic), field].append((_normal(match[2]), number))
    return None, {key: rows[0] for key, rows in fields.items() if len(rows) == 1}


def scan(root, now=None, *, propose=None):
    from . import garden_cmd

    root = Path(root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("expected a vault directory")
    now = now or datetime.now(timezone.utc)
    groups = defaultdict(list)
    findings, skipped, hashes = [], [], {}
    for path in garden_cmd._iter_vault_markdown(root):
        rel = path.relative_to(root).as_posix()
        try:
            data, _ = ingest.read_bytes(root, rel)
            text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, ingest.Refused, UnicodeError):
            skipped.append(redact.scrub(rel))
            continue
        hashes[rel] = hashlib.sha256(data).hexdigest()
        stale, fields = _facts(text, now)
        if stale:
            number, reason = stale
            findings.append(dict(kind="stale", reason=reason, cites=[f"{rel}:{number}"]))
        for key, (value, number) in fields.items():
            groups[key].append((value, rel, number))
    proposal = None
    for (topic, field), rows in sorted(groups.items()):
        if len({value for value, _, _ in rows}) > 1:
            if propose:
                old, new = propose
                values = {rel: value for value, rel, _ in rows}
                if old in values and new in values and values[old] != values[new]:
                    proposal = dict(root=str(root), old=old, new=new, before=hashes[old], after=hashes[new])
            findings.append(dict(kind="contradiction", topic=redact.scrub(topic), field=redact.scrub(field),
                                 cites=[f"{rel}:{line}" for _, rel, line in rows]))
    if propose and not proposal:
        raise ValueError("choose two conflicting notes by vault-relative path")
    return dict(scanned=len(hashes), skipped=skipped, findings=findings), proposal


def run(args):
    root = Path(args.vault).expanduser().resolve()
    report, proposal = scan(root, propose=args.propose)
    if args.propose:
        print(json.dumps(proposal))
    elif args.json:
        print(json.dumps(report))
    else:
        for item in report["findings"]:
            detail = item.get("reason") or f'{item["topic"]} / {item["field"]}'
            print(item["kind"], detail, *item["cites"])
        for path in report["skipped"]:
            print("skipped", path)
        print(f'{report["scanned"]} scanned, {len(report["findings"])} findings, {len(report["skipped"])} skipped')
    return 1 if report["skipped"] else 0


def register(commands):
    parser = commands.add_parser("audit", help="check vault notes for conflicting decisions and stale metadata")
    parser.add_argument("vault")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true")
    mode.add_argument("--propose", nargs=2, metavar=("OLD", "NEW"), help="print a replacement for owner review only")
    parser.set_defaults(run=run)


def approvals(store, sources):
    path = Path(store).resolve() / APPROVALS
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return {}
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        return {}
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(ingest.MAX_BYTES + 1)
    roots = {s.root for s in sources if s.kind == "obsidian"}
    if len(raw) > ingest.MAX_BYTES or any(path.is_relative_to(s.root) for s in sources):
        return {}
    pairs = {}
    for line in raw.splitlines():
        try:
            row = json.loads(line)
            root, old, new = row["root"], row["old"], row["new"]
            if not all(isinstance(x, str) for x in (root, old, new)) or root not in roots or old == new:
                continue
            for name, digest in ((old, row["before"]), (new, row["after"])):
                if hashlib.sha256(ingest.read_bytes(root, name)[0]).hexdigest() != digest:
                    break
            else:
                source, target = str(Path(root) / old), str(Path(root) / new)
                if source in pairs and pairs[source] != target:
                    return {}
                pairs[source] = target
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    resolved = {}
    for old in pairs:
        current, seen = old, set()
        while current in pairs and current not in seen and current not in resolved:
            seen.add(current)
            current = pairs[current]
        if current in seen:
            return {}
        for name in seen:
            resolved[name] = resolved.get(current, current)
    return resolved
