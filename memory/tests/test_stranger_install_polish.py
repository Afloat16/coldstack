"""A first install on a clean machine: every rough edge a new owner can hit ends in one plain message that names the
fix, and big notes cost work in proportion to their size."""

import errno
import json
import os
import signal
import subprocess
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from coldmemory import disk_index, hops, hybrid, ingest, plain_error, verifier
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

ROOT = Path(__file__).resolve().parent.parent
CHAT = {"type": "user", "sessionId": "claude-sess-1", "cwd": "/work/repo", "timestamp": "2026-12-16T10:00:00Z",
        "message": {"role": "user", "content": "We decided to use pnpm, never npm, in this repo."}}


@pytest.fixture
def room(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COLDMEMORY", "COLD_", "XDG_"))}
    env.update(HOME=str(home), XDG_DATA_HOME=str(home / ".local/share"), XDG_CONFIG_HOME=str(home / ".config"),
               PYTHONPATH=str(ROOT))
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "deploy.md").write_text("# Deploys\n\nDeploys run on Fridays at 3pm.\n", encoding="utf-8")

    def run(*argv, **extra_env):
        done = subprocess.run([sys.executable, "-m", "coldmemory", *map(str, argv)], cwd=tmp_path,
                              env={**env, **extra_env}, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=120)
        assert "Traceback" not in done.stdout + done.stderr, done.stderr
        return done.returncode, done.stdout, done.stderr

    def index():
        code, out, err = run("init", notes, "--clients", "none")
        assert code == 0, out + err

    return SimpleNamespace(path=tmp_path, notes=notes, store=home / ".local/share/coldmemory", run=run, index=index)


def test_decisions_on_a_fresh_machine_say_how_to_record_one(room):
    code, out, err = room.run("decisions")
    assert code == 0 and out == ""
    assert 'no decisions in force; record one with: coldmemory decide KEY "TEXT"' in err
    assert not room.store.exists()
    code, _, err = room.run("decide", "deploy-day", "Deploys run on Fridays")
    assert code == 0, err
    code, out, _ = room.run("decisions")
    assert code == 0 and "deploy-day" in out and "Deploys run on Fridays" in out


def test_forgetting_a_key_that_is_not_there_says_so(room):
    room.run("decide", "deploy-day", "Deploys run on Fridays")
    code, _, err = room.run("forget", "--store", room.store, "deploy-dya")
    assert code == 1 and "no decision named 'deploy-dya' is in force" in err
    assert "see them with: coldmemory decisions --store" in err
    code, out, _ = room.run("decisions")
    assert "deploy-day" in out


@pytest.mark.parametrize("argv, said", [
    (("decide", "k", "words", "--valid-from", "yesterday"), "--valid-from 'yesterday' is not an ISO-8601 time"),
    (("decide", "k", "words", "--valid-until", "2026-13-01T00:00:00Z"), "--valid-until '2026-13-01T00:00:00Z' is not"),
    (("decisions", "--as-of", "tomorrow"), "--as-of 'tomorrow' is not an ISO-8601 time"),
    (("decide", "k", "words", "--source", "a.md:1", "--expires", "2026-02-30"),
     "--expires '2026-02-30' is not a real date as YYYY-MM-DD, such as 2026-11-15"),
])
def test_a_bad_time_names_the_flag_and_shows_an_example(room, argv, said):
    code, _, err = room.run(*argv)
    assert code == 1 and said in err and "2026-11-15" in err


def test_ledger_help_uses_the_real_command_names(room):
    code, out, _ = room.run("--help")
    assert code == 0 and "decision ledger: coldmemory decide --help" in out and "coldmemory.ledger" not in out
    code, out, _ = room.run("decisions", "--help")
    assert code == 0 and out.startswith("usage: coldmemory decisions")


def loosen(store):
    for path in (store, *store.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)


def test_a_store_copied_with_open_permissions_names_the_one_command_that_fixes_it(room):
    room.index()
    room.run("decide", "deploy-day", "Deploys run on Fridays")
    loosen(room.store)
    fix = f"chmod -R u=rwX,go= {room.store}"
    for argv in (("status",), ("ask", "deploys"), ("mcp",)):
        code, _, err = room.run(*argv)
        assert code in (1, 2) and "is not private to you" in err and fix in err and "trust-key" not in err, argv
    code, out, _ = room.run("doctor")
    assert code == 1 and fix in out
    code, _, err = room.run("decisions")
    assert code == 1 and fix in err and "no decisions in force" not in err
    subprocess.run(["chmod", "-R", "u=rwX,go=", str(room.store)], check=True)
    code, out, err = room.run("ask", "deploys")
    assert code == 0 and "deploy.md:3" in out, err


