"""One command that wires ColdMemory into every installed AI coding tool and proves it with a live quote."""

import argparse
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import time

from . import cartridge_spec as spec
from . import active_store, ingest, init_cmd

TOOLS = {
    "claude": "Claude Code",
    "cursor": "Cursor",
    "codex": "Codex",
    "windsurf": "Windsurf",
    "t3code": "T3 Code",
    "hermes": "Hermes",
    "openbot": "OpenBot",
    "grokbot": "GrokBot",
    "orca": "Orca",
}
WELCOME_ID = "welcome"
WELCOME_NOTE = """# Welcome to ColdMemory

ColdMemory answers from your own notes and quotes the exact file and line.

## Rules

- This starter note proves the connection works. Index your real notes with: coldmemory connect --notes /path/to/notes --apply
"""


def _selected(names, home, env, which, *, preset=None):
    detected = [c for c in init_cmd.detect_clients(home=home, env=env, which=which) if c in TOOLS]
    if not names:
        if preset == "openbot":
            return detected, ["openbot"]
        return detected, detected
    chosen = []
    for raw in names:
        parts = raw.split(",") if "," in raw else [raw]
        for name in parts:
            try:
                client = init_cmd._normalize_client(name)
            except ValueError as error:
                raise ValueError(f"connect does not wire '{name}'; choose from: {', '.join(TOOLS)}") from error
            if client not in TOOLS:
                raise ValueError(f"connect does not wire '{name}'; choose from: {', '.join(TOOLS)}")
            if client not in chosen:
                chosen.append(client)
    if preset == "openbot" and "openbot" not in chosen:
        chosen.append("openbot")
    return detected, chosen


def _private_bundles(store):
    if not store.exists():
        return [], 0
    return spec.list_bundles(store, ["private"])


def _store_plan(store, notes):
    if notes:
        return f"will index {notes}"
    bundles, broken = _private_bundles(store)
    if bundles:
        return f"{len(bundles)} indexed note set(s) ready"
    if broken:
        raise ValueError(f"{store} holds note sets that fail their checks; run: coldmemory doctor --store "
                         f"{shlex.quote(str(store))}")
    return f"will add a starter note at {store / WELCOME_ID / 'welcome.md'}"


