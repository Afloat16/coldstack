"""v0.7.3: a fresh hook process without a watcher runs in one interpreter, and a packet quotes each rule once."""

import hashlib
import io
import itertools
import json
import os
import re
import resource
import sqlite3
import statistics
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from coldmemory import card_router, cold_archive, fast_hook, hook_cmd, ledger, live_cards, watch_cmd
from coldmemory.event_log import EventStore, scan_reality_paths

FAST_HOOK = Path(fast_hook.__file__)
CITE = re.compile(r'^- "(.*)" \((.+?):(\d+)\)', re.MULTILINE)
PASSES = itertools.count(1)
RULES = [
    ("db-backups", "Run database backups every six hours.", "How often do database backups run?"),
    ("cache-ttl", "The default cache TTL is one hour.", "What is the default cache TTL?"),
    ("log-retention", "Keep application logs for 90 days.", "How long do we keep application logs?"),
    ("lint-rules", "CI is gated by flake8 defaults.", "Which lint rules gate CI?"),
    ("branch-naming", "Name feature branches work/ticket-slug.", "How do we name feature branches?"),
    ("staging-reset", "Reset the staging database before each release.", "When do we reset the staging database?"),
    ("rate-limit", "Limit each API key to 600 requests per minute.", "What is the API rate limit per key?"),
    ("ci-timeout", "CI jobs time out after 20 minutes.", "When do CI jobs time out?"),
    ("commit-style", "Write commit subjects in the imperative mood.", "What style do commit subjects use?"),
    ("deploy-freeze", "Start the deploy freeze three days before quarter close.", "When does the deploy freeze start?"),
    ("image-registry", "Push container images to the internal Harbor registry.", "Which registry takes container images?"),
    ("alert-channel", "Page the on-call engineer through the ops-alerts channel.", "Which channel pages the on-call engineer?"),
    ("queue-depth", "Scale workers when queue depth passes 5000 messages.", "At what queue depth do we scale workers?"),
    ("secret-rotation", "Rotate service secrets every 45 days.", "How often do we rotate service secrets?"),
]


def sync(folder):
    watch_cmd._live_views_pass({"folder": folder, "db": folder / "absent.sqlite", "roots": ()}, next(PASSES))


@pytest.fixture
def rules_store(tmp_path):
    store = tmp_path / "store"
    folder = ledger.book(store, "private")
    ledger._mkdir(folder)
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=40)
    for day, (key, text, _) in enumerate(RULES):
        ledger.decide(folder, key, text, source="test", decided=(start + timedelta(days=day)).isoformat())
    sync(folder)
    return store, folder


def route(folder, prompt, kind="first_turn"):
    archive = folder / "archive.sqlite"
    return card_router.route_prompt(folder / "views", prompt, turn_kind=kind, max_tokens=495, deadline_ms=2000,
                                    verify_cap_ms=1000, archive_path=archive if archive.is_file() else None)


