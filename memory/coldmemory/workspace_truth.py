"""Workspace truth: which repo, branch and folder is live, which repos are retired, and which rules went stale.

`sync-workspace` reads git and deploy files (never fetches, never writes to a repo) and keeps one ledger decision,
workspace-truth, that `brief` and the prompt hook show first. A branch counts as live when a deploy workflow or
deploy.sh names it, or when merged work keeps landing on it after the default branch stopped. Newer commits alone only
raise a question, since every open feature branch has them. The decision holds facts and dates, so it changes, and the
old one moves to history/, only when the facts change. The scanned folders and the time of the last check are in
.workspace-truth.json beside it, and the watcher scans them again every REFRESH_SECONDS.
`audit-rules` lists rules that are old or name something retired, moved or gone. It retires only the keys given to
--apply, and those stay in history/.
"""

import json
import os
import re
import time
from collections import Counter, namedtuple
from datetime import datetime, timezone
from pathlib import Path

from . import ledger

KEY = "workspace-truth"
HEADER = "Live workspace"
STATE = ".workspace-truth.json"
SOURCE = "coldmemory sync-workspace"
SEP = " | "
RETIRED = "RETIRED, do not edit: "
DAY = 86400
REFRESH_SECONDS = 900
LINE_TOKENS = 90
BRIEF_LINE_TOKENS = 120
RECORD_CHARS = 1400
LANDED = 2
LANDED_IDLE = 1 * DAY
COMMITS = 3
COMMITS_IDLE = 3 * DAY
OLD_FETCH = 2 * DAY
OLD_CHECK = 1 * DAY
MANY_BRANCHES = 30
IDLE_WORKTREE = 14 * DAY
BANNER_LINES = 12

Tip = namedtuple("Tip", "sha time on_origin")
Newer = namedtuple("Newer", "name commits landed")

_DEPLOYS = re.compile(r"deploy|wrangler|vercel|netlify|gh-pages", re.I)
_CONFIG = re.compile(r"(?:^|/)(?:deploy[\w.-]*\.sh|wrangler\.(?:toml|jsonc?)|vercel\.json)$")
_WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
_PRODUCTION = re.compile(r"prod|live|release", re.I)
_PREVIEW = re.compile(r"preview|staging|test|dev\b", re.I)
_NAME = r"[\"']?([\w][\w./-]*)"
_SCRIPT_BRANCH = re.compile(r"\borigin/" + _NAME + r"|\brefs/heads/" + _NAME
                            + r"|\bgit (?:checkout|switch)\s+(?:-\S+\s+)*" + _NAME
                            + r"|\b(?:DEPLOY|RELEASE|LIVE|SOURCE|GIT)_BRANCH=" + _NAME)
_CURRENT_BRANCH = re.compile(r"--abbrev-ref HEAD|--show-current")
_COMPARED = re.compile(r"(?:==?|!=)\s*" + _NAME)
_JOB_BRANCH = re.compile(r"\brefs/heads/" + _NAME + r"|\bref_name\s*==\s*" + _NAME)
_DEPLOY_DIR = re.compile(r"(?:\bpages\s+deploy\s+|\bworking-directory:\s*|--cwd[= ]\s*)[\"']?(?:\./)?([\w][\w.-]*)(?=[/\"'\s]|$)")
_SIDE_FOLDERS = {"tests", "test", "docs", "doc", "scripts", "tools", "ops", "ci", "evidence", "benchmarks", ".github"}
_REPO_WORD = r"(?:repo|repository|project|package|codebase)"
_GONE = r"(?:deprecated|retired|archived|obsolete|abandoned|no longer (?:maintained|used|active))"
_BANNERS = (re.compile(r"^[\W_]*(?:(?i:status)\W+)?(?:DEPRECATED|RETIRED|ARCHIVED|OBSOLETE)(?=\s*(?:$|[^\w\s]|(?i:this|repo)\b))"),
            re.compile(r"^[\W_]*DO NOT USE(?=\s*(?:$|[^\w\s]|(?i:this " + _REPO_WORD + r")\b))"),
            re.compile(r"^[\W_]*DO NOT EDIT (?i:this " + _REPO_WORD + r")\b"),
            re.compile(r"^# .*[(\[:-]\s*" + _GONE + r"\b", re.I),
            re.compile(r"\bthis (?:[\w`./-]+ ){0,4}" + _REPO_WORD + r" (?:is|has been) (?:now )?[\W_]*" + _GONE + r"\b", re.I))