def _write_welcome(store):
    init_cmd._ensure_private_store(store)
    folder = store / WELCOME_ID
    folder.mkdir(mode=0o700, exist_ok=True)
    note = folder / "welcome.md"
    try:
        fd = os.open(note, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return folder
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(WELCOME_NOTE)
    return folder


def _ensure_store(store, notes, home, env, python, which):
    if notes:
        vault, ident, force = notes, None, False
    elif _private_bundles(store)[0]:
        return
    else:
        vault, ident, force = str(_write_welcome(store)), WELCOME_ID, True
    log = io.StringIO()
    args = argparse.Namespace(vault=[vault], store=str(store), id=ident, force=force, clients="none",
                              apply=False, dry_run=False, query=None)
    if init_cmd.run(args, home=home, env=env, python=python, which=which, stdout=log, stderr=log):
        raise ValueError(f"could not index the notes: {log.getvalue().strip()}")


def _rename_backup(item):
    """Give init's backup the connect name and owner-only mode; never replaces an existing file."""
    old = item["backup"]
    try:
        os.chmod(old, 0o600)
    except OSError:
        return old
    base = f"{item['path'].name}.coldmemory-backup-{time.strftime('%Y%m%d-%H%M%S')}"
    for suffix in ("", *(f"-{n}" for n in range(1, 100))):
        new = old.with_name(base + suffix)
        try:
            os.link(old, new)
        except FileExistsError:
            continue
        except OSError:
            return old
        try:
            old.unlink()
        except OSError:
            return new
        return new
    return old


def _live_check(store):
    """Ask the wired store one question through the disk engine; returns the quote, its file:line and latency."""
    started = time.perf_counter()
    result = {"ok": False, "query": None, "citation": None, "quote": None}
    for bundle in _private_bundles(store)[0]:
        corpus = ingest.Corpus(bundle.sources)
        corpus.refresh()
        query, lines, ok = init_cmd._verify_candidate(bundle, corpus)
        if not ok:
            continue
        base = next((ln[len("Paths are relative to "):].strip() for ln in lines
                     if ln.startswith("Paths are relative to ")), "")
        at = next(i for i, ln in enumerate(lines) if init_cmd._ARCHIVE_CITE.match(ln))
        cited = lines[at][2:].rsplit(" [current]", 1)[0]
        quote = lines[at + 1].strip() if at + 1 < len(lines) else ""
        result = {"ok": True, "query": query, "citation": os.path.join(base, cited), "quote": quote}
        break
    result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _tool_rows(reports, detected):
    rows = []
    for report in reports:
        files = [{"path": str(f["path"]), "status": f["status"], "backup": str(f["backup"]) if f["backup"] else None}
                 for f in report["files"]]
        statuses = {f["status"] for f in files}
        if not files or statuses == {"source plugin files not found"}:
            status = "manual"
        elif statuses <= {"unchanged"}:
            status = "already wired"
        elif any(s.startswith("would ") for s in statuses):
            status = "will wire"
        else:
            status = "wired"
        rows.append({"client": report["client"], "name": TOOLS[report["client"]],
                     "detected": report["client"] in detected, "status": status, "summary": report["summary"],
                     "files": files, "manual_steps": list(report["notes"])})
    return rows


def _apply_command(cli, args):
    parts = [cli, "connect"]
    if args.store:
        parts.append(f"--store {shlex.quote(str(args.store))}")
    if args.notes:
        parts.append(f"--notes {shlex.quote(str(args.notes))}")
    if getattr(args, "preset", None):
        parts.append(f"--preset {shlex.quote(str(args.preset))}")
    parts += [f"--client {shlex.quote(name)}" for name in args.client or []]
    return " ".join([*parts, "--apply"])


def _print_text(result, out):
    applied = result["applied"]
    print("ColdMemory connect" + ("" if applied else ": preview only, nothing was written"), file=out)
    print(f"  Store: {result['store']} ({result['store_status']})", file=out)
    print(file=out)
    print("T3 Code / Antigravity (manual stdio setup):", file=out)
    print(f"  coldmemory mcp --store {shlex.quote(result['store'])} --tools memory_ask,memory_locate,memory_brief",
          file=out)
    if not result["tools"]:
        print("No supported AI coding tools were found on this machine.", file=out)
        print(f"  Pick one yourself: --client {' | '.join(TOOLS)}", file=out)
    for tool in result["tools"]:
        seen = "" if (tool["detected"] or tool["status"] == "manual") else " (not detected, wired because you asked)"
        print(f"[{tool['name']}] {tool['status']}{seen}", file=out)
        print(f"  {tool['summary']}", file=out)
        for item in tool["files"]:
            print(f"  {item['status']}: {item['path']}", file=out)
            if item["backup"]:
                print(f"    backup: {item['backup']}", file=out)
                print(f"    undo:   cp -p {shlex.quote(item['backup'])} {shlex.quote(item['path'])}", file=out)
        for step in tool["manual_steps"]:
            print(f"  {step}", file=out)
    check = result["verification"]
    if applied and check is None:
        return
    print(file=out)
    if not applied:
        print(f"Apply it: {result['apply_command']}", file=out)
    elif check["ok"]:
        print(f"Live check passed in {check['latency_ms']} ms (asked: {check['query']!r})", file=out)
        print(f"  {check['citation']}", file=out)
        print(f"  {check['quote']}", file=out)
        print("Restart your AI coding tools so they load ColdMemory.", file=out)
    else:
        print(f"Live check FAILED: {check.get('error') or 'the store returned no verified quote'}. "
              "Your tools are wired; the backups above still undo it.", file=out)


def _connect(args, home, env, python, which):
    store = (Path(args.store).expanduser().absolute() if args.store
             else init_cmd.default_store(home=home, env=env))
    notes = str(Path(args.notes).expanduser()) if args.notes else None
    preset = getattr(args, "preset", None)
    if preset is not None and preset != "openbot":
        raise ValueError(f"unknown preset '{preset}'; choose from: openbot")
    detected, clients = _selected(args.client, home, env, which, preset=preset)
    store_status = _store_plan(store, notes)
    plan, reports = init_cmd._preflight_clients(clients, store, init_cmd._package_root(), home=home, env=env,
                                                python=python, openbot_preset=(preset == "openbot"))
    result = {
        "ok": True, "applied": bool(args.apply), "store": str(store), "store_status": store_status,
        "detected": detected, "wired": [], "backups": [], "verification": None,
        "apply_command": _apply_command(init_cmd._cli_invocation(python=python, env=env, which=which), args),
    }
    if args.apply and clients:
        _ensure_store(store, notes, home, env, python, which)
        result["store_status"] = f"{len(_private_bundles(store)[0])} indexed note set(s) ready"
        reports = init_cmd._apply_preflighted_clients(plan)
        active_store.save(store, home, env)
        for report in reports:
            for item in report["files"]:
                if item["backup"]:
                    item["backup"] = _rename_backup(item)
                    result["backups"].append(str(item["backup"]))
        try:
            result["verification"] = _live_check(store)
        except (OSError, ValueError) as error:
            result["verification"] = {"ok": False, "query": None, "citation": None, "quote": None,
                                      "latency_ms": None, "error": str(error)}
        result["ok"] = result["verification"]["ok"]
    elif args.apply:
        result["ok"] = False
    result["tools"] = _tool_rows(reports, detected)
    result["wired"] = [t["client"] for t in result["tools"] if t["status"] in ("wired", "already wired")]
    return result


def run(args, *, home=None, env=None, python=sys.executable, which=shutil.which, stdout=None):
    out = sys.stdout if stdout is None else stdout
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    try:
        result = _connect(args, home, env, python, which)
    except (OSError, ValueError) as error:
        if not args.json:
            raise
        result = {"ok": False, "applied": False, "error": str(error)}
    if args.json:
        print(json.dumps(result, indent=2), file=out)
    else:
        _print_text(result, out)
    return 0 if result["ok"] else 1


def register(commands):
    sub = commands.add_parser(
        "connect",
        help="wire ColdMemory into every installed AI coding tool and prove it with a live quote (preview by default)",
    )
    sub.set_defaults(run=run)
    sub.add_argument("--apply", action="store_true",
                     help="write the tool configs (each existing file is backed up first) and run the live check")
    sub.add_argument("--client", "--clients", dest="client", action="append", metavar="NAME",
                     help=f"wire only this tool (repeatable): {', '.join(TOOLS)}")
    sub.add_argument("--store", help="store folder, saved as the active store (default: the active store)")
    sub.add_argument("--notes", metavar="DIR", help="index this notes folder into the store before wiring")
    sub.add_argument("--preset", choices=("openbot",),
                     help="preset mode (openbot: emit OpenBot Desktop MCP fields with --preset openbot auto-save)")
    sub.add_argument("--json", action="store_true", help="print one JSON object instead of text")
    return sub