def arena_tokens(text):
    return -(-len(text) // 4)


def on_disk(store, cite):
    quote, path, line = cite
    target = Path(path) if os.path.isabs(path) else store / path
    return target.is_file() and quote in target.read_text(encoding="utf-8").split("\n")[int(line) - 1]


def test_a_packet_quotes_each_rule_once_and_every_rule_still_reaches_the_agent(rules_store):
    store, folder = rules_store
    for key, text, prompt in RULES:
        packet = route(folder, prompt)
        cites = CITE.findall(packet)
        quoted = [quote for quote, _, _ in cites]
        assert len(quoted) == len(set(quoted)), f"a rule is quoted twice for {prompt!r}:\n{packet}"
        assert packet.count(text) == 1, f"the rule asked about is missing or duplicated for {prompt!r}:\n{packet}"
        more = next((line for line in packet.splitlines() if line.startswith(live_cards.OWNER_MORE)), "")
        named = {name.partition(":")[0] for name in more[len(live_cards.OWNER_MORE):].split(", ") if name}
        for other_key, other_text, _ in RULES:
            assert packet.count(other_text) <= 1, f"{other_key} is quoted twice for {prompt!r}:\n{packet}"
            assert other_text in packet or f"../{other_key}" in named, f"{other_key} is lost for {prompt!r}:\n{packet}"
        assert all(on_disk(store, cite) for cite in cites)
        verified = re.search(r"verified (\d+)/(\d+)\]$", packet.rpartition("\n")[2])
        assert verified and verified[1] == verified[2] and int(verified[1]) >= len(RULES)


def test_rule_turn_packets_stay_under_405_tokens_and_shrink_against_the_repeat_everything_packet(rules_store):
    _, folder = rules_store
    sizes = [arena_tokens(route(folder, prompt)) for _, _, prompt in RULES]
    assert statistics.mean(sizes) < 405 and max(sizes) < 405
    owner = card_router.load_owner(folder / "views")[0].strip()
    repeats = sum(arena_tokens(line) for line in owner.splitlines() if line.startswith('- '))
    assert statistics.mean(sizes) < arena_tokens(owner) + repeats
    compact = route(folder, RULES[0][2], kind="post_compact")
    assert compact and card_router.tokens(compact) <= 150


def test_l2_keeps_a_fuller_quote_and_a_rule_the_owner_card_does_not_carry(rules_store):
    _, folder = rules_store
    items = json.loads((folder / "views/streams.json").read_text(encoding="utf-8"))["decisions:global"]["slot_a"]
    first = live_cards.render_evidence(items[0], compact=True)
    owner_lines = [first, live_cards.OWNER_INDEX + live_cards._index_item(items[1])]
    query = set(card_router._terms(items[2]["quote"]))
    kept = card_router._beyond_owner(items[:4], query, owner_lines, {})
    assert items[0] not in kept, "a rule the owner card quotes in full is quoted again"
    assert items[2] in kept, "the rule the prompt asks about must be quoted"
    assert items[3] in kept, "a rule the owner card does not carry must keep its quote"
    assert card_router._beyond_owner([items[2], items[1]], query, owner_lines, {}) == [items[2]]
    assert card_router._beyond_owner([items[1]], query, owner_lines, {}) == [items[1]], "nothing answered yet"
    shortened = [first.replace(items[0]["quote"], items[0]["quote"].split()[0])]
    assert card_router._beyond_owner(items[:1], query, shortened, {}) == items[:1]


def test_beyond_owner_handles_external_file_backed_rules_without_ledger_path(tmp_path):
    backup = tmp_path / "backup.md"
    style = tmp_path / "style.md"
    backup.write_text("Run database backups every six hours.\n", encoding="utf-8")
    style.write_text("Write clearly.\n", encoding="utf-8")

    def ext_item(path, key, quote):
        raw = quote.encode("utf-8")
        return {
            "rule_key": key,
            "quote": quote,
            "spans": [{"source_path": str(path), "line_lo": 1, "line_hi": 1, "byte_lo": 0, "byte_hi": len(raw),
                       "sha256": hashlib.sha256(raw).hexdigest()}],
        }

    rel = ext_item(backup, "owner-memory:backup", "Run database backups every six hours.")
    unrel = ext_item(style, "owner-memory:style", "Write clearly.")
    ledger_line = live_cards.OWNER_MORE + "some-ledger-rule"
    kept = card_router._beyond_owner([rel, unrel], set(card_router._terms("database backups")), [ledger_line], {})
    assert kept == [rel, unrel]
    quoted_rel = live_cards.render_evidence(rel, compact=True)
    kept_dedup = card_router._beyond_owner([rel, unrel], set(card_router._terms("database backups")),
                                           [quoted_rel, ledger_line], {})
    assert kept_dedup == [unrel]


def test_replaced_and_retracted_rules_never_come_back(rules_store):
    store, folder = rules_store
    ledger.decide(folder, "cache-ttl", "The default cache TTL is fifteen minutes.", source="test")
    ledger.forget(folder, "staging-reset")
    sync(folder)
    for _, _, prompt in RULES:
        for kind in ("first_turn", "turn", "post_compact", "session_start"):
            packet = route(folder, prompt, kind)
            assert "one hour" not in packet and "Reset the staging database" not in packet
            assert all(on_disk(store, cite) for cite in CITE.findall(packet))
    assert "The default cache TTL is fifteen minutes." in route(folder, "What is the default cache TTL?")


def test_deleted_file_is_gone_on_the_next_turn_without_a_sync(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "proof.md").write_text("Status: READY\n", encoding="utf-8")
    store = EventStore(tmp_path)
    try:
        scan_reality_paths(store, [notes])
        live_cards.materialize_views(store, tmp_path / "_ledger/private/views")
    finally:
        store.close()
    views = tmp_path / "_ledger/private/views"
    assert "READY" in card_router.route_prompt(views, "proof status", deadline_ms=2000, verify_cap_ms=1000)
    (notes / "proof.md").unlink()
    assert "READY" not in card_router.route_prompt(views, "proof status", deadline_ms=2000, verify_cap_ms=1000)


def hook_event(prompt, session="v073"):
    return json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": session, "prompt": prompt})


def test_fallback_hook_answers_in_this_interpreter_without_a_second_process(rules_store, tmp_path, monkeypatch, capsys):
    store, _ = rules_store
    spawned = []

    def no_child(command, **kwargs):
        spawned.append(command)
        return subprocess.CompletedProcess(command, 0)

    class Stdin:
        encoding, errors = "utf-8", "strict"
        buffer = io.BytesIO(hook_event(RULES[9][2]).encode())

    monkeypatch.setattr(subprocess, "run", no_child)
    monkeypatch.setattr(sys, "stdin", Stdin)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", [str(FAST_HOOK), "--store", str(store), "--max-tokens", "500", "--no-capture"])
    monkeypatch.setenv("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert fast_hook.main() == 0
    assert spawned == [], "the fallback started a second Python process"
    packet = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert RULES[9][1] in packet and "| L1:" in packet.rpartition("\n")[2]


def test_fallback_skips_the_socket_client_until_a_watcher_publishes_one(rules_store):
    store, folder = rules_store
    assert hook_cmd._watcher_listening(store) is False
    (folder / "watch.sock.path").write_text("/nowhere/watch.sock\n", encoding="utf-8")
    assert hook_cmd._watcher_listening(store) is True
    (folder / "watch.sock.path").unlink()
    (folder / "watch.sock").write_text("", encoding="utf-8")
    assert hook_cmd._watcher_listening(store) is True


def test_archive_reader_opens_odd_paths_read_only(tmp_path):
    folder = tmp_path / "we ird#dir?x%41"
    folder.mkdir()
    path = folder / "archive.sqlite"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE t (v)")
    db.execute("INSERT INTO t VALUES ('kept')")
    db.commit()
    db.close()
    assert cold_archive.warm_reader(path) is True
    reader = cold_archive._READERS[str(path)][1]
    try:
        assert reader.execute("SELECT v FROM t").fetchall() == [("kept",)]
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("INSERT INTO t VALUES ('written')")
    finally:
        reader.close()
        del cold_archive._READERS[str(path)]


def test_decision_keeps_its_fields_defaults_and_cite(tmp_path):
    path = tmp_path / "rules" / "a.md"
    decision = ledger.Decision("a", "Ship on Tuesday.", "2026-01-01", "owner", "test", "", path, 8)
    assert (decision.why_not, decision.locked, decision.valid_from, decision.retracted) == ((), False, "", False)
    assert decision.cite(tmp_path) == "rules/a.md:8"
    assert decision == ledger.Decision("a", "Ship on Tuesday.", "2026-01-01", "owner", "test", "", path, 8)


HEAVY = ["subprocess", "urllib.request", "http.client", "dataclasses", "zoneinfo", "tempfile", "shutil",
         "coldmemory.watch_socket"]
RUN_AND_REPORT = (
    "import json, runpy, sys\n"
    "sys.argv = sys.argv[1:]\n"
    "try:\n"
    "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
    "except SystemExit as stop:\n"
    "    assert not stop.code, stop.code\n"
    f"sys.stderr.write(json.dumps([name for name in {HEAVY!r} if name in sys.modules]))\n"
)
TWO_INTERPRETERS = (
    "import os, subprocess, sys\n"
    "root = sys.argv[1]\n"
    "boot = 'import sys; sys.path.insert(0, sys.argv.pop(1)); from coldmemory.__main__ import main; main()'\n"
    "raw = sys.stdin.buffer.read()\n"
    "sys.exit(subprocess.run([sys.executable, '-I', '-c', boot, root, 'hook', *sys.argv[2:]], input=raw,\n"
    "                        env=dict(os.environ, PYTHONPATH=root)).returncode)\n"
)


def hook_env(tmp_path):
    return dict(os.environ, COLDMEMORY_NO_USAGE_LOG="1", XDG_STATE_HOME=str(tmp_path / "state"))


def test_fresh_fallback_process_loads_no_heavy_modules_and_still_verifies_on_disk(rules_store, tmp_path):
    store, _ = rules_store
    args = ["--store", str(store), "--max-tokens", "500", "--no-capture"]
    done = subprocess.run([sys.executable, "-I", "-S", "-c", RUN_AND_REPORT, str(FAST_HOOK), *args],
                          input=hook_event(RULES[9][2]), capture_output=True, text=True, env=hook_env(tmp_path),
                          timeout=60, check=True)
    assert json.loads(done.stderr) == []
    packet = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    cites = CITE.findall(packet)
    verified = re.search(r"verified (\d+)/(\d+)\]$", packet.rpartition("\n")[2])
    assert RULES[9][1] in packet and packet.count(RULES[9][1]) == 1
    assert verified and verified[1] == verified[2] and int(verified[1]) >= len(RULES)
    assert all(on_disk(store, cite) for cite in cites)
    assert len(cites) == len({quote for quote, _, _ in cites})


def _child_cpu():
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return used.ru_utime + used.ru_stime


def test_fresh_fallback_process_beats_the_two_interpreter_launch_it_replaced(rules_store, tmp_path):
    store, _ = rules_store
    args = ["--store", str(store), "--max-tokens", "500", "--no-capture"]
    root = str(FAST_HOOK.parent.parent)
    commands = {"one": [sys.executable, "-I", "-S", str(FAST_HOOK), *args],
                "two": [sys.executable, "-I", "-S", "-c", TWO_INTERPRETERS, root, *args]}
    times, packets = {"one": [], "two": []}, {}
    for turn in range(9):
        for name, command in commands.items():
            started = _child_cpu()
            done = subprocess.run(command, input=hook_event(RULES[9][2], f"{name}-{turn}"), capture_output=True,
                                  text=True, env=hook_env(tmp_path), timeout=60, check=True)
            times[name].append(_child_cpu() - started)
            packets[name] = json.loads(done.stdout)["hookSpecificOutput"]["additionalContext"]
    assert packets["one"] == packets["two"]
    one, two = statistics.median(times["one"]), statistics.median(times["two"])
    print(f"\nfresh fallback hook: {one * 1000:.1f} ms in one interpreter, {two * 1000:.1f} ms through two")
    assert one < two * 0.9