def _git(path, *args):
    from .git_ingest import _git as run

    return run(path, *args)


def _safe(name):
    """A repo, branch or folder name as it may be shown to an agent: one word, so it cannot carry a sentence."""
    return re.sub(r"[^\w./@+-]+", "_", name)[:60]


def _day(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()


def _repos(root):
    """The repo at root, else the repos directly inside it, else the repo root is a folder of. One path per repository
    (worktrees of one repo count once); folders this user cannot open are left out."""
    paths = [root] if (root / ".git").exists() else sorted(
        (p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".") and os.access(p, os.R_OK | os.X_OK)),
        key=lambda p: ((p / ".git").is_file(), p.name))
    found = {}
    for path in paths:
        if (path / ".git").exists():
            try:
                shared = Path(_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
            except ValueError:
                shared = path / ".git"
            home = shared.parent if shared.name == ".git" else path
            found.setdefault(shared, (home if home.is_dir() else path, shared))
        elif _banner_in(path):
            found[path] = path, None
    if not found:
        try:
            return _repos(Path(_git(root, "rev-parse", "--show-toplevel").strip()))
        except ValueError:
            pass
    return list(found.values())


def _banner(text):
    """The line number of a notice at the top of a README that the whole repo is retired, or None."""
    lines = [(n, line) for n, line in enumerate(text.splitlines(), 1) if line.strip()][:BANNER_LINES]
    return next((n for n, line in lines if any(p.search(line) for p in _BANNERS)), None)


_NOTICES = re.compile(r"(?:README(?:\.\w+)?|AGENTS\.md|CLAUDE\.md)", re.I)


def _banner_in(path):
    for file in sorted(path.iterdir()):
        if _NOTICES.fullmatch(file.name) and file.is_file() and not file.is_symlink():
            with file.open(encoding="utf-8", errors="replace") as stream:
                if line := _banner(stream.read(8192)):
                    return f"{file.name}:{line}"
    return ""


def _tips(path):
    """({branch: newest Tip of its local and origin copies}, default branch, local branch count)."""
    tips, default, local = {}, "", 0
    rows = _git(path, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(committerdate:unix)%09%(symref)",
                "refs/heads", "refs/remotes/origin").splitlines()
    for ref, sha, when, symref in (row.split("\t") for row in rows):
        if ref == "refs/remotes/origin/HEAD":
            default = symref.removeprefix("refs/remotes/origin/")
            continue
        if not when:
            continue
        remote = ref.startswith("refs/remotes/origin/")
        name = ref.removeprefix("refs/remotes/origin/" if remote else "refs/heads/")
        local += not remote
        old = tips.get(name)
        best = max((t for t in (old, Tip(sha, int(when), remote)) if t), key=lambda t: (t.time, t.on_origin))
        tips[name] = best._replace(on_origin=remote or bool(old and old.on_origin))
    if default not in tips:
        default = next((name for name in ("main", "master") if name in tips), "")
    if not default and tips:
        head = _git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()
        default = head if head in tips else max(tips, key=lambda name: tips[name].time)
    return tips, default, local


def _newer(path, tips, default):
    """The branch that most merged work landed on after the default branch's last commit, else the newest one with
    commits the default lacks. Merging the default branch into a feature branch does not count as work landing."""
    base, found = tips[default], {}
    for name, tip in tips.items():
        if name == default or tip.time <= base.time:
            continue
        commits = {}
        for row in _git(path, "-c", "log.showSignature=false", "log", "--format=%H%x09%P%x09%s",
                        f"{base.sha}..{tip.sha}").splitlines():
            sha, parents, subject = row.split("\t", 2)
            commits[sha] = parents.split(), subject
        if commits:
            found[name] = commits
    ranked = []
    for name, commits in found.items():
        tip, merges, numbers = tips[name], 0, set()
        at = tip.sha
        while at in commits:
            parents, subject = commits[at]
            if number := re.search(r"\(#(\d+)\)$", subject):
                numbers.add(number[1])
            elif any(parent in commits for parent in parents[1:]):
                merges += 1
            at = parents[0] if parents else ""
        landed = merges + len(numbers)
        inside = sum(tip.sha in other for other in found.values()) if landed else 0
        ranked.append((landed, inside, tip.on_origin, tip.time, name))
    for landed, _, _, when, name in sorted(ranked, reverse=True)[:1]:
        commits, idle = len(found[name]), when - base.time
        if landed >= LANDED and idle >= LANDED_IDLE or commits >= COMMITS and idle >= COMMITS_IDLE:
            return Newer(name, commits, landed)
    return None


def _files(path, sha):
    return _git(path, "ls-tree", "-r", "--name-only", sha).splitlines()


def _configs(path, sha, files):
    """{path: text} of the deploy files of a commit: workflows that deploy, deploy*.sh, wrangler and vercel files."""
    wanted = [f for f in files if _WORKFLOW.match(f) or _CONFIG.search(f) and f.count("/") <= 2]
    texts = {f: _git(path, "cat-file", "blob", f"{sha}:{f}") for f in wanted}
    return {f: text for f, text in texts.items() if not _WORKFLOW.match(f) or _DEPLOYS.search(text)}


def _pushed(lines):
    """(line number, branch) for every branch under `on: push: branches:` of a workflow."""
    stack, found = [], []
    for number, raw in enumerate(lines, 1):
        line = raw.split(" #")[0].rstrip()
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if text.startswith("- "):
            if [key for _, key in stack[-2:]] == ["push", "branches"] and indent >= stack[-1][0]:
                found.append((number, text[2:].strip(" \"'")))
            continue
        key, _, value = text.partition(":")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        stack.append((indent, key.strip("\"'")))
        if [key for _, key in stack[-2:]] == ["push", "branches"]:
            found += [(number, name.strip(" \"'")) for name in value.strip(" []").split(",") if name.strip()]
    return found


def _declared(configs, tips):
    """(branch, file:line) that the deploy files name as their source, production files first; None when none does.
    The --branch of `wrangler pages deploy` is a Cloudflare label, not a git branch, so it never counts."""
    found = []
    for file, text in configs.items():
        lines = text.splitlines()
        if _WORKFLOW.match(file):
            named = _pushed(lines) + [(n, next(filter(None, m.groups()))) for n, line in enumerate(lines, 1)
                                      for m in _JOB_BRANCH.finditer(line)]
        elif file.endswith(".sh"):
            patterns = [_SCRIPT_BRANCH] + [_COMPARED] * bool(_CURRENT_BRANCH.search(text))
            named = [(n, next(filter(None, m.groups()))) for n, line in enumerate(lines, 1)
                     if not line.lstrip().startswith("#") for p in patterns for m in p.finditer(line)]
        else:
            continue
        rank = 0 if _PRODUCTION.search(file) else 2 if _PREVIEW.search(file) else 1
        found += [(rank, file, n, name) for n, name in named if name in tips]
    return next(((name, f"{file}:{n}") for _, file, n, name in sorted(found)), None)


def _folder(path, files, configs, base, sha):
    """The top folder the live site or app is in: named by a deploy command, else the one that holds most files
    changed since the default branch stopped (base), else the only folder with a deploy config; "" when unclear."""
    folders = {f.partition("/")[0] for f in files if "/" in f} - _SIDE_FOLDERS
    for file, text in configs.items():
        for line in text.splitlines():
            if (found := _DEPLOY_DIR.search(line)) and found[1] in folders and not line.lstrip().startswith("#"):
                return found[1]
    if base:
        changed = [f for f in _git(path, "diff", "--name-only", "--diff-filter=AMR", base, sha).splitlines()
                   if f.partition("/")[0] not in _SIDE_FOLDERS]
        top = Counter(f.partition("/")[0] for f in changed if "/" in f).most_common(1)
        if top and top[0][1] >= .6 * len(changed):
            return top[0][0]
    homes = {f.partition("/")[0] if "/" in f else "" for f in configs if not _WORKFLOW.match(f)}
    return (homes & folders).pop() if len(homes) == 1 and homes & folders else ""


def _worktrees(path, now):
    """(worktrees beside the main one, how many of them are missing or idle for IDLE_WORKTREE)."""
    blocks = [b.splitlines() for b in _git(path, "worktree", "list", "--porcelain").strip().split("\n\n")][1:]
    heads, stale = [], 0
    for block in blocks:
        if any(line.startswith("prunable") for line in block):
            stale += 1
        else:
            heads += [line[5:] for line in block if line.startswith("HEAD ")]
    for sha in heads:
        try:
            stale += now - int(_git(path, "show", "-s", "--format=%ct", sha).split()[-1]) > IDLE_WORKTREE
        except (ValueError, IndexError):
            stale += 1
    return len(blocks), stale


def _fetched(shared):
    """When the origin branches were last updated, as far as the files git leaves behind show; None without origin."""
    if not (shared / "refs/remotes/origin").is_dir() and not (shared / "packed-refs").is_file():
        return None
    times = [(shared / name).stat().st_mtime for name in ("FETCH_HEAD", "packed-refs", "refs/remotes/origin")
             if (shared / name).exists()]
    return max(times, default=None)


def inspect(path, shared, now=None):
    """The facts about one repo. Raises ValueError when git cannot read it."""
    now = now or time.time()
    repo = dict(name=_safe(path.name), path=str(path), branch="", folder="", default="", default_last="", why="",
                declared=False, deploys="", check="", newest="", retired="", local_branches=0, worktrees=0,
                stale_worktrees=0, fetched="", _tips={}, _sha="", _time=0)
    if shared is None:
        return dict(repo, retired=_banner_in(path))
    tips, default, local = _tips(path)
    if not tips:
        return dict(repo, retired=_banner_in(path))
    newer = _newer(path, tips, default)
    strong = bool(newer and newer.landed >= LANDED)
    looked = tips[newer.name if newer else default].sha
    files = _files(path, looked)
    named = _declared(_configs(path, looked, files), tips)
    branch = newer.name if strong else named[0] if named else default
    tip, main = tips[branch], tips[default]
    drifted = branch != default and main.time < tip.time
    last = _day(main.time)
    if named and named[0] == branch:
        why = f"{named[1]} names it"
    elif strong:
        why = (f"{newer.landed} merges and {newer.commits} commits landed there after the last commit on {default} "
               f"({last}), and no deploy file names it")
    else:
        why = ""
    if tip.sha != looked:
        files = _files(path, tip.sha)
    configs = _configs(path, tip.sha, files)
    retired = ""
    for file in (f for f in files if _NOTICES.fullmatch(f)):
        if line := _banner(_git(path, "cat-file", "blob", f"{tip.sha}:{file}")):
            retired = f"{file}:{line}"
            break
    worktrees, stale = _worktrees(path, now)
    fetched = _fetched(shared) if any(t.on_origin for t in tips.values()) else None
    return dict(repo, branch=branch, folder=_folder(path, files, configs, main.sha if drifted else "", tip.sha),
                default=default, default_last=last, why=why, declared=bool(named and named[0] == branch),
                deploys=named[0] if named and named[0] != branch else "",
                check=newer.name if newer and not strong and not named else "",
                newest=default if branch != default and not drifted else "",
                retired=retired or ("" if drifted else _banner_in(path)), local_branches=local, worktrees=worktrees,
                stale_worktrees=stale, fetched=_day(fetched) if fetched and now - fetched > OLD_FETCH else "",
                _tips=tips, _sha=tip.sha, _time=tip.time)


def scan(roots, now=None):
    """(facts per repo, plain-English problems) for the repos at or directly inside each folder."""
    found, problems, seen = [], [], set()
    for root in map(Path, roots):
        if not root.is_dir():
            problems.append(f"{root} is not here right now, so its repos are missing from this check")
            continue
        for path, shared in _repos(root):
            if path in seen:
                continue
            seen.add(path)
            try:
                found.append(inspect(path, shared, now))
            except (OSError, ValueError) as error:
                problems.append(f"{path} could not be read: {ledger._one_line(str(error), 200)}")
    twice = Counter(repo["name"] for repo in found)
    for repo in found:
        if twice[repo["name"]] > 1:
            repo["name"] = _safe("/".join(Path(repo["path"]).parts[-2:]))
    return sorted(found, key=lambda repo: repo["name"]), problems


def _loud(repo):
    return bool(repo["check"] or repo["branch"] != repo["default"])


def _segment(repo):
    branch, default = _safe(repo["branch"]), _safe(repo["default"])
    if branch == default:
        text = f"{repo['name']}: branch {branch}"
    else:
        text = f"{repo['name']}: {'live branch' if repo['declared'] else 'live work is on branch'} {branch}"
    if repo["folder"]:
        text += f", folder {_safe(repo['folder'])}/"
    if repo["newest"]:
        text += f" (newest work is on {default})"
    elif branch != default:
        text += f", NOT {default} (last commit {repo['default_last']})"
    if repo["deploys"]:
        text += f"; deploy files name {_safe(repo['deploys'])}"
    if repo["check"]:
        text += f", but {_safe(repo['check'])} is newer (last {default} commit {repo['default_last']}): ask which is live"
    return text + (f" (remote last fetched {repo['fetched']})" if repo["fetched"] else "")


def statement(repos):
    """(the one-line ledger text, repos that need care but did not fit): retired repos, then repos whose live branch is
    a trap, then the rest, each newest work first."""
    newest = sorted(repos, key=lambda repo: -repo["_time"])
    live = sorted((repo for repo in newest if repo["branch"] and not repo["retired"]), key=lambda repo: not _loud(repo))
    retired = [repo["name"] for repo in newest if repo["retired"]]
    kept, shown = [HEADER], len(retired)
    while shown and len(RETIRED + ", ".join(retired[:shown])) > RECORD_CHARS // 2:
        shown -= 1
    kept += [RETIRED + ", ".join(retired[:shown])] if shown else []
    for number, repo in enumerate(live):
        if len(SEP.join([*kept, _segment(repo)])) > RECORD_CHARS:
            break
        kept.append(_segment(repo))
    else:
        number = len(live)
    missed = retired[shown:] + [repo["name"] for repo in live[number:]]
    kept += [f"+{len(missed)} more: {SOURCE}"] if missed else []
    return SEP.join(kept), retired[shown:] + [repo["name"] for repo in live[number:] if _loud(repo)]


def _state(folder):
    try:
        state = json.loads((Path(folder) / STATE).read_text(encoding="utf-8"))
        roots = state.get("roots", [])
        return dict(roots=[r for r in roots if isinstance(r, str)], checked=str(state.get("checked", "")))
    except (OSError, ValueError, AttributeError, TypeError):
        return dict(roots=[], checked="")


def sync(store, roots=(), scope="private", only=False):
    """Scan the folders already tracked plus roots (or, with only, just roots) and update the one ledger record.
    Returns (repos, problems, decision). Raises ValueError, writing nothing, when there is no repo to describe."""
    folder = ledger.book(store, scope)
    roots = list(dict.fromkeys([*([] if only else _state(folder)["roots"]),
                                *(str(Path(root).expanduser().absolute()) for root in roots)]))
    if not roots:
        raise ValueError("nothing to scan yet; pass your projects folder, for example: coldmemory sync-workspace ~/projects")
    repos, problems = scan(roots)
    if not repos:
        raise ValueError("; ".join(problems) or f"no git repo at or directly inside {', '.join(roots)}")
    text, missed = statement(repos)
    if missed:
        problems.append(f"these need care but did not fit in the record, so agents are not warned about them: "
                        f"{', '.join(missed)}; track fewer folders with --only")
    decision = ledger.decide(folder, KEY, text, source=SOURCE, author="coldmemory")
    ledger._write(folder / STATE, json.dumps(dict(roots=roots, checked=ledger.now_iso())) + "\n")
    return repos, problems, decision


def line(folder, cwd=None, room=LINE_TOKENS):
    """The record as one line of at most room tokens, or "" before the first sync: the repo cwd is in, then retired
    repos, then the others. It says so when the last check is over a day old."""
    from .push import tokens

    record = ledger._read(Path(folder) / f"{KEY}.md")
    if record is None:
        return ""
    head, *parts = record.quote.split(SEP)
    checked = _state(folder)["checked"] or record.decided
    age = time.time() - ledger._seconds(checked)
    old = f"; {int(age // DAY)}d ago, may be out of date, run: {SOURCE}" if age > OLD_CHECK else ""
    head += f" (checked {checked[:16].replace('T', ' ')}Z{old})"
    names = next((part[len(RETIRED):].split(", ") for part in parts if part.startswith(RETIRED)), [])
    others = [part for part in parts if not part.startswith((RETIRED, "+"))]
    here = f"{cwd or ''}/"
    known = [(here.rfind(f"/{name}/"), len(name), name) for name in [*names, *(part.partition(": ")[0] for part in others)]]
    place, _, own = max(known, default=(-1, 0, ""))
    first = []
    if place >= 0 and own in names:
        first = [f"STOP: {own} is RETIRED, do not edit it"]
        names.remove(own)
    elif place >= 0:
        first = [part for part in others if part.partition(": ")[0] == own]
        others = [part for part in others if part not in first]

    def render(items):
        return f"{head}: " + "; ".join(items) + "."

    kept, shown = list(first), len(names)
    tail = [f"+99 more, run: {SOURCE}"]
    while shown and tokens(render([*kept, RETIRED + ", ".join(names[:shown]), *tail])) > room:
        shown -= 1
    if shown:
        kept.append(RETIRED + ", ".join(names[:shown]))
    left = len(names) - shown + sum(int(part[1:].split()[0]) for part in parts if part.startswith("+"))
    for number, part in enumerate(others):
        more = tail if left or number < len(others) - 1 else []
        if tokens(render([*kept, part, *more])) <= room:
            kept.append(part)
        else:
            left += 1
    return render([*kept, *([f"+{left} more, run: {SOURCE}"] if left else [])])


def _tidy(repo):
    found = []
    if repo["local_branches"] > MANY_BRANCHES:
        found.append(f"{repo['local_branches']} local branches")
    if repo["stale_worktrees"]:
        found.append(f"{repo['stale_worktrees']} of {repo['worktrees']} extra worktrees missing or idle over "
                     f"{IDLE_WORKTREE // DAY} days")
    return " and ".join(found)


def report(repos, problems, cite):
    live = [repo for repo in repos if not repo["retired"]]
    groups = (
        ("WATCH OUT: the default branch is not where the live work is",
         [f"{_segment(r)}" + (f"\n  Why: {r['why']}." if r["why"] else "") for r in live
          if r["branch"] != r["default"]]),
        ("CHECK: a newer branch may be the live one", [_segment(r) for r in live if r["check"]]),
        ("RETIRED: do not edit", [f"{r['name']} ({r['retired']} says so)" for r in repos if r["retired"]]),
        ("CLEAN UP", [f"{r['name']}: {tidy}" for r in repos if (tidy := _tidy(r))]),
        ("FINE", [", ".join(_segment(r).replace(": branch", " on", 1) for r in live if r["branch"] and not _loud(r))]),
        ("PROBLEMS", problems))
    lines = [f"Checked {len(repos)} repo{'s' * (len(repos) != 1)}."]
    for title, items in groups:
        if any(items):
            lines += ["", title, *(f"- {item}" for item in items)]
    if any(r["fetched"] for r in repos):
        lines += ["", "Some repos were last fetched days ago. Run `git fetch` there, then this command again."]
    return "\n".join([*lines, "", f"Saved to {cite}. `coldmemory brief` and the prompt hook show it first."])


def _public(repo):
    return {key: value for key, value in repo.items() if not key.startswith("_")}


def run_sync(args):
    folder = ledger.book(args.store, args.scope)
    roots = args.root or ([] if _state(folder)["roots"] and not args.only else ["."])
    repos, problems, decision = sync(args.store, roots, args.scope, args.only)
    cite = decision.cite(ledger.store_of(folder))
    if args.json:
        print(json.dumps(dict(repos=[_public(r) for r in repos], problems=problems, cite=cite, record=decision.quote)))
    else:
        print(report(repos, problems, cite))


def _mentions(text, name):
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.I)


