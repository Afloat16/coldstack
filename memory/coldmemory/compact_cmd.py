"""Deterministic session compaction (`coldmemory compact`): keep current facts, owner rules, decisions, open
blockers and touched files from a long transcript; drop tool chatter, guesses and every superseded value."""

import json
import re
import sys
from pathlib import Path

from . import sessions
from .redact import scrub
from .rule_ops import _roots, detect_retirement_intent
from .slim_cmd import tokens

DEFAULT_MAX_TOKENS = 4000
_LEAD = re.compile(r"^(?:(?:actually|no|nope|ok(?:ay)?|so|wait|scratch that)\b[,:!.\-–]*\s*"
                   r"|(?:correction|update|owner correction|fyi|note|final(?:ly)?|change of plan)\s*[,:!.\-–]+\s*)+",
                   re.I)
_HEDGE = re.compile(r"\b(?:maybe|might|perhaps|probably|i think|i guess|guess|let'?s try|try(?:ing)?|could be|"
                    r"not sure|hypothes[ie]s|wonder)\b|\?", re.I)
_KEY = r"(?P<key>[A-Za-z][\w.\-/ ]{0,60}?)"
_VALUE = r"(?P<value>[^\s].{0,160}?)"
_END = r"\s*(?:[.;!](?:\s|$)|$)"
_FACTS = [re.compile(p + _END, re.I) for p in (
    r"^(?:set|change|switch|update|bump|move|raise|lower) (?:the )?" + _KEY + r" (?:from .{1,80}? )?to " + _VALUE,
    r"^(?:the )?" + _KEY + r" (?:is now|should be|is set to|now is|=|:=|->) " + _VALUE,
    r"^use " + _VALUE + r" (?:for|as) (?:the )?" + _KEY,
)]
_DECIDED_IS = re.compile(r"^(?:the )?" + _KEY + r" is " + _VALUE + _END, re.I)
_LABEL = re.compile(r"^(?P<key>[A-Za-z][\w.\-/ ]{0,40}): (?P<value>\S.{0,160}?)" + _END)
_NOT_KEYS = {"it", "this", "that", "we", "i", "you", "they", "there", "here", "what", "which", "who", "error",
             "warning", "note", "output", "result", "results", "step", "status", "user", "assistant", "tool", "owner",
             "human", "system", "decision", "blocker", "rule", "todo", "resolved", "unblocked", "plan", "summary",
             "traceback", "file", "files", "line", "test", "tests"}
_RULE = re.compile(r"\b(?:always|never|must(?:n'?t)?|do not|don'?t|make sure|from now on|rule)\b", re.I)
_DECISION = re.compile(r"^(?:final decision|decision|decided|we decided|agreed|we(?:'ll| will) go with|"
                       r"going with)\b[:,]?\s*(?:to\s+)?(?P<body>.+)", re.I)
_BLOCKER = re.compile(r"^(?:blocker|blocked(?: on| by)?|waiting on|open question|todo)\b[:\s]+(?P<body>.+)", re.I)
_RESOLVED = re.compile(r"^(?:resolved|unblocked|fixed|done with|no longer blocked(?: on| by)?)\b[:\s]+(?P<body>.+)",
                       re.I)
_PATH = re.compile(r"(?<![\w@:/.])(?:\.{0,2}/)?(?:[\w.\-]+/)*[\w\-]+\.(?:py|pyi|js|jsx|ts|tsx|json|jsonl|md|toml|"
                   r"ya?ml|sh|rs|go|java|kt|c|h|cpp|hpp|rb|php|css|html|sql|txt|cfg|ini|lock|swift)\b")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SPEAKER = re.compile(r"^\s*(?:#+\s*|\*\*)?(?P<who>user|owner|human|assistant|ai|claude|agent|tool|tool result|"
                      r"system|function)(?:\*\*)?\s*[:>]\s*(?:\*\*)?\s*", re.I)
_ROLES = {"user": "user", "owner": "user", "human": "user", "assistant": "assistant", "ai": "assistant",
          "claude": "assistant", "agent": "assistant"}


def _jsonl_turns(text):
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        found = sessions.message(row)
        if found:
            yield found[0], found[2]
        elif isinstance(row, dict) and isinstance(row.get("content"), str) and row.get("role") in ("user", "assistant"):
            yield row["role"], row["content"]
        if calls := "\n".join(_strings(_calls(row))):
            yield "call", calls


