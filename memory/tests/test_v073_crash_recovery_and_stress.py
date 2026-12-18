"""v0.7.3 crash recovery: each test reproduces a failure found by the stress run and fails on v0.7.2."""

import errno
import itertools
import json
import os
import resource
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coldmemory import __main__ as cli
from coldmemory import cartridge_spec as spec
from coldmemory import card_router, ledger, live_cards, owner_memory, push
from coldmemory.event_log import EventStore
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from test_slim_cmd import Room

ROOT = Path(__file__).resolve().parent.parent
FRIDAY = "The lighthouse service deploys on Fridays at noon."
HARBOR = "The harbor backup runs every night at two."
TIDE = "The tide table is printed every Sunday at dawn."
OPEN_AT_ONCE = ("import sys, time\nfrom coldmemory.event_log import EventStore\n"
                "while time.time() < float(sys.argv[2]):\n    pass\nEventStore(sys.argv[1]).close()\n")


HELD_OR_FREE = ("import fcntl, os, sys\nfd = os.open(sys.argv[1], os.O_RDWR)\ntry:\n"
                "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)\n    print('free')\n"
                "except OSError:\n    print('held')\n")


def no_space(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


class FullDisk:
    """A text file whose disk fills up halfway through a write."""

    def __init__(self, real):
        self.real = real

    def write(self, text):
        self.real.write(text[:len(text) // 2])
        self.real.flush()
        no_space()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.real.close()


@pytest.fixture
def vault(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "deploy.md").write_text(f"# Deploy\n\n{FRIDAY}\n", encoding="utf-8")
    (vault / "backup.md").write_text(f"# Backup\n\n{HARBOR}\n", encoding="utf-8")
    return vault


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "memory"


def build(store, vault):
    return spec.compile_bundle(store, "notes", [parse_source(f"obsidian:{vault}")], "private")


def ask(store, query):
    return Server(str(store), ("private",), local_unsigned=True).memory_ask(query)


def outcome(action):
    """What action returned, or the error it ended with, so a crash fails the assertion on the expected result."""
    try:
        return action()
    except (Exception, SystemExit) as error:
        return error


def squeezed(monkeypatch, write):
    """Run write() with a second writer arriving between its read and its write."""
    real, second = owner_memory._read_json, []

    def read(path, default):
        data = real(path, default)
        if not second:
            second.append(threading.Thread(target=write))
            second[0].start()
            second[0].join(0.5)
        return data

    with monkeypatch.context() as patch:
        patch.setattr(owner_memory, "_read_json", read)
        write()
        second[0].join(30)
    assert not second[0].is_alive()


def test_ten_processes_can_open_a_new_event_log_at_once(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    failed = []
    for attempt in range(4):
        store = tmp_path / str(attempt)
        store.mkdir()
        start = str(time.time() + 0.8)
        openers = [subprocess.Popen([sys.executable, "-c", OPEN_AT_ONCE, str(store), start], env=env,
                                    stderr=subprocess.PIPE, text=True) for _ in range(9)]
        while time.time() < float(start):
            pass
        mine = outcome(lambda: EventStore(store).close())
        failed += [str(mine)] if mine is not None else []
        failed += [err.strip().splitlines()[-1] for err in (p.communicate(timeout=120)[1] for p in openers) if err]
    assert failed == []


def test_a_second_event_store_in_one_process_keeps_the_first_ones_database_lock(tmp_path):
    def shared_lock():
        return subprocess.run([sys.executable, "-c", HELD_OR_FREE, str(first.path)], capture_output=True, text=True,
                              timeout=60, check=True).stdout.strip()

    first = EventStore(tmp_path)
    assert shared_lock() == "held"
    second = EventStore(tmp_path)
    assert shared_lock() == "held"
    second.close()
    assert shared_lock() == "held"
    first.close()
    assert shared_lock() == "free"


def test_two_owner_memory_writers_lose_no_update(tmp_path, monkeypatch):
    book, when, sources = tmp_path / "book", datetime(2026, 12, 1, tzinfo=timezone.utc), itertools.count(1)
    squeezed(monkeypatch, lambda: owner_memory._count(book, "repeat_corrections", when))
    assert json.loads((book / "metrics.json").read_text(encoding="utf-8")) == {"repeat_corrections": {"2026-W49": 2}}

    squeezed(monkeypatch, lambda: owner_memory._zone2(
        book, "staging", "tabs", {"when": when.isoformat(), "source": f"turns.jsonl:{next(sources)}"}))
    hits = json.loads((book / "staging" / "tabs.json").read_text(encoding="utf-8"))["hits"]
    assert sorted(hit["source"] for hit in hits) == ["turns.jsonl:1", "turns.jsonl:2"]


def test_slim_apply_does_not_make_status_report_a_broken_bundle(tmp_path):
    room = Room(tmp_path)
    room.usage(f"{room.file}:3")
    applied = room.run("slim", "--apply", "--json")
    assert applied.returncode == 0, applied.stderr
    notes = Path(json.loads(applied.stdout)["notes_dir"])
    assert notes.is_dir()
    status = room.run("status", "--store", str(room.store))
    assert status.returncode == 0, status.stderr
    assert "failed their checks" not in status.stdout + status.stderr

    assert room.run("slim", "--restore").returncode == 0
    assert list((room.store / "_slim").iterdir()) == []
    assert "failed their checks" not in room.run("status", "--store", str(room.store)).stdout


def test_unreadable_files_and_folders_are_skipped_not_fatal(store, vault):
    secret, locked = vault / "secret.md", vault / "locked"
    secret.write_text("# Secret\n\nThe vault code is 4471.\n", encoding="utf-8")
    locked.mkdir()
    (locked / "inner.md").write_text("# Inner\n\nNobody may read this.\n", encoding="utf-8")
    secret.chmod(0)
    locked.chmod(0)
    try:
        assert outcome(lambda: build(store, vault).manifest["skipped"]) == {"permission denied": 2}
        assert FRIDAY in ask(store, "When does the lighthouse service deploy?")

        (vault / "backup.md").chmod(0)
        assert FRIDAY in ask(store, "When does the lighthouse service deploy?")
        assert HARBOR not in ask(store, "When does the harbor backup run?")
        (vault / "backup.md").chmod(0o644)
        assert HARBOR in ask(store, "When does the harbor backup run?")
    finally:
        secret.chmod(0o644)
        locked.chmod(0o755)
        (vault / "backup.md").chmod(0o644)


@pytest.mark.parametrize("backend", ["mock", "disk"])
def test_an_indexed_folder_turning_unreadable_does_not_stop_answers(store, vault, backend):
    locked = vault / "locked"
    locked.mkdir()
    (locked / "tide.md").write_text(f"# Tide\n\n{TIDE}\n", encoding="utf-8")
    build(store, vault)
    server = Server(str(store), ("private",), backend, local_unsigned=True)
    assert TIDE in server.memory_ask("When is the tide table printed?")
    locked.chmod(0)
    try:
        assert FRIDAY in str(outcome(lambda: server.memory_ask("When does the lighthouse service deploy?")))
        assert FRIDAY in str(outcome(lambda: ask(store, "When does the lighthouse service deploy?")))
        assert TIDE not in server.memory_ask("When is the tide table printed?")
    finally:
        locked.chmod(0o755)
    assert TIDE in server.memory_ask("When is the tide table printed?")


def test_a_socket_named_like_a_note_is_skipped_not_fatal(store, vault, monkeypatch):
    monkeypatch.chdir(vault)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("sock.md")
        assert outcome(lambda: build(store, vault).manifest["skipped"]) == {"not a regular file": 1}
        assert FRIDAY in ask(store, "When does the lighthouse service deploy?")


def test_a_full_disk_leaves_the_decision_in_force_and_no_temp_file(store, monkeypatch):
    book = ledger.book(store)
    ledger.decide(book, "deploy-day", "Deploy on Fridays.")
    before = (book / "deploy-day.md").read_bytes()
    with monkeypatch.context() as full:
        real = os.fdopen
        full.setattr(os, "fdopen", lambda fd, *args, **kwargs: FullDisk(real(fd, *args, **kwargs)))
        with pytest.raises(OSError, match="No space left"):
            ledger.decide(book, "deploy-day", "Deploy on Mondays.")
    assert [p.name for p in book.rglob("*.tmp")] == []
    assert (book / "deploy-day.md").read_bytes() == before

    ledger.decide(book, "deploy-day", "Deploy on Mondays.")
    assert "Deploy on Mondays." in (book / "deploy-day.md").read_text(encoding="utf-8")


def test_a_torn_last_line_does_not_swallow_the_next_owner_turn(store):
    book = ledger.book(store)
    ledger.capture(book, "first owner turn about apples", source="s:1", when="2026-12-01T10:00:00+00:00")
    with (book / "turns.jsonl").open("a", encoding="utf-8") as log:
        log.write('{"when": "2026-12-01T11:00:00+00:00", "quote": "half a tur')
    ledger.capture(book, "second owner turn about pears", source="s:2", when="2026-12-01T12:00:00+00:00")
    assert [row["quote"] for row in ledger._turns(book)] == ["first owner turn about apples",
                                                            "second owner turn about pears"]


def test_a_torn_review_queue_line_is_skipped_and_the_queue_keeps_working(store, vault):
    bundle = build(store, vault)
    sources = [{"key": "vault/deploy.md", "sha256": bundle.graph["vault/deploy.md"]["sha256"]}]
    first = spec.record_note(store, "notes", "Amber queue", "Cap the amber queue at 400 messages.", sources)
    with (store / "notes" / "queue.jsonl").open("ab") as queue:
        queue.write(b'{"decision": "Retry teal jobs fi')
    second = spec.record_note(store, "notes", "Teal retries", "Retry teal jobs five times.", sources)
    assert [entry["id"] for entry in spec.read_queue(store, "notes")] == [first, second]
    assert build(store, vault).manifest["counts"]["notes"] == 2


def test_a_failed_pointer_swap_keeps_the_live_revision_and_leaves_no_partial_file(store, vault, monkeypatch):
    first = build(store, vault).revision
    (vault / "deploy.md").write_text("# Deploy\n\nThe lighthouse service deploys on Mondays.\n", encoding="utf-8")
    second = build(store, vault).revision
    home = store / "notes"
    pointer = (home / "current.json").read_bytes()
    assert first != second and json.loads(pointer)["active"] == second
    with monkeypatch.context() as full:
        full.setattr(os, "fsync", no_space)
        with pytest.raises(OSError, match="No space left"):
            spec.activate(store, "notes")
    assert (home / "current.json").read_bytes() == pointer
    assert not (home / ".current.new").exists()

    assert spec.activate(store, "notes").revision == first


def test_the_hook_still_delivers_memory_when_its_state_cannot_be_saved(store, tmp_path, monkeypatch, capsys):
    import io

    ledger.decide(ledger.book(store), "deploy-day", "Deploy on Fridays.")
    (tmp_path / "state").write_text("a file where the state folder should be", encoding="utf-8")
    event = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "read-only"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    push.main(["--store", str(store), "--local-unsigned", "--deadline", "30"])
    assert "Deploy on Fridays." in capsys.readouterr().out


@pytest.mark.parametrize("name, data", [("alias.json", b""), ("streams.json", b""), ("streams.json", b"\xff\xfe"),
                                        ("world-map.txt", None), ("streams.json", b"null"), ("streams.json", b"[]")])
def test_a_damaged_live_view_does_not_stop_answers(store, vault, name, data):
    build(store, vault)
    views = ledger.book(store) / "views"
    events = EventStore(store)
    live_cards.materialize_views(events, views)
    events.close()
    assert FRIDAY in ask(store, "When does the lighthouse service deploy?")
    (views / name).unlink() if data is None else (views / name).write_bytes(data)
    assert FRIDAY in str(outcome(lambda: ask(store, "When does the lighthouse service deploy?")))


@pytest.mark.parametrize("name", ["streams", "alias"])
@pytest.mark.parametrize("data", ["null", "[]"])
def test_a_live_view_holding_the_wrong_kind_of_json_loads_as_empty(tmp_path, name, data):
    card = {"name": "Deploy day", "slot_a": [], "slot_b": [], "slot_c": []}
    views = {"streams.json": json.dumps({"deploy": card}), "alias.json": "{}", "world-map.txt": "",
             "owner-card-global.txt": "", f"{name}.json": data}
    for file, text in views.items():
        (tmp_path / file).write_text(text, encoding="utf-8")
    assert outcome(lambda: card_router.load_views(tmp_path)[name]) == {}


@pytest.mark.parametrize("damage", [lambda data: b"\xff" * 8192, lambda data: data[:50]],
                         ids=["garbage", "truncated"])
def test_a_corrupt_event_log_fails_with_one_line_naming_the_file(tmp_path, damage):
    EventStore(tmp_path).close()
    log = tmp_path / "_ledger" / "private" / "events.sqlite"
    for extra in ("-wal", "-shm"):
        log.with_name(log.name + extra).unlink(missing_ok=True)
    log.write_bytes(damage(log.read_bytes()))
    ended = outcome(lambda: cli.main(["retire", "--store", str(tmp_path), "--eid", "deadbeef"]))
    assert isinstance(ended, SystemExit) and str(ended).startswith(f"coldmemory: {log}: ")


def test_a_full_disk_gives_search_commands_one_clean_line_and_they_recover(store, vault, tmp_path):
    build(store, vault)
    (tmp_path / "t").mkdir()
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "TMPDIR": str(tmp_path / "t"),
           "XDG_STATE_HOME": str(tmp_path / "state"), "XDG_CACHE_HOME": str(tmp_path / "cache"),
           "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}

    def run(*argv, cap=None):
        limit = (lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))) if cap else None
        return subprocess.run([sys.executable, "-m", "coldmemory", *argv], capture_output=True, text=True, env=env,
                              preexec_fn=limit, timeout=120, check=False)

    commands = {
        "ask": ("ask", "--store", str(store), "When does the lighthouse service deploy?"),
        "recall": ("recall", "--store", str(store), "lighthouse service deploy"),
        "grep": ("grep", "--store", str(store), "lighthouse"),
        "hook": ("hook", "--store", str(store), "--prompt=When does the lighthouse service deploy?",
                 "--event", "UserPromptSubmit", "--session", "full-disk", "--format", "text"),
        "learn-miss": ("learn-miss", "--store", str(store), "--prompt", "where is the satellite",
                       "--path", str(vault / "deploy.md"), "--line", "3"),
    }
    for name, argv in commands.items():
        full = run(*argv, cap=100)
        lines = full.stderr.strip().splitlines()
        assert full.returncode == 1 and len(lines) == 1 and lines[0].startswith("coldmemory: "), (name, full.stderr)
    healthy = run(*commands["ask"])
    assert healthy.returncode == 0 and FRIDAY in healthy.stdout, healthy.stderr
