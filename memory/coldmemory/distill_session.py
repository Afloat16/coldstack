"""`coldmemory distill-session`: one short, deterministic day note entry per agent session, with no model call.

Reads a Claude Code, Codex or generic (T3 Code, Antigravity) JSONL transcript and keeps only what a later session
needs: what shipped (files, commits, branches, PRs, test results), what the owner decided, what is still open and
which facts changed. Only text the owner typed can become a decision; hook notices, injected tags, relayed agent
messages, pastes, quotes, terminal dumps and tool output never do. Each entry is fenced by a marker holding the
session key and a hash of the entry, so running it again replaces or skips that entry and never adds a second one.
"""

import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import plain_error
from .event_log import _machine_turn, owner_spans
from .ledger import RELAYED, SYSTEM_NOTICES
from .push import tokens
from .redact import scrub
from .sessions import INJECTED_TAGS, _injected, _text, default_out, json_or_text

MAX_TOKENS = 250
ITEM_CHARS = 160
MAX_FILES = 6
MARK = re.compile(r"<!-- coldmemory:distill session=(\S+) fp=(\w+) -->\n.*?<!-- /coldmemory:distill -->\n?", re.S)

_TAGS = (*INJECTED_TAGS, "t3_code_instructions", "pasted_content", "coldmemory", "system", "context")
_TAG_BLOCK = re.compile(r"<(%s)\b[^>]*>.*?(?:</\1\s*>|\Z)" % "|".join(_TAGS), re.S | re.I)
_HOOK = re.compile(r"(?im)^\s*(?:(?:SessionStart|SessionEnd|UserPromptSubmit|PreToolUse|PostToolUse|PreCompact|"
                   r"PreInvocation|SubagentStop|Stop|Notification)\b.*\b(?:hook|context|header)\b|PreInvocation\b|"
                   r"hook (?:additional context|success|output|error)\b|Caveat: The messages below|"
                   r"This session is being continued from a previous conversation)|"
                   r"\A\s*(?:Background (?:command|task|job)|The (?:thread|task|agent) you (?:launched|started|delegated)|"
                   r"(?:Command|Task|Process) (?:completed|finished|exited))\b")