_CALLS = {"tool_use", "function_call", "custom_tool_call", "local_shell_call"}


def _calls(value):
    """Inputs of the tool calls in a JSONL row (Claude tool_use, Codex function calls), never their outputs."""
    if isinstance(value, dict):
        if isinstance(value.get("type"), str) and value["type"] in _CALLS:
            return [value.get(key) for key in ("input", "arguments", "action")]
        return [_calls(item) for item in value.values()]
    if isinstance(value, list):
        return [_calls(item) for item in value]
    return []


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _text_turns(text):
    role, fence = "assistant", False
    for line in text.splitlines():
        if _FENCE.match(line):
            fence = not fence
            yield "tool", line
            continue
        if fence:
            yield "tool", line
            continue
        found = _SPEAKER.match(line)
        if found:
            role = _ROLES.get(found.group("who").lower(), "tool")
            line = line[found.end():]
        yield role, line


def turns(text):
    """(role, text) pairs; role is user, assistant, call (tool-call input) or tool (output). JSONL when most non-blank lines are JSON objects."""
    lines = [line for line in text.splitlines() if line.strip()]
    if lines and sum(line.lstrip().startswith("{") for line in lines) * 2 > len(lines):
        return list(_jsonl_turns(text))
    return list(_text_turns(text))


def _sentences(text):
    for line in text.splitlines():
        if _FENCE.match(line) or line.startswith(("    ", "\t", "$ ", "> ")):
            continue
        for part in re.split(r"(?<=[.!;])\s+(?=[A-Z])", re.sub(r"^\s*(?:[-*]\s+)?", "", line).rstrip()):
            if part.strip():
                yield part.strip()


def _norm(key):
    words = re.sub(r"[^\w.\-/ ]", " ", key.lower()).split()
    while words and words[0] in ("the", "our", "a", "an", "my", "your"):
        words.pop(0)
    return " ".join(words)


def _fact(sentence, decided=False):
    body = _LEAD.sub("", sentence).strip()
    for pattern in [*_FACTS, _LABEL, *([_DECIDED_IS] if decided else [])]:
        found = pattern.match(body)
        if found:
            key, value = _norm(found.group("key")), found.group("value").strip().strip("`'\"").rstrip(",.;")
            if key and len(key.split()) <= 5 and key.split()[0] not in _NOT_KEYS and value and "  " not in value:
                return key, value
    return None


class Compactor:
    def __init__(self):
        self.facts, self.history, self.rules, self.decisions = {}, {}, {}, {}
        self.blockers, self.files, self.stale = {}, {}, 0

    def _set(self, key, value, turn):
        old = self.facts.get(key)
        if old and old[0] != value:
            self.history.setdefault(key, []).append(old[0])
            self.stale += 1
        self.facts[key] = (value, turn)

    def feed(self, role, text, turn):
        if role == "tool":
            return
        for path in _PATH.findall(text):
            self.files.setdefault(path[2:] if path.startswith(("a/", "b/")) else path, turn)
        if role == "call":
            return
        retire = detect_retirement_intent(text) if role == "user" else {"matched": False}
        if retire["matched"]:
            topic = _roots(" ".join(retire["topic_terms"]))
            for rule in [r for r in self.rules if topic and topic <= _roots(r)]:
                del self.rules[rule]
            return
        for sentence in _sentences(text):
            self._sentence(role, sentence, turn)

    def _sentence(self, role, sentence, turn):
        body = _LEAD.sub("", sentence).strip()
        if found := _RESOLVED.match(body):
            done = set(_roots(found.group("body")))
            for blocker in [b for b in self.blockers if done and len(done & _roots(b)) * 2 >= len(done)]:
                del self.blockers[blocker]
            return
        if found := _BLOCKER.match(body):
            self.blockers.setdefault(found.group("body").rstrip("."), turn)
            return
        if _HEDGE.search(body):
            return
        if role == "user" and _RULE.search(body) and not _fact(body):
            self.rules.setdefault(body.rstrip("."), turn)
            return
        decision = _DECISION.match(body)
        fact = _fact(decision.group("body"), decided=True) if decision else _fact(body)
        if fact:
            self._set(*fact, turn)
        elif decision:
            self.decisions.setdefault(decision.group("body").rstrip("."), turn)

    def sections(self):
        stale = [(key, value) for key, values in self.history.items() for value in values
                 if value != self.facts[key][0]]
        live = lambda text: not any(key in text.lower() and re.search(rf"(?<!\w){re.escape(value)}(?!\w)", text)
                                    for key, value in stale)
        return [("Owner rules", [f"- {r}" for r in self.rules]),
                ("Current facts", [f"- {k}: {v}" for k, (v, _) in self.facts.items()]),
                ("Decisions", [f"- {d}" for d in self.decisions if live(d)]),
                ("Open blockers", [f"- {b}" for b in self.blockers if live(b)]),
                ("Files touched", [f"- {f}" for f in self.files])]


