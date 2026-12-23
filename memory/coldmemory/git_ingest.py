"""Git history into the decision ledger, deterministically and with no model calls.

Each high-signal commit (a decision, migration, breaking change, bug-fix root cause, ADR or doc change) becomes one
decision keyed git-<sha12>, quoting the commit with its SHA, date, author and touched files. A revert rewrites the
reverted commit's key, so the original moves to history/ as superseded and is never served as current. Noise
(version bumps, formatting, wip, typos) is skipped. Messages are scrubbed of credentials and email addresses. SHAs
already read are kept in <book>/.git-ingest.json, so a re-run only reads new commits.
"""

import json
import re
import subprocess
from pathlib import Path

from . import ledger
from .redact import MARK, scrub

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
REVERTS = re.compile(r"This reverts commit ([0-9a-f]{7,40})", re.I)
MAINLINE = re.compile(r"reversing\s+changes made to ([0-9a-f]{7,40})", re.I)
NOISE = re.compile(r"^(?:wip\b|fixup!|squash!|merge\b|bump\b|release\b|v?\d+\.\d+(?:\.\d+)?$|"
                   r"(?:chore|style|ci|build)(?:\([^)]*\))?!?:|.*\b(?:typos?|formatting|reformat|ruff format|"
                   r"black|prettier|lint(?:ing)?|whitespace|bump(?:ed)? (?:version|deps?|dependencies))\b)", re.I)
SIGNAL = re.compile(r"\b(?:decid\w*|decision|adopt\w*|(?:switch|mov)\w*\b[^.\n]{0,60}?\b(?:to|from|off)|migrat\w*|"
                    r"replac\w*|deprecat\w*|drop(?:ped|s)?\b|remov\w*|breaking|architecture|redesign\w*|rewrite|"
                    r"instead of|because|root cause|caused by|adr)\b|^\w+(?:\([^)]*\))?!:", re.I | re.M)
FIX = re.compile(r"^(?:fix|bugfix|hotfix)\b", re.I)
DOC_PATH = re.compile(r"(?:^|/)(?:adr|adrs|decisions?|rfcs?|migrations?)/|(?:^|/)(?:ADR|DECISIONS?)[^/]*\.md$", re.I)
FIELD, RECORD = "\x1f", "\x1e"
FORMAT = f"{RECORD}%H{FIELD}%aI{FIELD}%an{FIELD}%s{FIELD}%b{FIELD}"
FILES_SHOWN = 8


def _git(repo, *args):
    run = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                         errors="replace")
    if run.returncode:
        raise ValueError(f"git {args[0]} failed in {repo}: {run.stderr.strip() or run.returncode}")
    return run.stdout


def clean(text):
    """Credentials and email addresses removed."""
    return EMAIL.sub(MARK, scrub(text))


def commits(repo, since=None, max_commits=500):
    """Non-merge commits oldest first: dicts of sha, date, author, subject, body, files."""
    if not Path(repo).is_dir():
        raise ValueError(f"{repo} is not a directory")
    try:
        inside = _git(repo, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(f"{repo} is not a git repository")
    if subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"],
                      capture_output=True).returncode:
        return []
    args = [f"-n{int(max_commits)}"]
    args += [f"--since={since}"] if since else []
    return _read_log(repo, *args)


def _read_log(repo, *args):
    found = []
    log = _git(repo, "log", "--no-merges", "--reverse", f"--format={FORMAT}", "--name-only", *args)
    for chunk in log.split(RECORD)[1:]:
        sha, date, author, subject, body, files = chunk.split(FIELD, 5)
        found.append({"sha": sha, "date": date, "author": author, "subject": subject.strip(), "body": body.strip(),
                      "files": [f for f in files.splitlines() if f.strip()]})
    return found


def kind(commit):
    """'revert', 'decision', 'fix' or 'doc' for a commit worth keeping, else None."""
    subject, body = commit["subject"], commit["body"]
    if subject.startswith('Revert "') or REVERTS.search(body):
        original = subject.removeprefix("Revert ").strip('"')
        if REVERTS.search(body) and (MAINLINE.search(body) or original.lower().startswith("merge ")):
            return "revert"
        return None if NOISE.match(original) and not SIGNAL.search(original) else "revert"
    if SIGNAL.search(subject):
        return "decision"
    if NOISE.match(subject):
        return None
    if SIGNAL.search(body):
        return "decision"
    if FIX.match(subject) and body:
        return "fix"
    if any(DOC_PATH.search(f) for f in commit["files"]):
        return "doc"
    return None


def _proof(commit):
    files = commit["files"][:FILES_SHOWN]
    more = len(commit["files"]) - len(files)
    shown = ", ".join(files) + (f" and {more} more" if more > 0 else "")
    return (f"(commit {commit['sha'][:12]} by {commit['author']} on {commit['date']}"
            + (f"; files: {shown}" if shown else "") + ")")


