"""Read-only multi-agent instruction linter (CLAUDE.md, AGENTS.md, Cursor, Windsurf, Copilot, Gemini)."""

import errno
import json
import os
import re
import stat
import sys
from collections import defaultdict

from . import redact

AGENTS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "copilot": "Copilot",
    "gemini": "Gemini CLI",
}
AGENT_ORDER = tuple(AGENTS)

DEFAULT_MAX_FILE_TOKENS = 4000
DEFAULT_MAX_AGENT_TOKENS = 8000
MAX_READ_BYTES = 1024 * 1024  # 1 MiB safety ceiling per instruction file
DISCOVER_MAX_DIRS = 20000
MAX_CONFLICTS = 200
MAX_BLIND_SPOTS = 500
MAX_POSTING_LIST = 32
MAX_FUZZY_CANDIDATES_PER_RULE = 32
MAX_FUZZY_COMPARISONS = 10000

CONFIG_DIRS = frozenset({".claude", ".codex", ".cursor", ".windsurf", ".github", ".gemini"})
SUBFOLDER_CONFIG_DIRS = frozenset({".claude", ".codex", ".cursor", ".windsurf", ".gemini"})
CONFIG_DIR_AGENTS = {
    ".claude": ("claude",),
    ".codex": ("codex",),
    ".cursor": ("cursor",),
    ".windsurf": ("windsurf",),
    ".github": ("copilot",),
    ".gemini": ("gemini",),
}
SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".worktrees", "node_modules", ".venv", "venv",
    "__pycache__", ".tox", "dist", "build", "target", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".next", ".nuxt", "vendor",
})

_TEXT_RULE_SUFFIXES = (".md", ".mdc", ".txt")

# Top-level / subfolder instruction filenames mapped to (kind, [(agent, base_rank, role), ...]).
_ROOT_EXACT = {
    "CLAUDE.md": ("claude_root", (("claude", 20, "primary"),)),
    "CLAUDE.local.md": ("claude_local", (("claude", 30, "local"),)),
    "AGENTS.md": ("agents_root", (("codex", 20, "primary"), ("cursor", 10, "fallback"))),
    "AGENTS.override.md": ("agents_override", (("codex", 30, "override"),)),
    ".cursorrules": ("cursor_legacy", (("cursor", 20, "legacy"),)),
    ".windsurfrules": ("windsurf_legacy", (("windsurf", 20, "legacy"),)),
    "GEMINI.md": ("gemini_root", (("gemini", 20, "primary"),)),
}

_SUBFOLDER_EXACT = {
    "CLAUDE.md": ("claude_override", (("claude", 2, "override"),)),
    "CLAUDE.local.md": ("claude_local_override", (("claude", 3, "override"),)),
    "AGENTS.md": ("agents_override", (("codex", 2, "override"), ("cursor", 1, "override"))),
    "AGENTS.override.md": ("agents_override_file", (("codex", 3, "override"),)),
    "GEMINI.md": ("gemini_override", (("gemini", 2, "override"),)),
    ".cursorrules": ("cursor_override", (("cursor", 2, "override"),)),
    ".windsurfrules": ("windsurf_override", (("windsurf", 2, "override"),)),
}

# Clause splitting keeps negation/contrast cues attached to the right clause.
_CLAUSE_SPLIT = re.compile(
    r"\s*(?:;|\s+(?=(?:instead\s+of|rather\s+than)\b)|,\s*(?=(?:never|not|do\s+not|don't|avoid|but|instead\s+of|rather\s+than|always|use|prefer|must)\b))\s*",
    re.I,
)

_NEGATIVE_CUE = re.compile(
    r"\b(?:never|do\s+not|don't|dont|must\s+not|mustn't|forbid(?:den)?|ban(?:ned)?|"
    r"avoid|disallow(?:ed)?|stop\s+using|instead\s+of|rather\s+than|no\s+(?:longer\s+use|more))\b",
    re.I,
)
_POSITIVE_CUE = re.compile(
    r"\b(?:always|must|prefer|use|run|indent(?:\s+(?:with|using))?|install(?:\s+with|\s+via)?|manage(?:\s+with|\s+via)?|"
    r"require(?:d)?|enforce|enable|allow|keep|stick\s+to|default\s+to|choose|pick)\b",
    re.I,
)
_NORMATIVE_LINE = re.compile(
    r"\b(?:always|never|must(?:\s+not)?|do\s+not|don't|forbid(?:den)?|avoid|prefer|"
    r"required|rule\s*:|important\s*:|policy\s*:|use\s+(?:pnpm|npm|yarn|bun|uv|poetry|pip|pytest|unittest|vitest|jest|tabs|spaces|single\s+quotes|double\s+quotes|squash|rebase))\b",
    re.I,
)
_RULE_HEADING = re.compile(
    r"\b(?:rules?|constraints?|guidelines?|policies|policy|standards?|conventions?|do(?:'s|s)?\s*(?:&|and|/)\s*don'?ts?|must(?:\s+not)?|workflow|git|testing|tooling)\b",
    re.I,
)

# Structured exclusive-choice and binary-choice domains for high-precision conflict detection.
_DOMAINS = (
    ("package_manager_js", "exclusive", (
        ("pnpm", re.compile(r"\bpnpm\b", re.I)),
        ("npm", re.compile(r"\bnpm\b", re.I)),
        ("yarn", re.compile(r"\byarn\b", re.I)),
        ("bun", re.compile(r"\bbun\b(?!\s+test\b)", re.I)),
    )),
    ("package_manager_py", "exclusive", (
        ("uv", re.compile(r"\buv\b", re.I)),
        ("poetry", re.compile(r"\bpoetry\b", re.I)),
        ("pipenv", re.compile(r"\bpipenv\b", re.I)),
        ("pdm", re.compile(r"\bpdm\b", re.I)),
        ("conda", re.compile(r"\bconda\b", re.I)),
        ("pip", re.compile(r"\bpip3?\b", re.I)),
    )),
    ("merge_strategy", "exclusive", (
        ("squash", re.compile(r"\bsquash(?:[- ]merge)?\b", re.I)),
        ("rebase", re.compile(r"\brebase(?:[- ]merge)?\b", re.I)),
        ("merge_commit", re.compile(r"\bmerge[- ]commits?\b|\bno[- ]ff\b", re.I)),
    )),
    ("force_push", "binary", (
        ("force_push", re.compile(r"\bforce[- ]push(?:ing)?\b|\bgit\s+push\s+(?:-f|--force)\b", re.I)),
    )),
    ("direct_push_main", "binary", (
        ("direct_push_main", re.compile(
            r"(?<!force-)(?<!force )\bpush(?:ing)?\s+(?:directly\s+)?to\s+(?:`?main`?|`?master`?)\b"
            r"|\bcommit(?:ting)?\s+directly\s+to\s+(?:`?main`?|`?master`?)\b",
            re.I,
        )),
    )),
    ("test_runner_js", "exclusive", (
        ("vitest", re.compile(r"\bvitest\b", re.I)),
        ("jest", re.compile(r"\bjest\b", re.I)),
        ("mocha", re.compile(r"\bmocha\b", re.I)),
        ("bun_test", re.compile(r"\bbun\s+test\b", re.I)),
    )),
    ("test_runner_py", "exclusive", (
        ("pytest", re.compile(r"\bpytest\b", re.I)),
        ("unittest", re.compile(r"\bunittest\b", re.I)),
    )),
    ("indentation", "exclusive", (
        ("tabs", re.compile(
            r"\b(?:indent(?:ation)?\s+(?:with|using)\s+tabs?|tabs?\s+(?:for\s+indent(?:ation)?|indent(?:ation)?|only)"
            r"|(?:use|prefer|never\s+use|avoid|instead\s+of|not)\s+tabs?)\b",
            re.I,
        )),
        ("spaces", re.compile(
            r"\b(?:indent(?:ation)?\s+(?:with|using)\s+(?:\d+\s+)?spaces?|(?:\d+\s+)?spaces?\s+(?:for\s+indent(?:ation)?|indent(?:ation)?|only)"
            r"|(?:use|prefer|never\s+use|avoid|instead\s+of|not)\s+(?:\d+\s+)?spaces?)\b",
            re.I,
        )),
    )),
    ("quotes", "exclusive", (
        ("single_quotes", re.compile(r"\bsingle\s+quotes?\b", re.I)),
        ("double_quotes", re.compile(r"\bdouble\s+quotes?\b", re.I)),
    )),
    ("semicolons", "binary", (
        ("semicolons", re.compile(r"\bsemicolons?\b", re.I)),
    )),
    ("conventional_commits", "binary", (
        ("conventional_commits", re.compile(r"\bconventional\s+commits?\b", re.I)),
    )),
    ("co_authored_by", "binary", (
        ("co_authored_by", re.compile(r"\bco-authored-by\b", re.I)),
    )),
)