_DUMP = re.compile(r"^\s*(?:Traceback \(|[A-Z]\w*(?:Error|Exception|Warning):|File \"|at [\w$.<>]+\(|\$ |>>> |E {2,}|[\w./-]+\.\w+:\d+:|[{\[|]|"
                   r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d|(?:INFO|DEBUG|WARN(?:ING)?|ERROR)\b|[=\-#*]{4,})")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"'])")
_DECISION = re.compile(r"\b(?:always|never|must|mustn't|don't|do not|stop|prefer|i want|i'd like|we should|let's|"
                       r"decided|decision|from now on|going forward|make sure|only|no more|rule|remember)\b", re.I)
_CHANGE = re.compile(r"\b(?:no longer|instead of|(?:is|are) now|now (?:is|are|uses?|lives?|runs?|points?)|"
                     r"changed (?:to|from)|moved (?:to|from)|renamed|replaced? (?:by|with)|supersedes?|"
                     r"switch(?:ed)? (?:to|from)|not anymore|deprecated)\b", re.I)
_BLOCKER = re.compile(r"\bstatus: blocked\b|\bblocked(?::| on\b| until\b| by\b)|\bremaining(?::|\s+(?:work|items?|issues?|"
                      r"failures?)\b)|\b(?:blockers?|todo|not yet|still (?:need|fail|open|broken|wait)\w*|unfinished|"
                      r"follow[- ]up|left to do|needs? (?:approval|the owner))\b", re.I)
_NOTHING = re.compile(r"\b(?:remaining|blockers?)\s*:\s*(?:none|nothing|n/a)\b|\bno (?:blockers|remaining)\b", re.I)
_EDIT_TOOLS = {"edit", "write", "multiedit", "notebookedit", "str_replace_editor", "str_replace_based_edit_tool",
               "write_file", "edit_file", "create_file", "replace", "apply_patch"}
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update) File: (.+)$", re.M)
_BRANCH = re.compile(r"\bgit\s+(?:checkout|switch)\s+-[bcB]\s+([\w./-]+)|\bworktree\s+add\b[^\n;&|]*?\s-b\s+([\w./-]+)")
_COMMIT = re.compile(r"^\[([\w./-]+)(?: \(root-commit\))? ([0-9a-f]{7,40})\] (.+)$", re.M)
_PR = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_PR_CREATE = re.compile(r"\bpr\s+create\b|pull_?request_?create|create_pull_request", re.I)
_PYTEST = re.compile(r"^=+ ((?:\d+ \w+(?:, )?)+) in [\d.]+s", re.M)
_UNITTEST = re.compile(r"^Ran (\d+) tests? in [\d.]+s\s*\n\s*\n(OK|FAILED[^\n]*)", re.M)


def _flat(value):
    value = json_or_text(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(_flat(v) for v in value)
    if isinstance(value, dict):
        return " ".join(_flat(v) for k, v in value.items() if k not in ("description", "timeout"))
    return "" if value is None else str(value)


def _result_text(content):
    if isinstance(content, str):
        content = json_or_text(content)
    if isinstance(content, dict):
        return _flat(content.get("output", content.get("content", content)))
    if isinstance(content, list):
        return "\n".join(_result_text(item.get("text", item.get("content")) if isinstance(item, dict) else item)
                         for item in content)
    return _flat(content)


def events(rows, meta):
    """(kind, text, extra) in order: owner, assistant, call (extra = tool name, args), result. Everything else is
    noise. Fills meta with the session id, the last timestamp and the working folder."""
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("sessionId", "session_id", "threadId", "thread_id"):
            if isinstance(row.get(key), str) and row[key]:
                meta.setdefault("session", row[key])
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if row.get("type") == "session_meta" and isinstance(payload.get("id"), str):
            meta.setdefault("session", payload["id"])
        for key in ("timestamp", "createdAt", "created_at"):
            if isinstance(row.get(key), str):
                meta["last"] = row[key]
                break
        if isinstance(row.get("cwd") or payload.get("cwd"), str):
            meta.setdefault("cwd", row.get("cwd") or payload.get("cwd"))
        yield from _row(row, payload)


def _row(row, payload):
    if row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary") or row.get("isApiErrorMessage"):
        return
    if row.get("type") in ("user", "assistant") and isinstance(row.get("message"), dict):
        role, content = row["type"], row["message"].get("content")
        if role == "user" and row.get("userType", "external") != "external":
            return
    elif row.get("type") == "response_item":
        kind = payload.get("type")
        if kind in ("function_call", "custom_tool_call", "local_shell_call"):
            yield "call", "", (str(payload.get("name", "shell")),
                               json_or_text(payload.get("arguments", payload.get("input", payload.get("action")))))
        elif kind in ("function_call_output", "custom_tool_call_output"):
            yield "result", _result_text(payload.get("output")), None
        elif kind == "message":
            yield from _message(payload.get("role"), payload.get("content"), True)
        return
    elif "role" in row:
        role, content = row["role"], row.get("content", row.get("text"))
        for call in row.get("tool_calls") or ():
            if isinstance(call, dict):
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                yield "call", "", (str(fn.get("name", "")), json_or_text(fn.get("arguments", fn.get("input"))))
        if role == "tool":
            yield "result", _result_text(content), None
            return
        if role == "user" and row.get("createdBy", "user") != "user":
            return
    else:
        return
    yield from _message(role, content, False)


def _message(role, content, codex):
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "tool_use":
                yield "call", "", (str(item.get("name", "")), item.get("input"))
            elif item.get("type") == "tool_result":
                yield "result", _result_text(item.get("content")), None
    text = _text(content).strip()
    if not text:
        return
    if role == "assistant":
        yield "assistant", text, None
    elif role == "user" and (owner := owner_text(text)):
        yield "owner", owner, None


def owner_text(text):
    """The words the owner typed, or "" when the turn is (or carries) anything a machine wrote."""
    if _injected(text) or text.startswith("# AGENTS.md instructions"):
        return ""
    text = _TAG_BLOCK.sub("", text).strip()
    if (not text or RELAYED in text or text.startswith(SYSTEM_NOTICES) or _machine_turn(text)
            or _HOOK.search(text)):
        return ""
    return "\n".join(text[lo:hi] for lo, hi in owner_spans(text)).strip()


def _sentences(text):
    for line in text.replace("**", "").replace("`", "").splitlines():
        if line.strip() and not _DUMP.match(line):
            for sentence in _SENTENCE.split(line.strip(" -*\t")):
                if len(sentence.split()) >= 3:
                    yield sentence.strip()


def _clip(text):
    text = " ".join(scrub(text).replace("**", "").split())
    return text if len(text) <= ITEM_CHARS else text[:ITEM_CHARS - 3].rstrip() + "..."


def _add(found, item):
    if item and item.lower() not in (x.lower() for x in found):
        found.append(item)


def _rel(path, cwd):
    path = str(path).strip().strip("'\"")
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1:]
    return "/".join(path.split("/")[-2:]) if path.startswith("/") else path


def distill(rows):
    """The distilled entry for one transcript: dict of decisions, blockers, shipped, tests, changed and meta."""
    out = dict(decisions=[], blockers=[], shipped=[], tests=[], changed=[])
    files, last_assistant, last_call, last_test = [], "", "", None
    meta = {}
    for kind, text, extra in events(rows, meta):
        if kind == "owner":
            for sentence in _sentences(text):
                if _CHANGE.search(sentence):
                    _add(out["changed"], _clip(sentence))
                elif _DECISION.search(sentence):
                    _add(out["decisions"], _clip(sentence))
        elif kind == "assistant":
            last_assistant = text
        elif kind == "call":
            name, args = extra
            flat = last_call = name + " " + _flat(args)
            if name.lower() in _EDIT_TOOLS and isinstance(args, dict):
                path = args.get("file_path") or args.get("path") or args.get("notebook_path") or args.get("target_file")
                if isinstance(path, str):
                    _add(files, _rel(path, meta.get("cwd")))
            for path in _PATCH_FILE.findall(flat):
                _add(files, _rel(path, meta.get("cwd")))
            for match in _BRANCH.finditer(flat):
                _add(out["shipped"], "branch " + (match.group(1) or match.group(2)))
        elif kind == "result":
            for branch, sha, subject in _COMMIT.findall(text):
                _add(out["shipped"], _clip(f'commit {sha[:7]} on {branch}: "{subject.strip()}"'))
            if _PR_CREATE.search(last_call):
                for url in _PR.findall(text):
                    _add(out["shipped"], "PR " + url)
            summaries = _PYTEST.findall(text) + [f"{n} tests {status}" for n, status in _UNITTEST.findall(text)]
            if summaries:
                last_test = summaries[-1].strip()
    if files:
        more = f" (+{len(files) - MAX_FILES} more)" if len(files) > MAX_FILES else ""
        out["shipped"].insert(0, _clip("edited " + ", ".join(files[:MAX_FILES]) + more))
    if last_test:
        out["tests"].append(_clip(last_test))
        if re.search(r"\b(?:failed|error|errors|FAILED)\b", last_test):
            _add(out["blockers"], _clip("tests failing at session end: " + last_test))
    for url in _PR.findall(last_assistant):
        _add(out["shipped"], "PR " + url)
    for sentence in _sentences(last_assistant):
        if _NOTHING.search(sentence) or sentence.lower().startswith("done condition"):
            continue
        if _BLOCKER.search(sentence):
            _add(out["blockers"], _clip(sentence))
        elif _CHANGE.search(sentence):
            _add(out["changed"], _clip(sentence))
    out["meta"] = meta
    return out


LABELS = (("decisions", "Decided"), ("blockers", "Open"), ("tests", "Tests"), ("shipped", "Shipped"),
          ("changed", "Changed (may supersede an older note)"))


def render(entry, *, project="", max_tokens=MAX_TOKENS, when=""):
    """The Markdown lines of one entry, cut to max_tokens by dropping the lowest-priority items first."""
    session = entry["meta"].get("session", "")
    head = "## " + " · ".join(x for x in (when, project, f"session {session[:12]}" if session else "") if x)
    items = [[f"- {label}: {item}" for item in entry[key]] for key, label in LABELS]

    def text():
        return "\n".join([head, *(line for group in items for line in group)])

    while tokens(text()) > max_tokens:
        group = next((g for g in reversed(items) if len(g) > 1), None) or next((g for g in reversed(items) if g), None)
        if group is None:
            break
        group.pop()
    return text()


def session_key(rows_meta, raw):
    """The transcript's own session id, else a hash of its first line, which stays the same as the file grows."""
    found = rows_meta.get("session")
    if found:
        return re.sub(r"[^\w.:-]", "_", found)[:80]
    return "sha-" + hashlib.sha256(raw.lstrip().split(b"\n", 1)[0]).hexdigest()[:16]


def day_of(stamp):
    from .day_lookup import _local, _zone

    moment = _local(stamp, _zone()) if stamp else None
    return (moment or datetime.now(timezone.utc)).strftime("%Y-%m-%d"), (moment.strftime("%H:%M") if moment else "")


def _read_rows(raw):
    rows = []
    for line in raw.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def _write(path, text):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save(folder, day, key, body):
    """Put one fenced entry in <folder>/<day>.md: "unchanged", "updated" or "added". Entries for the same session in
    other day files are removed, so a session that ran past midnight still has one entry."""
    fp = hashlib.sha256(body.encode()).hexdigest()[:16]
    block = f"<!-- coldmemory:distill session={key} fp={fp} -->\n{body}\n<!-- /coldmemory:distill -->\n"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / f"{day}.md"
    drop = lambda m: "" if m.group(1) == key else m.group(0)
    with open(folder / ".distill.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        notes = {note: note.read_text(encoding="utf-8") for note in sorted(folder.glob("*.md"))}
        mine = {note: [m for m in MARK.finditer(text) if m.group(1) == key] for note, text in notes.items()}
        mine = {note: found for note, found in mine.items() if found}
        if list(mine) == [target] and len(mine[target]) == 1 and mine[target][0].group(2) == fp:
            return "unchanged", target
        for note in mine:
            if note != target:
                _write(note, MARK.sub(drop, notes[note]))
        old = notes.get(target, f"# {day}\n")
        if target in mine:
            first = mine[target][0]
            new = old[:first.start()] + block + MARK.sub(drop, old[first.end():])
        else:
            new = old.rstrip("\n") + "\n\n" + block
        _write(target, new)
    return ("updated" if mine else "added"), target


def run_file(path, *, out=None, project="", dry_run=False, max_tokens=MAX_TOKENS):
    raw = Path(path).read_bytes()
    rows = _read_rows(raw.decode("utf-8", "replace"))
    entry = distill(rows)
    meta = entry["meta"]
    key = session_key(meta, raw)
    day, clock = day_of(meta.get("last"))
    body = scrub(render(entry, project=project, max_tokens=max_tokens, when=clock))
    found = sum(len(entry[key_]) for key_, _ in LABELS)
    if found and "\n" not in body:
        raise ValueError(f"--max-tokens {max_tokens} leaves no room for any line of the entry; "
                         f"use a larger budget (the default is {MAX_TOKENS})")
    folder = Path(out or default_out() / "days").expanduser()
    if project:
        folder = folder / re.sub(r"[^\w.-]", "_", project)
    status, target = ("empty", folder / f"{day}.md") if not found else (
        ("dry-run", folder / f"{day}.md") if dry_run else save(folder, day, key, body))
    input_lines = raw.count(b"\n") + (not raw.endswith(b"\n") and bool(raw))
    return dict(status=status, session=key, day=day, path=str(target), entry=body if found else "",
                tokens=tokens(body) if found else 0, input_lines=input_lines, input_bytes=len(raw),
                entry_lines=body.count("\n") + 1 if found else 0,
                reduction=round(1 - len(body.encode()) / len(raw), 4) if raw and found else 1.0,
                counts={k: len(entry[k]) for k, _ in LABELS})


def run(args):
    try:
        result = run_file(args.transcript, out=args.out, project=args.project or "", dry_run=args.dry_run,
                          max_tokens=args.max_tokens)
    except (OSError, ValueError) as error:
        print(f"coldmemory distill-session: {plain_error(error)}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result))
    elif result["status"] == "empty":
        print(f"nothing worth keeping in {args.transcript}")
    else:
        print(result["entry"])
        print(f"[{result['status']}] {result['path']} · {result['tokens']} tok · "
              f"{result['input_lines']} lines in, {result['entry_lines']} out")
    return 0


def register(commands):
    sub = commands.add_parser("distill-session", help="add one short day-note entry for an agent session transcript "
                                                      "(no model call; rerunning never duplicates it)")
    sub.set_defaults(run=run)
    sub.add_argument("transcript", type=Path, help="Claude Code, Codex or T3/Antigravity JSONL transcript")
    sub.add_argument("--project", help="file the entry under this project")
    sub.add_argument("--out", type=Path, help="day notes folder (default: $XDG_DATA_HOME/coldmemory-sessions/days)")
    sub.add_argument("--dry-run", action="store_true", help="print the entry without writing it")
    sub.add_argument("--json", action="store_true")
    sub.add_argument("--max-tokens", type=int, default=MAX_TOKENS, help="entry budget (default: %(default)s)")