def _words(commit):
    return " ".join(f"{commit['subject']}. {commit['body']}".split())


def _revert_targets(repo, commit):
    """Follow revert trailers back to the original keys, including the non-merge commits a merge introduced."""
    body, seen = commit["body"], set()
    target = commit["sha"]
    subject = commit["subject"].removeprefix("Revert ").strip('"')
    while (match := REVERTS.search(body)) and match[1] not in seen:
        target = match[1]
        seen.add(target)
        try:
            info = _git(repo, "log", "-1", "--format=%H %P%n%s%n%b", target, "--")
        except ValueError:
            break  # A shallow clone can lack the target.
        header, subject, original = info.split("\n", 2)
        target, *parents = header.split()
        if len(parents) > 1:
            mainline = MAINLINE.search(body)
            base = next((p for p in parents if mainline and p.startswith(mainline[1])), parents[0])
            merged = _read_log(repo, f"{base}..{target}")
            return [(c["sha"], c["subject"]) for c in merged if kind(c)], len(seen) % 2 == 0
        body = original
    return [(target, subject)], bool(seen) and len(seen) % 2 == 0


def key(sha):
    return f"git-{sha[:12].lower()}"


def _state_path(folder):
    return Path(folder) / ".git-ingest.json"


def _effective_date(repo, folder, target, commit):
    """Git ancestry orders a revert and its target even when author clocks disagree."""
    old = ledger._read(folder / f"{key(target)}.md")
    if not old or not old.from_git:
        return commit["date"]
    previous = old.source.rpartition("@")[2]
    if previous == commit["sha"]:
        return None
    if re.fullmatch(r"[0-9a-f]{40,64}", previous):
        try:
            base = _git(repo, "merge-base", previous, commit["sha"]).strip()
        except ValueError:
            return commit["date"]
        if base == commit["sha"]:
            return None
        if base == previous:
            return max(old.decided, commit["date"], key=ledger._seconds)
    return commit["date"]


def _load_state(folder):
    try:
        return json.loads(_state_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ingest(repo, store, scope="private", since=None, max_commits=500):
    """Write new high-signal commits of repo to the scope's ledger. Returns counts."""
    repo = Path(repo).expanduser().resolve()
    found = commits(repo, since, max_commits)
    root = _git(repo, "rev-parse", "--show-toplevel").strip() if found else str(repo)
    shallow = bool(found) and _git(repo, "rev-parse", "--is-shallow-repository").strip() == "true"
    folder = ledger.book(store, scope)
    ledger._mkdir(folder)
    state = _load_state(folder)
    seen = set(state.get(root, []))
    counts = {"read": 0, "decisions": 0, "reverts": 0, "skipped": 0, "already": 0, "shallow": shallow}
    for commit in found:
        if commit["sha"] in seen:
            counts["already"] += 1
            continue
        counts["read"] += 1
        seen.add(commit["sha"])
        what = kind(commit)
        if what is None:
            counts["skipped"] += 1
            continue
        status = None
        if what == "revert":
            targets, reinstated = _revert_targets(repo, commit)
            status = "Reinstated" if reinstated else "Reverted"
            counts["reverts"] += 1
        else:
            targets = [(commit["sha"], commit["subject"])]
            counts["decisions"] += 1
        for target, original in targets:
            decided = _effective_date(repo, folder, target, commit)
            if decided is None:
                continue
            quote = f"{_words(commit)} {_proof(commit)}"
            if status:
                quote = f'{status}: "{original}" (commit {target[:12]}). Why: {quote}'
            ledger.decide(folder, key(target), clean(quote), source=f"git:{root}@{commit['sha']}",
                          author=clean(commit["author"]) or "git", decided=decided)
    state[root] = sorted(seen)
    ledger._write(_state_path(folder), json.dumps(state, indent=1) + "\n")
    return counts


def run(args):
    counts = ingest(args.repo, args.store, args.scope, args.since, args.max_commits)
    print(f"read {counts['read']} new commits: {counts['decisions']} decisions, {counts['reverts']} reverts, "
          f"{counts['skipped']} skipped as noise, {counts['already']} already ingested")
    if counts["shallow"]:
        print("note: shallow clone; only the fetched history was read (git fetch --unshallow for the rest)")


def register(commands):
    from .hook_cmd import default_store

    sub = commands.add_parser("ingest-git", help="turn git history into cited decisions, reverts marked superseded")
    sub.set_defaults(run=run)
    sub.add_argument("--repo", default=".", help="default: the current folder")
    sub.add_argument("--store", default=str(default_store()))
    sub.add_argument("--scope", default="private")
    sub.add_argument("--since", help='a git date, for example "90 days ago"')
    sub.add_argument("--max-commits", type=int, default=500)