def compact(text, max_tokens=DEFAULT_MAX_TOKENS):
    """Return (briefing Markdown, receipt dict). Sections are kept in priority order; whatever the budget cuts is
    counted in the receipt's dropped_for_budget, never dropped silently."""
    if max_tokens < 50:
        raise ValueError("max_tokens must be at least 50")
    engine = Compactor()
    for number, (role, body) in enumerate(turns(text), 1):
        engine.feed(role, body, number)
    out, kept, dropped = ["# Compacted session briefing", ""], {}, {}
    size = len("\n".join(out))
    for title, items in engine.sections():
        if not items:
            continue
        header = f"## {title}"
        if -(-(size + len(header) + 2) // 4) > max_tokens:
            dropped[title] = len(items)
            continue
        out.append(header)
        size += len(header) + 1
        kept[title] = 0
        for item in map(scrub, items):
            if -(-(size + len(item) + 2) // 4) > max_tokens:
                dropped[title] = dropped.get(title, 0) + 1
                continue
            out.append(item)
            size += len(item) + 1
            kept[title] += 1
        out.append("")
        size += 1
    briefing = "\n".join(out).rstrip() + "\n"
    before, after = tokens(text), tokens(briefing)
    receipt = {
        "input_tokens": before, "output_tokens": after, "max_tokens": max_tokens,
        "compression_ratio": round(before / after, 2) if after else 0.0,
        "token_savings_pct": round(100 * (1 - after / before), 2) if before else 0.0,
        "facts_preserved": kept.get("Current facts", 0), "stale_facts_pruned": engine.stale,
        "rules_preserved": kept.get("Owner rules", 0), "decisions_preserved": kept.get("Decisions", 0),
        "blockers_open": kept.get("Open blockers", 0), "files_touched": kept.get("Files touched", 0),
        "dropped_for_budget": dropped,
    }
    return briefing, receipt


def _read(source):
    if source == "-":
        return sys.stdin.read()
    path = Path(source).expanduser()
    if not path.is_file() and re.fullmatch(r"[\w\-]{8,}", source):
        found = sorted(p for root in sessions.default_roots() if root.is_dir() for p in root.rglob(f"*{source}*.jsonl"))
        if len(found) > 1:
            raise ValueError(f"session id {source} matches {len(found)} transcripts; pass a path")
        path = found[0] if found else path
    if not path.is_file():
        raise ValueError(f"no transcript at {source}")
    return path.read_text(encoding="utf-8", errors="replace")


def run(args):
    briefing, receipt = compact(_read(args.transcript), args.max_tokens)
    if args.receipt:
        Path(args.receipt).write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    if args.output:
        Path(args.output).write_text(briefing, encoding="utf-8")
    if args.json:
        print(json.dumps({"briefing": briefing, "receipt": receipt}, indent=2))
    else:
        if not args.output:
            sys.stdout.write(briefing)
        print(json.dumps(receipt), file=sys.stderr)
    return 0


def register(subparsers):
    sub = subparsers.add_parser("compact", help="compact a long agent transcript into a briefing of current facts, "
                                                "owner rules, decisions, open blockers and files, with a JSON receipt")
    sub.add_argument("transcript", help="JSONL, Markdown or plain-text transcript path, a Claude/Codex session id, or -")
    sub.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help="default: %(default)s")
    sub.add_argument("-o", "--output", help="write the briefing here instead of stdout")
    sub.add_argument("--receipt", help="also write the JSON receipt here")
    sub.add_argument("--json", action="store_true", help="print briefing and receipt as one JSON object")
    sub.set_defaults(run=run)