_EXTENSION = re.compile(r"\.(?:md|txt|py|tsx?|jsx?|json|jsonc|ya?ml|toml|sh|html|css|sql|rs|go)$", re.I)
_BRANCH_SAID = re.compile(r"\borigin/([\w][\w./-]*\w)|\bbranch [`\"']([\w][\w./-]*\w)[`\"']|[`\"']([\w][\w./-]*\w)[`\"'] branch\b"
                          r"|\bbranch ([\w][\w.-]*(?:/|\d)[\w./-]*\w)")


def _says_branch(text, name):
    name = re.escape(name)
    return re.search(rf"(?:\borigin/|\b(?:on|to|from|against|off|into|branch)\s+)[`\"']?{name}(?![\w/-]|\s+(?:page|site|menu|nav))"
                     rf"|(?<![\w/-]){name}[`\"']?\s+branch\b", text, re.I)


def _broken(text, repos, trees):
    """Plain-English reasons why a rule's words no longer match the workspace."""
    found = []
    if not re.search(r"\b(?:retired?|deprecated|archived)\b", text, re.I):
        found += [f"it names {r['name']}, which is retired" for r in repos if r["retired"] and _mentions(text, r["name"])]
    live = [repo for repo in repos if repo["branch"] and not repo["retired"]]
    for repo in live:
        if (repo["branch"] != repo["default"] and not repo["newest"] and _mentions(text, repo["name"])
                and _says_branch(text, repo["default"]) and not _mentions(text, repo["branch"])):
            found.append(f"it says {repo['default']}, but live work in {repo['name']} is on {repo['branch']}")
    branches = {name for repo in repos for name in repo["_tips"]}
    for said in _BRANCH_SAID.finditer(text) if branches else ():
        name = next(filter(None, said.groups()))
        if name not in branches and name != "HEAD":
            found.append(f"branch {name} is not in any tracked repo")
    for token in re.split(r"[\s`\"'()\[\],;]+", re.sub(r"\w+://\S+", " ", text)):
        token = re.sub(r":\d+(?:-\d+)?$", "", token.rstrip(".:!?"))
        if "/" not in token or re.search(r"[*<>{}$|]", token):
            continue
        if token.startswith(("/", "~/")):
            full = Path(os.path.expanduser(token))
            if len(full.parts) > 2 and Path(*full.parts[:2]).is_dir() and not os.path.lexists(full):
                found.append(f"{token} is not on this machine")
        elif _EXTENSION.search(token) and trees and not re.match(r"\w[\w-]*\.\w+/", token):
            inside = token.removeprefix("./")
            for repo in live:
                inside = inside.removeprefix(repo["name"] + "/")
            if not any(file == inside or file.endswith("/" + inside) for files in trees.values() for file in files):
                base = inside.rpartition("/")[2]
                same = [f"{name}/{file}" for name, files in trees.items() for file in files
                        if file.rpartition("/")[2] == base]
                found.append(f"{token} is not on any live branch" + (f"; it may now be {same[0]}" if len(same) == 1 else ""))
    return list(dict.fromkeys(found))