@pytest.mark.parametrize("damaged", ["memory.json", "graph.json", "current.json"])
def test_a_damaged_bundle_names_the_rebuild_command_and_that_command_works(room, damaged):
    room.index()
    home = room.store / "notes"
    for path in [home / damaged] if damaged == "current.json" else home.glob(f"*/{damaged}"):
        path.write_text("garbage", encoding="utf-8")
    detail = "a file in it cannot be read" if damaged == "current.json" else f"{damaged} does not match SHA256SUMS"
    command = "Rebuild it from your notes: coldmemory init /path/to/notes --id notes --force"
    for argv in (("ask", "deploys"), ("status",), ("mcp",)):
        code, _, err = room.run(*argv)
        assert code in (1, 2) and f"is damaged ({detail})" in err and command in err and "trust-key" not in err, argv
    code, out, _ = room.run("doctor")
    assert code == 1 and command in out
    code, out, err = room.run("init", room.notes, "--clients", "none", "--id", "notes", "--force")
    assert code == 0, out + err
    code, out, err = room.run("ask", "deploys")
    assert code == 0 and "deploy.md:3" in out, err


def test_rebuilding_a_damaged_bundle_built_in_the_same_second_replaces_it(room):
    frozen = room.path / "frozen-time"
    frozen.mkdir()
    (frozen / "sitecustomize.py").write_text("import time\ntime.time = lambda: 2000000000\n", encoding="utf-8")
    env = {"PYTHONPATH": f"{frozen}:{ROOT}"}
    code, out, err = room.run("init", room.notes, "--clients", "none", **env)
    assert code == 0, out + err
    for path in (room.store / "notes").glob("*/graph.json"):
        path.write_text("garbage", encoding="utf-8")
    code, out, err = room.run("init", room.notes, "--clients", "none", "--id", "notes", "--force", **env)
    assert code == 0, out + err
    code, out, err = room.run("ask", "deploys")
    assert code == 0 and "deploy.md:3" in out, err


def vault(room, name, files):
    root = room.path / name
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def test_merging_a_plain_notes_folder_says_it_is_not_a_vault(room):
    a = vault(room, "vault ü", {"notes/a.md": "# A\n\nA note.\n"})
    code, out, err = room.run("merge-vaults", a, room.notes, "--out", room.path / "merged")
    assert code == 2 and out == ""
    assert f"{room.notes} is not a vault: it has no notes/ or _ledger/ folder" in err
    assert f"move its Markdown notes into {room.notes / 'notes'} first" in err
    assert not (room.path / "merged").exists()
    b = vault(room, "vault b", {"notes/b ü.md": "# B\n\nThe blue door opens at noon.\n"})
    code, out, err = room.run("merge-vaults", a, b, "--out", room.path / "merged ü")
    assert code == 0 and "2 added" in out, err


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into read-only folders")
def test_merging_into_a_read_only_folder_reads_plainly(room):
    a = vault(room, "a", {"notes/a.md": "# A\n\nA note.\n"})
    b = vault(room, "b", {"notes/b.md": "# B\n\nB note.\n"})
    locked = room.path / "locked"
    locked.mkdir(mode=0o555)
    try:
        code, _, err = room.run("merge-vaults", a, b, "--out", locked / "merged")
    finally:
        locked.chmod(0o755)
    assert code == 2 and f"permission denied for {locked}/" in err and "[Errno" not in err


def test_distill_session_errors_read_plainly_and_a_tiny_budget_writes_nothing(room):
    transcript = room.path / "session ü.jsonl"
    transcript.write_text(json.dumps(CHAT) + "\n", encoding="utf-8")
    days = room.path / "days"
    code, _, err = room.run("distill-session", transcript, "--out", days, "--max-tokens", "0")
    assert code == 1 and "--max-tokens 0 leaves no room for any line of the entry" in err and not days.exists()
    code, _, err = room.run("distill-session", room.path / "missing.jsonl")
    assert code == 1 and "missing.jsonl does not exist; check the path" in err
    (room.path / "afile").write_text("hi\n", encoding="utf-8")
    code, _, err = room.run("distill-session", transcript, "--out", room.path / "afile")
    assert code == 1 and "afile already exists and is in the way" in err and "[Errno" not in err
    code, out, err = room.run("distill-session", transcript, "--out", days)
    assert code == 0 and "Decided: We decided to use pnpm" in out, err


def test_a_snapshot_aimed_at_a_folder_asks_for_a_file_name(room):
    room.index()
    folder = room.path / "backups"
    folder.mkdir()
    code, _, err = room.run("snapshot", "create", "--out", folder)
    assert code == 1 and f"--out {folder} is a folder; give a file name, for example {folder}/backup.cmbackup" in err
    assert list(folder.iterdir()) == [] and ".tmp" not in err