# Domain-intrinsic words that don't represent separate extra requirements on a structured rule line.
_DOMAIN_BOILERPLATE = frozenset({
    "pnpm", "npm", "yarn", "bun", "uv", "poetry", "pipenv", "pdm", "conda", "pip", "pip3",
    "package", "packages", "manager", "management", "install", "installation", "dependency",
    "dependencies", "python", "node", "javascript", "typescript",
    "squash", "squash-merge", "rebase", "rebase-merge", "merge", "merges", "commit", "commits",
    "strategy", "pull", "request", "requests", "prs", "branch", "branches",
    "force", "force-push", "push", "pushing", "directly", "main", "master", "shared",
    "vitest", "jest", "mocha", "pytest", "unittest", "test", "tests", "runner", "testing",
    "tab", "tabs", "space", "spaces", "indent", "indentation", "single", "double", "quote", "quotes",
    "semicolon", "semicolons", "conventional", "co-authored-by", "use", "using", "prefer", "instead",
    "rather", "than", "run", "running",
})

# Explicit "Key: value" rules (e.g. "Package manager: pnpm", "Merge strategy: squash").
_KV_RULE_RE = re.compile(
    r"^(?:[-*+]\s+)?\*{0,2}(package\s+manager|merge\s+strategy|test\s+runner|indentation|quotes|formatter|linter)\*{0,2}\s*:\s*(.+)$",
    re.I,
)

# Generic imperative polarity extraction for arbitrary rules ("Always run X" vs "Never run X").
_GENERIC_NEG_RE = re.compile(
    r"^(?:[-*+]\s+|\d+[.)]\s+)?(?:never|do\s+not|don't|dont|must\s+not|mustn't|forbid|avoid)\s+([a-z][a-z0-9_./ -]{3,70})",
    re.I,
)
_GENERIC_POS_RE = re.compile(
    r"^(?:[-*+]\s+|\d+[.)]\s+)?(?:always|must)\s+([a-z][a-z0-9_./ -]{3,70})",
    re.I,
)

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into",
    "is", "it", "its", "of", "on", "or", "our", "that", "the", "their", "this",
    "to", "we", "with", "you", "your", "all", "any", "should", "please", "make",
    "sure", "when", "before", "after", "only", "just", "very", "also", "not", "without",
})
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*", re.I)