def audit(store, scope="private", days=7, now=None):
    """(rows for rules that look stale, number of rules checked, problems). Rows with a broken reference come first.
    Commits kept by ingest-git and the workspace record itself are not rules."""
    from . import owner_memory

    folder = ledger.book(store, scope)
    roots = _state(folder)["roots"]
    repos, problems = scan(roots) if roots else ([], [f"no folders are tracked, so repo, branch and file names were not "
                                                      f"checked; run: {SOURCE} ~/projects"])
    trees = {repo["name"]: _files(repo["path"], repo["_sha"]) for repo in repos if repo["_sha"] and not repo["retired"]}
    entries = [("rules/" + d.key, d) for d in owner_memory.rules(folder)]
    entries += [(d.key, d) for d in ledger.load(folder) if d.key != KEY and not d.key.startswith("git-")]
    rows = []
    for name, d in entries:
        age = int(((now or time.time()) - ledger._seconds(d.decided)) // DAY)
        reasons = _broken(" ".join([d.quote, *d.why_not]), repos, trees)
        if reasons or age >= days:
            rows.append(dict(key=name, decided=d.decided, age_days=age, quote=d.quote, cite=d.cite(ledger.store_of(folder)),
                             reasons=reasons))
    return sorted(rows, key=lambda row: (not row["reasons"], -row["age_days"], row["key"])), len(entries), problems


def apply(store, keys, rows, scope="private"):
    """Retire the named flagged rules; they move to history/. Nothing changes when any key is not flagged."""
    from . import owner_memory

    if unknown := [key for key in keys if key not in {row["key"] for row in rows}]:
        raise ValueError(f"not flagged, so nothing was changed: {', '.join(unknown)}")
    folder = ledger.book(store, scope)
    for key in dict.fromkeys(keys):
        if key.startswith("rules/"):
            owner_memory.undo(folder, key=key.removeprefix("rules/"))
        else:
            ledger.forget(folder, key)


def run_audit(args):
    if args.days < 0:
        raise ValueError("--days must be 0 or more")
    rows, checked, problems = audit(args.store, args.scope, args.days)
    if args.apply:
        apply(args.store, args.apply, rows, args.scope)
    if args.json:
        print(json.dumps(dict(checked=checked, flagged=rows, problems=problems, retired=args.apply or [])))
        return
    lines = [f"Checked {checked} rule{'s' * (checked != 1)} and decisions. {len(rows)} need{'s' * (len(rows) == 1)} a look."]
    for title, broken in (("POINTS AT SOMETHING RETIRED, MOVED OR GONE", True),
                          (f"OLD: nobody has changed these for {args.days:g} days or more, so check they still hold", False)):
        group = [row for row in rows if bool(row["reasons"]) == broken]
        lines += ["", title] if group else []
        for row in group:
            quote = row["quote"] if len(row["quote"]) <= 120 else row["quote"][:120].rstrip() + " [...]"
            lines += [f"- {row['key']} ({row['age_days']}d old, {row['cite']}): \"{quote}\""]
            lines += [f"  Why: {'; '.join(row['reasons'])}."] if broken else []
    lines += ["", *(f"Not checked: {problem}." for problem in problems)] if problems else []
    if args.apply:
        lines += ["", f"Retired {', '.join(dict.fromkeys(args.apply))}. The old text stays in history/."]
    elif rows:
        lines += ["", "Nothing was changed. To retire one: coldmemory audit-rules --apply KEY (its text stays in history/)."]
    print("\n".join(lines))


def register(commands):
    from .hook_cmd import default_store

    sub = commands.add_parser("sync-workspace", help="record which repo, branch and folder is live and which are retired")
    sub.set_defaults(run=run_sync)
    sub.add_argument("root", nargs="*", help="a repo, or a folder of repos, to track from now on "
                                             "(default: the tracked folders, else the current one)")
    sub.add_argument("--only", action="store_true", help="track only these folders and drop the earlier ones")
    audit_ = commands.add_parser("audit-rules", help="list rules that are old or name something retired, moved or gone")
    audit_.set_defaults(run=run_audit)
    audit_.add_argument("--days", type=float, default=7, help="call a rule old after this many days (default: 7)")
    audit_.add_argument("--apply", nargs="+", metavar="KEY", help="retire these flagged rules (kept in history/)")
    for command in (sub, audit_):
        command.add_argument("--store", default=str(default_store()))
        command.add_argument("--scope", default="private")
        command.add_argument("--json", action="store_true")