def test_init_says_which_files_it_skipped(room):
    (room.path / "outside.md").write_text("# Outside\n\nOutside the notes.\n", encoding="utf-8")
    (room.notes / "link.md").symlink_to(room.path / "outside.md")
    code, out, err = room.run("init", room.notes, "--clients", "none")
    assert code == 0 and "Skipped: 1 symlinks are not followed (not indexed)" in out, err


@pytest.mark.skipif(hybrid.available(), reason="the optional hybrid packages are installed")
def test_doctor_warns_when_the_hybrid_model_is_set_but_its_packages_are_missing(room):
    room.index()
    _, out, _ = room.run("doctor", COLDMEMORY_HYBRID_MODEL=str(room.path / "model"))
    assert "[WARN] hybrid: COLDMEMORY_HYBRID_MODEL is set, but numpy, onnxruntime and tokenizers" in out
    assert "pip install numpy onnxruntime tokenizers" in out
    for extra in ({}, {"COLDMEMORY_HYBRID_MODEL": str(room.path / "model"), "COLDMEMORY_HYBRID": "off"}):
        _, out, _ = room.run("doctor", **extra)
        assert "[WARN] hybrid" not in out


def test_a_path_in_the_way_is_named():
    error = FileExistsError(errno.EEXIST, "File exists", "/x/days")
    assert plain_error(error) == "/x/days already exists and is in the way; move it or pick another path"


def test_pool_workers_leave_ctrl_c_to_the_command():
    with ingest.quiet_pool(2) as pool:
        handlers = set(pool.map(signal.getsignal, [signal.SIGINT] * 4))
    assert handlers == {signal.SIG_IGN}


def test_an_index_build_stopped_by_ctrl_c_drops_its_error_quietly():
    class Gone:
        closed = False

        def send(self, message):
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")

        def close(self):
            self.closed = True

    conn = Gone()
    disk_index._streaming_process_entry(None, conn)
    assert conn.closed


def work(tmp_path, monkeypatch, body, question):
    calls = Counter()

    def count(owner, name):
        real = getattr(owner, name)

        def counted(*args, **kw):
            calls[name] += 1
            if name == "flat":
                calls["flat chars"] += len(args[0])
            return real(*args, **kw)

        monkeypatch.setattr(owner, name, counted)

    for owner, name in ((hops, "_alone"), (hops, "_past"), (hops.Finder, "restates"), (verifier.Engine, "_header"),
                        (verifier, "flat")):
        count(owner, name)
    folder = tmp_path / "vault"
    folder.mkdir()
    (folder / "big.md").write_text(body, encoding="utf-8")
    (folder / "deploy.md").write_text("# Deploys\n\nDeploys run on Fridays at 3pm.\n", encoding="utf-8")
    compile_bundle(tmp_path / "store", "x", [parse_source(f"obsidian:{folder}")])
    return calls, Server(tmp_path / "store", local_unsigned=True).memory_ask(question)


def test_a_long_table_reads_its_header_once(tmp_path, monkeypatch):
    body = "# Big\n\n| row | text |\n|---|---|\n" + "".join(
        f"| {i} | Line {i} talks about quarterly budget review number {i}. |\n" for i in range(200))
    calls, answer = work(tmp_path, monkeypatch, body, "quarterly budget review number 7")
    assert "big.md:12 [current, 7]" in answer and "| 7 | Line 7 talks about" in answer
    assert calls["_header"] < 20


def test_a_long_paragraph_trims_its_quote_in_one_pass(tmp_path, monkeypatch):
    body = "# Big\n\n" + "".join(f"Line {i} talks about the quarterly budget review number {i}.\n" for i in range(200))
    calls, answer = work(tmp_path, monkeypatch, body, "quarterly budget review number 7")
    assert "big.md:10-14 [current]" in answer and "Line 7 talks about the quarterly budget review number 7." in answer
    assert calls["flat chars"] < 20 * len(body)


def test_a_long_dated_log_is_followed_in_linear_work(tmp_path, monkeypatch):
    size = 100
    body = "# Moves\n\n" + "".join(f"- {date(2001, 1, 1) + timedelta(days=i)}: Alice moved to Team {i % 7} for project "
                                   f"{i}.\n" for i in range(size))
    calls, answer = work(tmp_path, monkeypatch, body, "which team is Alice on now")
    assert "big.md:" in answer
    assert calls["_alone"] + calls["_past"] + calls["restates"] < 30 * size


def test_a_long_dated_journal_is_followed_in_linear_work(tmp_path, monkeypatch):
    size = 100
    body = "# Journal\n\n" + "".join(f"## {date(2001, 1, 1) + timedelta(days=i)}\n\nAlice now works on Project {i % 5} "
                                     f"with Bob {i}.\n\n" for i in range(size))
    calls, answer = work(tmp_path, monkeypatch, body, "what does Alice work on now")
    assert "big.md:" in answer
    assert calls["_alone"] + calls["_past"] + calls["restates"] < 50 * size