def estimate_tokens(text):
    """Fast stdlib token estimate (~4 chars/token, 0 for whitespace-only files)."""
    if not text or not text.strip():
        return 0
    return max(1, (len(text) + 3) // 4)


def _classify_rel(rel):
    """Map a workspace-relative POSIX path to (scope, kind, is_override, [(agent, rank, role), ...]) or None."""
    parts = rel.split("/")
    name = parts[-1]
    if not name or name in (".DS_Store", ".gitkeep"):
        return None

    # Root-level exact files.
    if len(parts) == 1:
        hit = _ROOT_EXACT.get(name)
        if hit:
            kind, bindings = hit
            return ".", kind, False, bindings
        return None

    # Root config directories.
    top = parts[0]
    if top == ".claude":
        if parts == [".claude", "CLAUDE.md"]:
            return ".", "claude_config", False, (("claude", 10, "config"),)
        if len(parts) >= 3 and parts[1] == "rules" and name.lower().endswith(".md") and not name.startswith("."):
            return ".", "claude_rule", False, (("claude", 25, "rule"),)
        return None
    if top == ".codex":
        if parts == [".codex", "AGENTS.md"]:
            return ".", "codex_config", False, (("codex", 10, "config"),)
        return None
    if top == ".cursor":
        if len(parts) >= 3 and parts[1] == "rules" and name.lower().endswith((".mdc", ".md")) and not name.startswith("."):
            return ".", "cursor_rule", False, (("cursor", 40, "rule"),)
        return None
    if top == ".windsurf":
        if len(parts) >= 3 and parts[1] == "rules" and not name.startswith("."):
            suffix = os.path.splitext(name)[1].lower()
            if suffix in _TEXT_RULE_SUFFIXES or suffix == "":
                return ".", "windsurf_rule", False, (("windsurf", 40, "rule"),)
        return None
    if top == ".github":
        if parts == [".github", "copilot-instructions.md"]:
            return ".", "copilot_root", False, (("copilot", 20, "primary"),)
        if (len(parts) >= 3 and parts[1] == "instructions"
                and (name.lower().endswith(".instructions.md") or name.lower().endswith(".md"))
                and not name.startswith(".")):
            return ".", "copilot_instruction", False, (("copilot", 40, "rule"),)
        return None
    if top == ".gemini":
        if parts == [".gemini", "GEMINI.md"]:
            return ".", "gemini_config", False, (("gemini", 10, "config"),)
        return None

    # Subfolder config dirs: e.g. packages/api/.claude/CLAUDE.md, packages/api/.cursor/rules/ui.mdc,
    # packages/api/.windsurf/rules/style.md, packages/api/.claude/rules/test.md.
    for idx, seg in enumerate(parts[:-1]):
        if seg in SUBFOLDER_CONFIG_DIRS and idx >= 1:
            scope_parts = parts[:idx]
            if any(p.startswith(".") for p in scope_parts):
                return None
            tail = parts[idx + 1:]
            depth = len(scope_parts)
            scope = "/".join(scope_parts)
            if seg == ".claude":
                if tail == ["CLAUDE.md"]:
                    return scope, "claude_override", True, (("claude", 100 + depth * 10 + 1, "override"),)
                if len(tail) >= 2 and tail[0] == "rules" and name.lower().endswith(".md") and not name.startswith("."):
                    return scope, "claude_rule_override", True, (("claude", 100 + depth * 10 + 2, "override"),)
                return None
            if seg == ".codex":
                if tail == ["AGENTS.md"]:
                    return scope, "codex_override", True, (("codex", 100 + depth * 10 + 1, "override"),)
                return None
            if seg == ".cursor":
                if len(tail) >= 2 and tail[0] == "rules" and name.lower().endswith((".mdc", ".md")) and not name.startswith("."):
                    return scope, "cursor_rule_override", True, (("cursor", 100 + depth * 10 + 4, "override"),)
                return None
            if seg == ".windsurf":
                if len(tail) >= 2 and tail[0] == "rules" and not name.startswith("."):
                    suffix = os.path.splitext(name)[1].lower()
                    if suffix in _TEXT_RULE_SUFFIXES or suffix == "":
                        return scope, "windsurf_rule_override", True, (("windsurf", 100 + depth * 10 + 4, "override"),)
                return None
            if seg == ".gemini":
                if tail == ["GEMINI.md"]:
                    return scope, "gemini_override", True, (("gemini", 100 + depth * 10 + 1, "override"),)
                return None
            return None

    # Regular subfolder exact instruction files (e.g. packages/api/CLAUDE.md, packages/api/AGENTS.md).
    parent_parts = parts[:-1]
    if any(p.startswith(".") for p in parent_parts):
        return None
    hit = _SUBFOLDER_EXACT.get(name)
    if not hit:
        return None
    kind, base_bindings = hit
    depth = len(parent_parts)
    scope = "/".join(parent_parts)
    bindings = tuple((agent, 100 + depth * 10 + offset, role) for agent, offset, role in base_bindings)
    return scope, kind, True, bindings


def _watched_config_dir_agents(rel_parts):
    """Return tuple of agent ids if rel_parts is a watched config dir, else None."""
    if not rel_parts:
        return None
    if len(rel_parts) == 1 and rel_parts[0] in CONFIG_DIRS:
        return CONFIG_DIR_AGENTS[rel_parts[0]]
    if len(rel_parts) == 2:
        if rel_parts[0] in (".claude", ".cursor", ".windsurf") and rel_parts[1] == "rules":
            return CONFIG_DIR_AGENTS[rel_parts[0]]
        if rel_parts[0] == ".github" and rel_parts[1] == "instructions":
            return CONFIG_DIR_AGENTS[".github"]
    for idx, seg in enumerate(rel_parts):
        if seg in SUBFOLDER_CONFIG_DIRS and idx >= 1:
            if any(p.startswith(".") for p in rel_parts[:idx]):
                return None
            tail = rel_parts[idx + 1:]
            if not tail or (seg in (".claude", ".cursor", ".windsurf") and tail == ["rules"]):
                return CONFIG_DIR_AGENTS[seg]
            return None
    return None


def _symlink_reason_at(cur_fd, name, dir_parts, root_real):
    """Describe why a symlink was refused using pinned cur_fd without reading or leaking target contents."""
    try:
        os.stat(name, dir_fd=cur_fd, follow_symlinks=True)
    except OSError:
        return "broken symlink"
    try:
        link_target = os.readlink(name, dir_fd=cur_fd)
        base_dir = os.path.join(root_real, *dir_parts) if dir_parts else root_real
        resolved = os.path.realpath(os.path.join(base_dir, link_target))
        if os.path.commonpath([root_real, resolved]) != root_real:
            return "symlink escapes workspace"
    except (OSError, ValueError):
        return "symlink escapes workspace"
    return "symlink refused (not followed)"


def _open_pinned_root(workspace):
    """Validate workspace root (refusing symlinks including symlink/ and symlink/.) and return (root_fd, root_real)."""
    raw = os.path.expanduser(str(workspace))
    target = raw
    while len(target) > 1:
        if target.endswith(os.sep):
            target = target[:-1] or os.sep
        elif target.endswith(os.sep + "."):
            target = target[:-2] or os.sep
        else:
            break
    if not os.path.lexists(target):
        raise ValueError(f"workspace path does not exist: {workspace}")
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        root_fd = os.open(target, flags)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise ValueError(f"refused {workspace}: workspace root is a symlink") from None
        if error.errno == errno.ENOTDIR:
            if os.path.islink(target):
                raise ValueError(f"refused {workspace}: workspace root is a symlink") from None
            raise ValueError(f"not a directory: {workspace}") from None
        if error.errno == errno.ENOENT:
            raise ValueError(f"workspace path does not exist: {workspace}") from None
        raise ValueError(f"cannot open workspace {workspace}: {error.strerror or error}") from None
    return root_fd, os.path.realpath(target)


def _open_regular_under_fd(root_fd, rel):
    """Open rel component-by-component from pinned root_fd with O_NOFOLLOW; return (text, byte_size)."""
    parts = rel.split("/")
    step_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    file_flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    )
    parent = root_fd
    owned_parent = False
    try:
        try:
            for part in parts[:-1]:
                child = os.open(part, step_flags, dir_fd=parent)
                if owned_parent:
                    os.close(parent)
                parent = child
                owned_parent = True
            fd = os.open(parts[-1], file_flags, dir_fd=parent)
        finally:
            if owned_parent:
                os.close(parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError("symlink refused (not followed)") from None
        if error.errno in (errno.EACCES, errno.EPERM):
            raise ValueError("permission denied") from None
        if error.errno == errno.ENXIO:
            raise ValueError("not a regular file") from None
        raise ValueError(error.strerror or str(error)) from None

    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("not a regular file")
        if info.st_size > MAX_READ_BYTES:
            raise ValueError(f"exceeds max read size ({MAX_READ_BYTES} bytes)")
        data = handle.read(MAX_READ_BYTES + 1)
    if len(data) > MAX_READ_BYTES:
        raise ValueError(f"exceeds max read size ({MAX_READ_BYTES} bytes)")
    if b"\0" in data:
        raise ValueError("binary file (contains NUL bytes)")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n"), len(data)


def _should_descend(dir_parts, name):
    """True if directory `name` under `dir_parts` should be traversed."""
    if name in SKIP_DIRS:
        return False
    if not dir_parts:
        return not name.startswith(".") or name in CONFIG_DIRS
    # Check if we are already inside any config directory (.claude, .cursor, .windsurf, .github, .codex, .gemini).
    for idx, seg in enumerate(dir_parts):
        if seg in CONFIG_DIRS:
            tail = dir_parts[idx + 1:]
            if seg in (".claude", ".cursor", ".windsurf"):
                if not tail:
                    return name == "rules"
                return not name.startswith(".")
            if seg == ".github" and idx == 0:
                if not tail:
                    return name == "instructions"
                return not name.startswith(".")
            return False
    # Regular project subfolder: descend into non-hidden subdirs and subfolder config dirs.
    return not name.startswith(".") or name in SUBFOLDER_CONFIG_DIRS


def _discover_workspace(root_fd, root_real, selected_agents, max_dirs=DISCOVER_MAX_DIRS):
    """Walk pinned root_fd read-only without following symlinks; return (candidates, refused, truncated)."""
    candidates = []
    refused = []
    seen_dirs = 0
    truncated = False
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)

    def _walk(cur_fd, dir_parts, own_fd):
        nonlocal seen_dirs, truncated
        try:
            seen_dirs += 1
            if seen_dirs > max_dirs:
                truncated = True
                return
            try:
                with os.scandir(cur_fd) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError as error:
                rel = "/".join(dir_parts) if dir_parts else "."
                refused.append({"path": rel, "reason": f"unreadable directory ({error.strerror or error})"})
                return

            sub_dirs = []
            for entry in entries:
                name = entry.name
                rel_parts = [*dir_parts, name]
                rel = "/".join(rel_parts)

                # Check symlinks FIRST (catches both broken config-dir symlinks and instruction-file symlinks).
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    is_link = False
                if is_link:
                    cfg_agents = _watched_config_dir_agents(rel_parts)
                    if cfg_agents is not None:
                        if set(cfg_agents) & selected_agents:
                            refused.append({"path": rel, "reason": _symlink_reason_at(cur_fd, name, dir_parts, root_real)})
                        continue
                    classified = _classify_rel(rel)
                    if classified is not None:
                        file_agents = {a for a, _, _ in classified[3]}
                        if file_agents & selected_agents:
                            refused.append({"path": rel, "reason": _symlink_reason_at(cur_fd, name, dir_parts, root_real)})
                    continue

                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir:
                    if _should_descend(dir_parts, name):
                        # Skip descending into agent-specific config dirs excluded by --agent.
                        cfg_agents = _watched_config_dir_agents(rel_parts)
                        if cfg_agents is not None and not (set(cfg_agents) & selected_agents):
                            continue
                        sub_dirs.append((name, rel_parts))
                    continue

                classified = _classify_rel(rel)
                if classified is None:
                    continue
                file_agents = {a for a, _, _ in classified[3]}
                if not (file_agents & selected_agents):
                    continue
                candidates.append((rel, classified))

            for name, rel_parts in sub_dirs:
                if truncated:
                    break
                try:
                    child_fd = os.open(name, dir_flags, dir_fd=cur_fd)
                except OSError as error:
                    rel = "/".join(rel_parts)
                    if error.errno == errno.ELOOP:
                        cfg_agents = _watched_config_dir_agents(rel_parts)
                        if cfg_agents is None or (set(cfg_agents) & selected_agents):
                            refused.append({"path": rel, "reason": _symlink_reason_at(cur_fd, name, dir_parts, root_real)})
                    else:
                        refused.append({"path": rel, "reason": f"unreadable directory ({error.strerror or error})"})
                    continue
                _walk(child_fd, rel_parts, own_fd=True)
        finally:
            if own_fd:
                os.close(cur_fd)

    _walk(root_fd, [], own_fd=False)
    candidates.sort(key=lambda item: item[0])
    refused.sort(key=lambda item: (item["path"], item["reason"]))
    return candidates, refused, truncated


def _parse_frontmatter(scrubbed_text):
    """Parse minimal YAML frontmatter from already-scrubbed text; return (meta, body_start_line)."""
    lines = scrubbed_text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, 1
    end_idx = None
    for idx in range(1, min(len(lines), 80)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break
    if end_idx is None:
        return {}, 1
    meta = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = redact.scrub(key.strip())
        val = redact.scrub(val.strip().strip("\"'"))
        if val.lower() == "true":
            meta[key] = True
        elif val.lower() == "false":
            meta[key] = False
        else:
            meta[key] = val
    return meta, end_idx + 2


def _iter_prose_lines(scrubbed_text, start_line=1):
    """Yield (line_no, line, section_heading) outside YAML frontmatter and fenced code blocks."""
    lines = scrubbed_text.split("\n")
    fence = ""
    heading = ""
    for line_no in range(start_line, len(lines) + 1):
        raw = lines[line_no - 1]
        stripped = raw.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        marker = re.match(r"^(`{3,}|~{3,})", stripped)
        if marker:
            fence = marker.group(1)
            continue
        h_match = re.match(r"^#{1,6}\s+(.+?)\s*#*$", stripped)
        if h_match:
            heading = h_match.group(1).strip()
            continue
        if stripped:
            yield line_no, stripped, heading


def _clean_snippet(text, limit=120):
    safe = redact.scrub(" ".join(text.split()))
    return safe if len(safe) <= limit else safe[: limit - 3].rstrip() + "..."


def _extract_structured_directives(line, line_no, rel, scope, agents):
    """Extract structured (domain, value, polarity) directives from one scrubbed prose line."""
    directives = []
    seen = set()

    kv_match = _KV_RULE_RE.match(line)
    if kv_match:
        key_norm = " ".join(kv_match.group(1).lower().split())
        val_text = kv_match.group(2).strip()
        for domain, _, options in _DOMAINS:
            if ((key_norm == "package manager" and domain in ("package_manager_js", "package_manager_py"))
                    or (key_norm == "merge strategy" and domain == "merge_strategy")
                    or (key_norm == "test runner" and domain in ("test_runner_js", "test_runner_py"))
                    or (key_norm == "indentation" and domain == "indentation")
                    or (key_norm == "quotes" and domain == "quotes")):
                for opt_val, pattern in options:
                    if pattern.search(val_text):
                        polarity = "forbid" if _NEGATIVE_CUE.search(val_text) else "require"
                        sig = (domain, opt_val, polarity)
                        if sig not in seen:
                            seen.add(sig)
                            directives.append({
                                "domain": domain,
                                "value": opt_val,
                                "polarity": polarity,
                                "path": rel,
                                "scope": scope,
                                "line": line_no,
                                "cite": f"{rel}:{line_no}",
                                "agents": list(agents),
                                "text": _clean_snippet(line),
                            })

    clauses = [c.strip() for c in _CLAUSE_SPLIT.split(line) if c and c.strip()]
    for clause in clauses:
        has_neg = bool(_NEGATIVE_CUE.search(clause) or re.match(r"^(?:[-*+]\s+)?(?:not|no)\s+", clause, re.I))
        has_pos = bool(_POSITIVE_CUE.search(clause))
        if not has_neg and not has_pos:
            continue
        polarity = "forbid" if has_neg else "require"
        for domain, _, options in _DOMAINS:
            for opt_val, pattern in options:
                if pattern.search(clause):
                    sig = (domain, opt_val, polarity)
                    if sig not in seen:
                        seen.add(sig)
                        directives.append({
                            "domain": domain,
                            "value": opt_val,
                            "polarity": polarity,
                            "path": rel,
                            "scope": scope,
                            "line": line_no,
                            "cite": f"{rel}:{line_no}",
                            "agents": list(agents),
                            "text": _clean_snippet(line),
                        })
    return directives


def _normalize_action_phrase(raw):
    """Normalize an already-scrubbed imperative action phrase for generic always-vs-never matching."""
    scrubbed = redact.scrub(raw)
    cleaned = re.split(r"[.;!?]|,\s+(?:unless|except|because|since|when|if|instead)\b", scrubbed, maxsplit=1)[0]
    cleaned = cleaned.replace("`", "").strip(" *\"'.,;:-")
    words = [w.lower() for w in _WORD_RE.findall(cleaned)]
    filtered = [w for w in words if w not in ("the", "a", "an", "to", "your", "our", "any", "all")]
    if len(filtered) < 2:
        return None
    return redact.scrub(" ".join(filtered[:5]))


def _extract_generic_polarity(line, line_no, rel, scope, agents):
    """Extract generic 'always <action>' vs 'never <action>' directive from a scrubbed line."""
    for polarity, regex in (("forbid", _GENERIC_NEG_RE), ("require", _GENERIC_POS_RE)):
        match = regex.match(line)
        if not match:
            continue
        phrase = _normalize_action_phrase(match.group(1))
        if not phrase:
            continue
        return {
            "phrase": phrase,
            "polarity": polarity,
            "path": rel,
            "scope": scope,
            "line": line_no,
            "cite": f"{rel}:{line_no}",
            "agents": list(agents),
            "text": _clean_snippet(line),
        }
    return None


def _content_tokens(text):
    """Return normalized content words for fuzzy rule-coverage matching."""
    cleaned = re.sub(r"^(?:[-*+]\s+|\d+[.)]\s+)", "", text)
    cleaned = re.sub(r"\b(?:always|never|must(?:\s+not)?|do\s+not|don't|dont|rule|important)\b", " ", cleaned, flags=re.I)
    words = [w.lower().rstrip("s") if len(w) > 4 else w.lower() for w in _WORD_RE.findall(cleaned)]
    return frozenset(w for w in words if len(w) >= 3 and w not in _STOPWORDS)


def _extract_rules_and_directives(rel, scope, agents, raw_text):
    """Scrub text once (preserving line numbers) and extract frontmatter, directives, and rules."""
    scrubbed = redact.scrub(raw_text)
    meta, body_start = _parse_frontmatter(scrubbed)
    structured = []
    seen_structured = set()
    generic = []
    seen_generic = set()
    rules = []
    seen_rules = set()

    for line_no, line, heading in _iter_prose_lines(scrubbed, start_line=body_start):
        line_structured = _extract_structured_directives(line, line_no, rel, scope, agents)
        for item in line_structured:
            # Deduplicate identical directives within the same file to prevent quadratic blowup.
            dedup_key = (item["domain"], item["value"], item["polarity"])
            if dedup_key not in seen_structured:
                seen_structured.add(dedup_key)
                structured.append(item)

        gen = _extract_generic_polarity(line, line_no, rel, scope, agents)
        if gen is not None:
            gkey = (gen["phrase"], gen["polarity"])
            if gkey not in seen_generic:
                seen_generic.add(gkey)
                generic.append(gen)

        is_bullet = bool(re.match(r"^(?:[-*+]\s+|\d+[.)]\s+)", line))
        in_rule_section = bool(heading and _RULE_HEADING.search(heading))
        is_normative = bool(line_structured or gen or _NORMATIVE_LINE.search(line) or (is_bullet and in_rule_section))
        if is_normative and len(line) >= 10:
            if line.startswith("|") or re.fullmatch(r"[-*_ ]+", line):
                continue
            neg = bool(_NEGATIVE_CUE.search(line))
            tokens = _content_tokens(line)
            skeys = frozenset((d["domain"], d["value"], d["polarity"]) for d in line_structured)
            rkey = (skeys, neg, tokens)
            if rkey in seen_rules:
                continue
            seen_rules.add(rkey)
            extra_tokens = frozenset(t for t in tokens if t not in _DOMAIN_BOILERPLATE)
            rules.append({
                "path": rel,
                "line": line_no,
                "cite": f"{rel}:{line_no}",
                "scope": scope,
                "agents": list(agents),
                "text": _clean_snippet(line),
                "tokens": tokens,
                "extra_tokens": extra_tokens,
                "negated": neg,
                "structured_keys": skeys,
            })

    return meta, structured, generic, rules


def _scopes_overlap(scope_a, scope_b):
    """True if scope_a and scope_b apply to at least one common working directory."""
    return (
        scope_a == scope_b
        or scope_a == "."
        or scope_b == "."
        or scope_a.startswith(scope_b + "/")
        or scope_b.startswith(scope_a + "/")
    )


def _scope_applies(rule_scope, other_scope):
    """True if other_scope covers rule_scope (same folder, root, or ancestor folder)."""
    if other_scope == "." or other_scope == rule_scope:
        return True
    return rule_scope != "." and rule_scope.startswith(other_scope + "/")


def _ancestor_scopes(scope):
    """Return tuple of scopes from `scope` up to `.` (O(depth) for exact/structured lookups)."""
    if scope == ".":
        return (".",)
    parts = scope.split("/")
    return tuple("/".join(parts[:i]) for i in range(len(parts), 0, -1)) + (".",)


def _same_agent_winners(file_a, scope_a, file_b, scope_b, agent_records):
    """For agents loading both files on an overlapping scope, return {agent: winning_path}."""
    if file_a == file_b or not _scopes_overlap(scope_a, scope_b):
        return {}
    winners = {}
    for agent, rec in agent_records.items():
        ranks = {item["path"]: item["rank"] for item in rec["precedence"] if "shadowed_by" not in item}
        if file_a in ranks and file_b in ranks:
            winners[agent] = file_a if ranks[file_a] > ranks[file_b] else file_b
    return winners


def _detect_conflicts(structured, generic, agent_records, max_conflicts=MAX_CONFLICTS):
    """Detect structured domain conflicts and generic polarity conflicts (bounded, scope-aware)."""
    conflicts = []
    seen_pairs = set()
    truncated = False

    by_domain = defaultdict(list)
    for item in structured:
        by_domain[item["domain"]].append(item)

    domain_kinds = {name: mode for name, mode, _ in _DOMAINS}

    for domain in sorted(by_domain):
        if len(conflicts) >= max_conflicts:
            truncated = True
            break
        mode = domain_kinds[domain]
        items = by_domain[domain]
        for idx, left in enumerate(items):
            if len(conflicts) >= max_conflicts:
                truncated = True
                break
            for right in items[idx + 1:]:
                if left["path"] == right["path"] and left["line"] == right["line"]:
                    continue
                if not _scopes_overlap(left["scope"], right["scope"]):
                    continue
                conflict_kind = None
                if left["value"] == right["value"] and left["polarity"] != right["polarity"]:
                    conflict_kind = "opposing_polarity"
                elif (mode == "exclusive" and left["polarity"] == "require" and right["polarity"] == "require"
                      and left["value"] != right["value"]):
                    conflict_kind = "opposing_choice"
                if not conflict_kind:
                    continue
                pair_key = (domain, tuple(sorted(((left["path"], left["line"]), (right["path"], right["line"])))))
                if pair_key in seen_pairs:
                    continue
                if len(conflicts) >= max_conflicts:
                    truncated = True
                    break
                seen_pairs.add(pair_key)
                affected = sorted(set(left["agents"]) | set(right["agents"]), key=lambda a: AGENT_ORDER.index(a))
                winners = _same_agent_winners(left["path"], left["scope"], right["path"], right["scope"], agent_records)
                if conflict_kind == "opposing_choice":
                    summary = f"{left['value']} ({left['cite']}) vs {right['value']} ({right['cite']})"
                else:
                    summary = f"{left['polarity']} {left['value']} ({left['cite']}) vs {right['polarity']} {right['value']} ({right['cite']})"
                conflicts.append({
                    "domain": domain,
                    "kind": conflict_kind,
                    "summary": summary,
                    "cross_file": left["path"] != right["path"],
                    "agents_affected": affected,
                    "same_agent_winners": winners,
                    "entries": [
                        {k: left[k] for k in ("path", "line", "cite", "value", "polarity", "agents", "text")},
                        {k: right[k] for k in ("path", "line", "cite", "value", "polarity", "agents", "text")},
                    ],
                })

    structured_line_pairs = {pair[1] for pair in seen_pairs}
    by_phrase = defaultdict(lambda: {"require": [], "forbid": []})
    for item in generic:
        by_phrase[item["phrase"]][item["polarity"]].append(item)

    for phrase in sorted(by_phrase):
        if len(conflicts) >= max_conflicts:
            truncated = True
            break
        reqs = by_phrase[phrase]["require"]
        forbs = by_phrase[phrase]["forbid"]
        if not reqs or not forbs:
            continue
        for left in reqs:
            if len(conflicts) >= max_conflicts:
                truncated = True
                break
            for right in forbs:
                if left["path"] == right["path"] and left["line"] == right["line"]:
                    continue
                if not _scopes_overlap(left["scope"], right["scope"]):
                    continue
                line_pair = tuple(sorted(((left["path"], left["line"]), (right["path"], right["line"]))))
                if line_pair in structured_line_pairs:
                    continue
                pair_key = ("directive_polarity", line_pair)
                if pair_key in seen_pairs:
                    continue
                if len(conflicts) >= max_conflicts:
                    truncated = True
                    break
                seen_pairs.add(pair_key)
                affected = sorted(set(left["agents"]) | set(right["agents"]), key=lambda a: AGENT_ORDER.index(a))
                winners = _same_agent_winners(left["path"], left["scope"], right["path"], right["scope"], agent_records)
                conflicts.append({
                    "domain": "directive_polarity",
                    "kind": "opposing_polarity",
                    "summary": f"{left['polarity']} '{phrase}' ({left['cite']}) vs {right['polarity']} '{phrase}' ({right['cite']})",
                    "cross_file": left["path"] != right["path"],
                    "agents_affected": affected,
                    "same_agent_winners": winners,
                    "entries": [
                        {
                            "path": left["path"], "line": left["line"], "cite": left["cite"],
                            "value": phrase, "polarity": left["polarity"], "agents": left["agents"], "text": left["text"],
                        },
                        {
                            "path": right["path"], "line": right["line"], "cite": right["cite"],
                            "value": phrase, "polarity": right["polarity"], "agents": right["agents"], "text": right["text"],
                        },
                    ],
                })

    conflicts.sort(key=lambda c: (c["entries"][0]["path"], c["entries"][0]["line"], c["domain"]))
    return conflicts, truncated


def _text_rules_match(rule_a, rule_b):
    """True when two rules express the same textual constraint."""
    if rule_a["negated"] != rule_b["negated"]:
        return False
    ta, tb = rule_a["tokens"], rule_b["tokens"]
    if not ta or not tb:
        return False
    inter = len(ta & tb)
    if inter == 0:
        return False
    union = len(ta | tb)
    if inter / union >= 0.6:
        return True
    smaller = min(len(ta), len(tb))
    return smaller >= 3 and inter == smaller


def _detect_blind_spots(all_rules, selected_agents, active_agents, distinct_agent_sets, max_blind_spots=MAX_BLIND_SPOTS):
    """Report normative rules visible to some agents but missing from other agents' loaded files (bounded O(N))."""
    blind_spots = []
    truncated = False
    target_agents = [a for a in AGENT_ORDER if a in selected_agents]
    if not all_rules or len(target_agents) <= 1:
        return blind_spots, truncated

    # 1. Exact-match scope index: O(depth) lookup with zero sibling scanning.
    exact_scope_agents = defaultdict(set)
    # 2. Structured-key scope index: O(depth) coverage check without scanning sibling scopes.
    skey_scope_agents = defaultdict(set)
    skey_scope_agent_tokens = defaultdict(set)
    # 3. Rare-token inverted index for paraphrased fuzzy fallback.
    by_token = defaultdict(list)
    for idx, rule in enumerate(all_rules):
        rule_agents = [a for a in rule["agents"] if a in selected_agents]
        if not rule_agents:
            continue
        scope = rule["scope"]
        if rule["tokens"]:
            exact_scope_agents[(rule["negated"], rule["tokens"], rule["structured_keys"], scope)].update(rule_agents)
            for tok in rule["tokens"]:
                by_token[tok].append(idx)
        for skey in rule["structured_keys"]:
            skey_scope_agents[(skey, scope)].update(rule_agents)
            if rule["tokens"]:
                for a in rule_agents:
                    skey_scope_agent_tokens[(skey, scope, a, rule["negated"])].update(rule["tokens"])

    multi_configured = len(distinct_agent_sets) > 1
    required_agents = (active_agents & selected_agents) if multi_configured else set(target_agents)
    fuzzy_comparisons = 0

    for idx, rule in enumerate(all_rules):
        visible = set(a for a in rule["agents"] if a in selected_agents)
        if not visible:
            continue

        ancestors = _ancestor_scopes(rule["scope"])

        # Fast O(depth) exact normalized-token match across self + ancestor scopes (never scans siblings).
        if rule["tokens"]:
            for anc in ancestors:
                visible.update(exact_scope_agents.get((rule["negated"], rule["tokens"], rule["structured_keys"], anc), ()))

        # Only run structured/fuzzy peer lookup if any required agent is still uncovered.
        if not (required_agents <= visible):
            skeys = rule["structured_keys"]
            extra = rule["extra_tokens"]
            if skeys:
                for agent in required_agents - visible:
                    if all(any(agent in skey_scope_agents.get((skey, anc), ()) for anc in ancestors) for skey in skeys):
                        if len(extra) >= 2:
                            covered_extra = set()
                            for anc in ancestors:
                                for skey in skeys:
                                    covered_extra.update(
                                        extra & skey_scope_agent_tokens.get((skey, anc, agent, rule["negated"]), frozenset())
                                    )
                            if len(covered_extra) * 2 < len(extra):
                                continue
                        visible.add(agent)
            elif rule["tokens"] and fuzzy_comparisons < MAX_FUZZY_COMPARISONS:
                # Probe rarest tokens first (pigeonhole: Jaccard >= 0.6 requires sharing rare tokens).
                rare_tokens = sorted(
                    (tok for tok in rule["tokens"] if len(by_token[tok]) <= MAX_POSTING_LIST),
                    key=lambda t: (len(by_token[t]), t),
                )
                cand_indices = []
                seen_cands = {idx}
                for tok in rare_tokens[:4]:
                    for p in by_token[tok]:
                        if p not in seen_cands:
                            seen_cands.add(p)
                            cand_indices.append(p)
                            if len(cand_indices) >= MAX_FUZZY_CANDIDATES_PER_RULE:
                                break
                    if len(cand_indices) >= MAX_FUZZY_CANDIDATES_PER_RULE:
                        break
                for p in cand_indices:
                    if fuzzy_comparisons >= MAX_FUZZY_COMPARISONS:
                        break
                    peer = all_rules[p]
                    if peer["path"] == rule["path"] or not _scope_applies(rule["scope"], peer["scope"]):
                        continue
                    if set(peer["agents"]) <= visible:
                        continue
                    fuzzy_comparisons += 1
                    if _text_rules_match(rule, peer):
                        visible.update(a for a in peer["agents"] if a in selected_agents)
                        if required_agents <= visible:
                            break

        blind_all = [a for a in target_agents if a not in visible]
        blind_configured = [a for a in blind_all if a in active_agents]
        if not blind_all:
            continue
        if multi_configured and not blind_configured:
            continue
        if len(blind_spots) >= max_blind_spots:
            truncated = True
            break
        blind_spots.append({
            "path": rule["path"],
            "line": rule["line"],
            "cite": rule["cite"],
            "scope": rule["scope"],
            "text": rule["text"],
            "visible_to": sorted(visible, key=lambda a: AGENT_ORDER.index(a)),
            "blind_configured_agents": blind_configured,
            "blind_agents": blind_all,
        })

    blind_spots.sort(key=lambda b: (b["path"], b["line"]))
    return blind_spots, truncated


def _compute_agent_record(agent, entries):
    """Build ordered precedence, Codex per-directory shadowing, and worst-case effective single-scope token load."""
    ordered = sorted(entries, key=lambda item: (item["priority"], item["path"]))

    # Codex loads at most ONE instruction file per directory (highest priority wins per scope).
    shadowed = {}
    if agent == "codex":
        by_scope = defaultdict(list)
        for item in ordered:
            by_scope[item["scope"]].append(item)
        for scope_items in by_scope.values():
            if len(scope_items) > 1:
                winner_path = scope_items[-1]["path"]
                for older in scope_items[:-1]:
                    shadowed[older["path"]] = winner_path

    precedence = []
    for rank, item in enumerate(ordered, 1):
        rec = {
            "path": item["path"],
            "scope": item["scope"],
            "rank": rank,
            "role": item["role"],
            "is_override": item["is_override"],
            "tokens": item["tokens"],
        }
        if item["path"] in shadowed:
            rec["shadowed_by"] = shadowed[item["path"]]
        precedence.append(rec)

    active_entries = [item for item in precedence if "shadowed_by" not in item]
    root_entries = [item for item in active_entries if not item["is_override"]]
    overrides = [item["path"] for item in active_entries if item["is_override"]]
    winner = root_entries[-1]["path"] if root_entries else (active_entries[-1]["path"] if active_entries else None)
    root_tokens = sum(item["tokens"] for item in root_entries)
    total_tokens = sum(item["tokens"] for item in active_entries)

    # Worst-case effective token budget for any single working directory (root + ancestor chain to one leaf scope).
    entries_by_scope = defaultdict(list)
    for item in active_entries:
        entries_by_scope[item["scope"]].append(item)
    scopes = {"."} | set(entries_by_scope)
    effective_tokens = 0
    effective_scope = "."
    effective_files = []
    for target_scope in sorted(scopes):
        chain = []
        for anc in reversed(_ancestor_scopes(target_scope)):
            chain.extend(entries_by_scope.get(anc, ()))
        chain_tokens = sum(item["tokens"] for item in chain)
        if chain_tokens > effective_tokens or (chain_tokens == effective_tokens and not effective_files and chain):
            effective_tokens = chain_tokens
            effective_scope = target_scope
            effective_files = [item["path"] for item in chain]

    return {
        "name": AGENTS[agent],
        "file_count": len(precedence),
        "total_tokens": total_tokens,
        "root_tokens": root_tokens,
        "effective_tokens": effective_tokens,
        "effective_scope": effective_scope,
        "effective_files": effective_files,
        "winner": winner,
        "subfolder_overrides": overrides,
        "precedence": precedence,
    }


def _normalize_agents(raw_agents):
    if not raw_agents:
        return set(AGENT_ORDER)
    chosen = set()
    aliases = {
        "claude": "claude", "claude-code": "claude", "claudecode": "claude",
        "codex": "codex", "openai-codex": "codex",
        "cursor": "cursor",
        "windsurf": "windsurf",
        "copilot": "copilot", "github-copilot": "copilot",
        "gemini": "gemini", "gemini-cli": "gemini",
    }
    for item in raw_agents:
        for part in str(item).split(","):
            key = part.strip().lower()
            if not key:
                continue
            canon = aliases.get(key)
            if not canon:
                raise ValueError(f"unknown agent '{part.strip()}'; choose from: {', '.join(AGENT_ORDER)}")
            chosen.add(canon)
    return chosen or set(AGENT_ORDER)


def lint_workspace(
    workspace=".",
    *,
    max_file_tokens=DEFAULT_MAX_FILE_TOKENS,
    max_agent_tokens=DEFAULT_MAX_AGENT_TOKENS,
    agents=None,
    strict=False,
    max_dirs=DISCOVER_MAX_DIRS,
):
    """Inspect a project workspace read-only and return a structured multi-agent instruction report."""
    if max_file_tokens <= 0:
        raise ValueError("--max-tokens must be a positive integer")
    if max_agent_tokens <= 0:
        raise ValueError("--max-agent-tokens must be a positive integer")
    selected_agents = _normalize_agents(agents)

    root_fd, root_real = _open_pinned_root(workspace)
    try:
        candidates, refused, truncated = _discover_workspace(root_fd, root_real, selected_agents, max_dirs=max_dirs)

        files = []
        agent_buckets = {agent: [] for agent in AGENT_ORDER}
        all_structured = []
        all_generic = []
        all_rules = []
        bloat = []

        for rel, (scope, kind, is_override, bindings) in candidates:
            active_bindings = [(a, prio, role) for a, prio, role in bindings if a in selected_agents]
            if not active_bindings:
                continue
            try:
                text, nbytes = _open_regular_under_fd(root_fd, rel)
            except ValueError as error:
                refused.append({"path": rel, "reason": str(error)})
                if "exceeds max read size" in str(error):
                    bloat.append({
                        "kind": "file_oversized",
                        "path": rel,
                        "cite": f"{rel}:1",
                        "tokens": MAX_READ_BYTES // 4,
                        "limit": max_file_tokens,
                        "message": f"{rel} exceeds max read size ({MAX_READ_BYTES:,} bytes; limit {max_file_tokens:,} tokens)",
                    })
                continue

            file_agents = [agent for agent, _, _ in active_bindings]
            lines = len(text.split("\n")) if text else 0
            tokens = estimate_tokens(text)
            meta, structured, generic, rules = _extract_rules_and_directives(rel, scope, file_agents, text)
            all_structured.extend(structured)
            all_generic.extend(generic)
            all_rules.extend(rules)

            files.append({
                "path": rel,
                "scope": scope,
                "kind": kind,
                "is_override": is_override,
                "lines": lines,
                "bytes": nbytes,
                "tokens": tokens,
                "agents": file_agents,
                "frontmatter": meta,
                "rule_count": len(rules),
            })

            if tokens > max_file_tokens:
                bloat.append({
                    "kind": "file_oversized",
                    "path": rel,
                    "cite": f"{rel}:1",
                    "tokens": tokens,
                    "limit": max_file_tokens,
                    "message": f"{rel} has ~{tokens:,} tokens (limit {max_file_tokens:,})",
                })

            for agent, priority, role in active_bindings:
                agent_buckets[agent].append({
                    "path": rel,
                    "scope": scope,
                    "priority": priority,
                    "role": role,
                    "is_override": is_override,
                    "tokens": tokens,
                    "lines": lines,
                })
    finally:
        os.close(root_fd)

    agent_records = {}
    for agent in AGENT_ORDER:
        if agent not in selected_agents:
            continue
        rec = _compute_agent_record(agent, agent_buckets[agent])
        agent_records[agent] = rec
        if rec["effective_tokens"] > max_agent_tokens:
            bloat.append({
                "kind": "agent_budget_exceeded",
                "agent": agent,
                "path": rec["winner"] or (rec["effective_files"][0] if rec["effective_files"] else "."),
                "cite": f"{rec['winner']}:1" if rec["winner"] else ".",
                "tokens": rec["effective_tokens"],
                "limit": max_agent_tokens,
                "scope": rec["effective_scope"],
                "files": list(rec["effective_files"]),
                "message": (
                    f"{AGENTS[agent]} loads ~{rec['effective_tokens']:,} effective tokens "
                    f"at scope '{rec['effective_scope']}' across {len(rec['effective_files'])} file(s) "
                    f"(limit {max_agent_tokens:,})"
                ),
            })

    # Drop shadowed agent bindings (e.g. Codex AGENTS.md shadowed by AGENTS.override.md in the same dir)
    # from conflict and blind-spot analysis so shadowed files never trigger false conflicts or blind spots.
    effective_file_agents = defaultdict(list)
    for agent, rec in agent_records.items():
        for item in rec["precedence"]:
            if "shadowed_by" not in item:
                effective_file_agents[item["path"]].append(agent)

    def _apply_effective_agents(items):
        kept = []
        for item in items:
            active_for_file = effective_file_agents.get(item["path"])
            if not active_for_file:
                continue
            item["agents"] = list(active_for_file)
            kept.append(item)
        return kept

    all_structured = _apply_effective_agents(all_structured)
    all_generic = _apply_effective_agents(all_generic)
    all_rules = _apply_effective_agents(all_rules)

    active_agents = {a for a, rec in agent_records.items() if rec["file_count"] > 0}
    conflicts, conflicts_truncated = _detect_conflicts(all_structured, all_generic, agent_records)
    distinct_agent_sets = {frozenset(effective_file_agents.get(f["path"], ())) for f in files if effective_file_agents.get(f["path"])}
    blind_spots, blind_spots_truncated = _detect_blind_spots(all_rules, selected_agents, active_agents, distinct_agent_sets)
    refused.sort(key=lambda item: (item["path"], item["reason"]))

    has_strict_issues = bool(conflicts or bloat or refused or truncated)
    return {
        "ok": not has_strict_issues,
        "strict": bool(strict),
        "workspace": root_real,
        "thresholds": {
            "max_file_tokens": max_file_tokens,
            "max_agent_tokens": max_agent_tokens,
        },
        "files": files,
        "agents": agent_records,
        "conflicts": conflicts,
        "conflicts_truncated": conflicts_truncated,
        "bloat": bloat,
        "blind_spots": blind_spots,
        "blind_spots_truncated": blind_spots_truncated,
        "refused": refused,
        "truncated": truncated,
        "summary": {
            "files": len(files),
            "active_agents": [a for a in AGENT_ORDER if a in active_agents],
            "unconfigured_agents": [a for a in AGENT_ORDER if a in selected_agents and a not in active_agents],
            "total_tokens": sum(f["tokens"] for f in files),
            "conflicts": len(conflicts),
            "bloat": len(bloat),
            "blind_spots": len(blind_spots),
            "refused": len(refused),
        },
    }


def _format_table(headers, rows, right_align=()):
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(str(cell)))
    lines = []

    def _fmt(vals):
        parts = []
        for idx, val in enumerate(vals):
            text = str(val)
            parts.append(text.rjust(widths[idx]) if idx in right_align else text.ljust(widths[idx]))
        return "  ".join(parts).rstrip()

    lines.append(_fmt(headers))
    lines.append("  ".join("-" * w for w in widths))
    for row in rows:
        lines.append(_fmt(row))
    return lines


def render_text(report):
    """Render a clean, scannable terminal table and findings summary."""
    out = []
    summary = report["summary"]
    out.append(
        f"ColdMemory rules: {report['workspace']} "
        f"({summary['files']} file(s), ~{summary['total_tokens']:,} est. tokens)"
    )
    out.append("")
    out.append("Agent Coverage & Precedence (lowest -> highest wins):")
    agent_rows = []
    for _agent, rec in report["agents"].items():
        if rec["winner"] is None:
            wins = "(none)"
        elif rec["subfolder_overrides"]:
            shown = ", ".join(rec["subfolder_overrides"][:2])
            more = f" (+{len(rec['subfolder_overrides']) - 2} more)" if len(rec["subfolder_overrides"]) > 2 else ""
            wins = f"{rec['winner']}  [overrides: {shown}{more}]"
        else:
            wins = rec["winner"]
        agent_rows.append((rec["name"], str(rec["file_count"]), f"{rec['effective_tokens']:,}", wins))
    out.extend(_format_table(("Agent", "Files", "Max Tok", "Wins (highest precedence)"), agent_rows, right_align=(1, 2)))

    if report["files"]:
        out.append("")
        out.append("Instruction Files:")
        file_rows = []
        for item in report["files"]:
            tags = []
            for a in item["agents"]:
                suffix = ""
                if item["is_override"]:
                    suffix = " (override)"
                elif item["frontmatter"].get("alwaysApply") is True:
                    suffix = " (always)"
                elif item["frontmatter"].get("globs"):
                    suffix = f" (globs:{redact.scrub(str(item['frontmatter']['globs']))})"
                tags.append(f"{a}{suffix}")
            file_rows.append((
                f"{item['path']}:1",
                item["scope"],
                str(item["lines"]),
                f"{item['tokens']:,}",
                ", ".join(tags),
            ))
        out.extend(_format_table(("File", "Scope", "Lines", "Est. Tok", "Loaded By"), file_rows, right_align=(2, 3)))

    if report["conflicts"]:
        out.append("")
        extra_note = " (truncated)" if report.get("conflicts_truncated") else ""
        out.append(f"Conflicts ({len(report['conflicts'])}{extra_note}):")
        for item in report["conflicts"]:
            win_note = ""
            if item["same_agent_winners"]:
                pairs = ", ".join(f"{a}->{p}" for a, p in item["same_agent_winners"].items())
                win_note = f" [wins: {pairs}]"
            out.append(f"  [{item['domain']}] {item['summary']}{win_note}")
            for entry in item["entries"]:
                out.append(f"    {entry['cite']}: {entry['text']}")

    if report["bloat"]:
        out.append("")
        out.append(f"Bloat Warnings ({len(report['bloat'])}):")
        for item in report["bloat"]:
            out.append(f"  [{item['kind']}] {item['cite']}: {item['message']}")

    if report["blind_spots"]:
        out.append("")
        extra_note = " (truncated)" if report.get("blind_spots_truncated") else ""
        out.append(f"Blind Spots ({len(report['blind_spots'])}{extra_note}):")
        for item in report["blind_spots"]:
            blind_list = item["blind_configured_agents"] or item["blind_agents"]
            out.append(
                f"  {item['cite']} (visible: {', '.join(item['visible_to'])} | "
                f"blind: {', '.join(blind_list)}): {item['text']}"
            )

    if report["refused"]:
        out.append("")
        out.append(f"Refused / Skipped ({len(report['refused'])}):")
        for item in report["refused"]:
            out.append(f"  {item['path']}: {item['reason']}")

    if report["truncated"]:
        out.append("")
        out.append(f"Warning: directory walk truncated after {DISCOVER_MAX_DIRS:,} directories.")

    out.append("")
    out.append(
        f"Summary: {summary['files']} file(s), {summary['conflicts']} conflict(s), "
        f"{summary['bloat']} bloat warning(s), {summary['blind_spots']} blind spot(s), "
        f"{summary['refused']} refused"
    )
    return "\n".join(out)


def run(args, *, stdout=None):
    out = sys.stdout if stdout is None else stdout
    try:
        report = lint_workspace(
            args.path,
            max_file_tokens=args.max_tokens,
            max_agent_tokens=args.max_agent_tokens,
            agents=args.agent,
            strict=args.strict,
        )
    except (OSError, ValueError) as error:
        if not args.json:
            raise
        print(json.dumps({"ok": False, "strict": bool(args.strict), "error": str(error)}, indent=2), file=out)
        return 1
    if args.json:
        print(json.dumps(report, indent=2), file=out)
    else:
        print(render_text(report), file=out)
    if args.strict and not report["ok"]:
        return 1
    return 0


def register(commands):
    sub = commands.add_parser(
        "rules",
        help="lint multi-agent instruction files (CLAUDE.md, AGENTS.md, Cursor, Windsurf, Copilot, Gemini) for precedence, blind spots, bloat, and conflicts",
    )
    sub.set_defaults(run=run)
    sub.add_argument("path", nargs="?", default=".", help="project workspace directory to inspect (default: .)")
    sub.add_argument("--json", action="store_true", help="print one JSON report instead of the terminal table")
    sub.add_argument(
        "--strict",
        action="store_true",
        help="exit non-zero on conflicts, oversized files/budgets, or refused/broken symlinks",
    )
    sub.add_argument(
        "--max-tokens",
        type=int,
        default=DEFAULT_MAX_FILE_TOKENS,
        metavar="N",
        help=f"per-file estimated token warning threshold (default: {DEFAULT_MAX_FILE_TOKENS})",
    )
    sub.add_argument(
        "--max-agent-tokens",
        type=int,
        default=DEFAULT_MAX_AGENT_TOKENS,
        metavar="N",
        help=f"per-agent effective single-scope token warning threshold (default: {DEFAULT_MAX_AGENT_TOKENS})",
    )
    sub.add_argument(
        "--agent",
        action="append",
        metavar="NAME",
        help=f"limit report to specific agent(s) (repeatable): {', '.join(AGENT_ORDER)}",
    )
    return sub
