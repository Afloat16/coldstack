"""A time limit only stops a hang: one deadline covers the whole hook, and whatever hits a limit says so once."""

import contextlib
import fcntl
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path

import pytest
import speed

from coldmemory import card_router, cold_archive, fast_hook, hook_cmd, hub_cmd, ledger, limits, live_cards, push
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.hub_client import HubClient
from coldmemory.hub_server import HubServer
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

TOKEN, OWNER = "agent-token-" + "a" * 24, "owner-token-" + "o" * 24
NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
EVENT = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "harbor deploy day"})


def hook_args(store, *extra):
    return hook_cmd.build_parser().parse_args(
        ["--store", str(store), "--scope", "private", "--local-unsigned", "--no-capture", *extra])


def snapshot(**streams):
    owner = "\n".join(f'- "Rule number {i} stays in force." [rules/r{i}.md:7]' for i in range(3))
    return dict(card_router.empty_snapshot(), owner=owner, streams=streams)


@pytest.fixture
def ruled(tmp_path):
    """A store with one decision that the last views do not hold yet, so the ledger packet and then the cards answer."""
    store = tmp_path / "store"
    folder = ledger.book(store, "private")
    folder.mkdir(parents=True, mode=0o700)
    (folder / "views").mkdir()
    card = dict(sid="harbor", name="harbor", corpus="owner", source_max_ts=NOW.isoformat(), updated_at=NOW.isoformat(),
                state="active", slot_a=[], slot_b=[], slot_c=[], spans=[], links=[], milestone_counts={},
                search_terms=["harbor"])
    (folder / "views/streams.json").write_text(json.dumps({"harbor": card}))
    (folder / "views/alias.json").write_text("{}")
    (folder / "views/owner-card-global.txt").write_text("")
    os.utime(folder / "views/streams.json", (1, 1))
    push.record(folder, "decided: deploy-day: Production deploys run on Thursday.")
    return store


def test_every_hook_stage_shares_one_deadline(ruled, monkeypatch):
    given, real, clock = [], hook_cmd._with_deadline, [100.0]
    monkeypatch.setattr(hook_cmd, "time", Namespace(monotonic=lambda: clock[0]))

    def spend(seconds, fn):
        given.append(seconds)
        clock[0] += 1.0
        return real(60, fn)

    monkeypatch.setattr(hook_cmd, "_with_deadline", spend)
    monkeypatch.setattr(hook_cmd, "spent_before", 2.0)
    name, text = hook_cmd._execute_hook(hook_args(ruled), EVENT)
    assert name == "UserPromptSubmit" and "Thursday" in text
    assert given == pytest.approx([2.5, 1.5, 0.5]), "trust, ledger packet and cards, after 2 s spent on the watcher"


def test_a_deadline_spent_before_the_hook_starts_leaves_only_the_notice(ruled, monkeypatch):
    monkeypatch.setattr(hook_cmd, "spent_before", 30.0)
    monkeypatch.setattr(hook_cmd, "_local_unsigned", lambda args: time.sleep(60))
    assert hook_cmd._metered_hook(hook_args(ruled, "--deadline", "0.5"), EVENT) == ("UserPromptSubmit", limits.NOTICE)
    event = json.dumps({"hook_event_name": "SessionStart", "session_id": "s"})
    assert hook_cmd._metered_hook(hook_args(ruled), event) == ("SessionStart", limits.NOTICE)


def test_a_watcher_that_drips_bytes_cannot_stretch_the_wait(monkeypatch):
    with tempfile.TemporaryDirectory(prefix="c", dir="/tmp") as directory:
        root = Path(directory) / "_ledger/private"
        root.mkdir(parents=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(root / "watch.sock"))
        server.listen(1)
        stop = threading.Event()

        def drip():
            connection, _ = server.accept()
            with connection:
                for _ in range(1500):
                    if stop.wait(0.02):
                        return
                    try:
                        connection.sendall(b"0")
                    except OSError:
                        return

        thread = threading.Thread(target=drip, daemon=True)
        thread.start()
        spent = []
        monkeypatch.setattr(fast_hook, "WATCHER_SECONDS", 0.3)
        monkeypatch.setattr(fast_hook.sys, "argv", ["fast_hook.py", "--store", directory])
        monkeypatch.setattr(fast_hook.sys, "stdin", Namespace(buffer=io.BytesIO(b"{}")))
        monkeypatch.setattr(fast_hook, "run_in_process", lambda argv, raw, used: spent.append(used) or 0)
        try:
            assert fast_hook.main() == 0
        finally:
            stop.set()
            server.close()
            thread.join(10)
        assert len(spent) == 1 and 0.3 <= spent[0] < 20


def test_a_watcher_that_floods_bytes_cannot_stretch_the_wait(monkeypatch, tmp_path):
    clock, reads = [0.0], []

    class Flood:
        settimeout = connect = sendall = close = lambda self, *args: None

        def recv(self, size):
            clock[0] += 0.5
            reads.append(size)
            return b"0"

    monkeypatch.setattr(fast_hook, "time", Namespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(fast_hook, "_socket", Namespace(socket=lambda *args: Flood(), AF_UNIX=1, SOCK_STREAM=1))
    (tmp_path / "_ledger/private").mkdir(parents=True)
    (tmp_path / "_ledger/private/watch.sock.path").write_text("unused")
    monkeypatch.setattr(fast_hook.sys, "argv", ["fast_hook.py", "--store", str(tmp_path)])
    monkeypatch.setattr(fast_hook.sys, "stdin", Namespace(buffer=io.BytesIO(b"{}")))
    monkeypatch.setattr(fast_hook, "run_in_process", lambda argv, raw, used: 0)
    assert fast_hook.main() == 0
    assert len(reads) == 4, "2 s of waiting at 0.5 s a read"


def saved_prompts(store):
    turns = ledger.book(store, "private") / "turns.jsonl"
    return [json.loads(line)["quote"] for line in turns.read_text().splitlines()] if turns.exists() else []


@contextlib.contextmanager
def held_ledger(store):
    """Another program holds the ledger's lock; it lets go after 30 s, so a hook without a limit fails, not hangs."""
    fd = os.open(ledger.book(store, "private") / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    timer = threading.Timer(30, fcntl.flock, (fd, fcntl.LOCK_UN))
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
        os.close(fd)


@pytest.mark.parametrize("entry", ("hook", "push"))
@pytest.mark.parametrize("event", ("UserPromptSubmit", "PreCompact"))
def test_a_stuck_ledger_lock_is_cut_off_and_reported(ruled, monkeypatch, capsys, tmp_path, entry, event):
    transcript = tmp_path / "chat.jsonl"
    transcript.write_text(json.dumps(dict(type="user", timestamp="2026-12-07T11:00:00Z",
                                          message=dict(role="user", content="decided: gate: Use gate B."))) + "\n")
    text = json.dumps(dict(hook_event_name=event, session_id="s", prompt="harbor deploy day",
                           transcript_path=str(transcript) if event == "PreCompact" else None))
    args = ["--store", str(ruled), "--local-unsigned", "--deadline", "0.2"]
    before = saved_prompts(ruled)

    def run():
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        assert not (hook_cmd if entry == "hook" else push).main(args)
        return capsys.readouterr().out

    with held_ledger(ruled):
        started = time.monotonic()
        said = run()
        took = time.monotonic() - started
    speed.record("ledger lock timeout", took * 1000)
    assert said.count(limits.UNSAVED) == 1 and saved_prompts(ruled) == before
    assert limits.UNSAVED not in run() and len(saved_prompts(ruled)) == len(before) + 1


def test_a_write_outside_a_hook_still_waits_for_the_lock(ruled):
    with held_ledger(ruled):
        worker = threading.Thread(target=push.record, args=(ledger.book(ruled, "private"), "harbor deploy day"), daemon=True)
        with ledger.lock_by(time.monotonic()):
            worker.start()
        worker.join(0.3)
        assert worker.is_alive()
    worker.join(20)
    assert saved_prompts(ruled)[-1] == "harbor deploy day"


@pytest.mark.parametrize("entry", ("hook", "push", "watcher"))
def test_the_prompt_is_on_disk_before_git_is_asked_for_the_project(ruled, monkeypatch, capsys, tmp_path, entry):
    from coldmemory import owner_memory
    from coldmemory.watch_socket import WatchSocket

    seen = []
    monkeypatch.setattr(owner_memory, "_git", lambda *args: seen.append(saved_prompts(ruled)[-1]) or "")
    event = dict(json.loads(EVENT), cwd=str(tmp_path))
    if entry == "watcher":
        WatchSocket.capture(Namespace(root=ledger.book(ruled, "private")), event)
    else:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        assert not (hook_cmd if entry == "hook" else push).main(["--store", str(ruled), "--local-unsigned"])
    assert seen and set(seen) == {"harbor deploy day"}


def test_a_hook_killed_while_git_hangs_has_saved_the_prompt(ruled, tmp_path):
    asked, git = tmp_path / "asked", tmp_path / "bin/git"
    git.parent.mkdir()
    git.write_text(f"#!/bin/sh\n: > '{asked}'\nexec sleep 60\n")
    git.chmod(0o755)
    env = dict(os.environ, PATH=f"{git.parent}{os.pathsep}{os.environ['PATH']}", XDG_STATE_HOME=str(tmp_path / "state"))
    hook = subprocess.Popen([sys.executable, "-I", "-S", fast_hook.__file__, "--store", str(ruled), "--local-unsigned"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=env, start_new_session=True)
    try:
        hook.stdin.write(json.dumps(dict(json.loads(EVENT), cwd=str(tmp_path))).encode())
        hook.stdin.close()
        for _ in range(3000):
            if asked.exists() or hook.poll() is not None:
                break
            time.sleep(0.01)
        assert asked.exists()
    finally:
        os.killpg(hook.pid, signal.SIGKILL)
        hook.wait(30)
    assert saved_prompts(ruled)[-1] == "harbor deploy day"


def test_a_wait_that_used_up_the_deadline_does_not_lose_the_prompt(ruled, monkeypatch):
    def check(args):
        time.sleep(0.05)
        return True

    monkeypatch.setattr(hook_cmd, "_local_unsigned", check)
    monkeypatch.setattr(push, "handle", lambda *args, **kwargs: time.sleep(60))
    monkeypatch.setattr(hook_cmd, "spent_before", 0.1)
    args = hook_args(ruled, "--deadline", "0.1")
    args.no_capture = False
    name, text = hook_cmd._execute_hook(args, EVENT)
    assert (name, text) == ("UserPromptSubmit", limits.NOTICE)
    assert saved_prompts(ruled)[-1] == "harbor deploy day"


@pytest.mark.parametrize("spent, deadline, given", ((0.1, 0.1, 1.0), (2.0, 4.5, 2.5), (4.0, 0.1, 0.5), (4.4, 4.5, 0.1)))
def test_the_second_for_saving_stays_inside_the_hook_limit(ruled, monkeypatch, spent, deadline, given):
    asked = []
    monkeypatch.setattr(hook_cmd, "time", Namespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(hook_cmd, "_with_deadline", lambda seconds, fn: asked.append(seconds) or fn())
    monkeypatch.setattr(hook_cmd, "spent_before", spent)
    hook_cmd._execute_hook(hook_args(ruled, "--deadline", str(deadline)), EVENT)
    assert asked[0] == pytest.approx(given) and spent + asked[0] <= limits.HOOK_SECONDS + 1e-9


def test_cards_are_added_only_when_the_notice_and_the_receipt_would_fit(ruled, monkeypatch):
    def route(*args, **kwargs):
        raise push.Late()

    monkeypatch.setattr(card_router, "route_snapshot", route)
    args = hook_args(ruled)
    args.compact_event, args.hook_limit = False, None
    body = '- _ledger/private/deploy-day.md:7 "Production deploys run on Thursday."'
    text = f"{body}\n[ColdMemory: 40 tok | L1:0 rules | L2:0 | L3:0 quotes]"
    seen = set()
    for args.max_tokens in range(push.tokens(text), push.tokens(text) + 60):
        got = hook_cmd._with_cards(args, ledger.book(ruled, "private"), json.loads(EVENT), "UserPromptSubmit",
                                   "harbor deploy day", text, lambda fn: fn())
        assert push.tokens(got) <= args.max_tokens and body in got
        seen.add(limits.NOTICE in got)
    assert seen == {False, True}


def test_owner_rules_and_the_notice_both_survive_a_full_packet():
    late = card_router.route_snapshot(snapshot(), "harbor", max_tokens=90, now=NOW, whisper=limits.NOTICE)
    plain = card_router.route_snapshot(snapshot(), "harbor", max_tokens=90, now=NOW)
    assert all(f"Rule number {i}" in late for i in range(3)) and late.startswith(limits.NOTICE)
    assert push.tokens(late) <= push.tokens(plain) + push.tokens(limits.NOTICE) + 1


@pytest.mark.parametrize("limit", (110, 200, 480))
def test_the_notice_fits_the_token_limit_and_the_receipt_counts_it(limit):
    plain = card_router.route_snapshot(snapshot(), "harbor", max_tokens=limit, now=NOW)
    late = card_router.route_snapshot(snapshot(), "harbor", max_tokens=limit, now=NOW, whisper=limits.NOTICE)
    assert limits.NOTICE not in plain and "Rule number 0" in plain
    assert late.startswith(limits.NOTICE + "\n") and late.count(limits.NOTICE) == 1
    assert "Rule number 0" in late and push.tokens(late) <= limit
    assert f"[ColdMemory: {push.tokens(late)} tok " in late


def test_a_tight_packet_keeps_the_notice_and_drops_optional_lines():
    text = "\n".join([f"- note.md:{i}: \"quote {i}\"" for i in range(20)] + [limits.NOTICE])
    out = push.packet("Owner card:", text, 60)
    assert out.startswith(limits.NOTICE) and out.count(limits.NOTICE) == 1 and push.tokens(out) <= 60


@pytest.mark.parametrize("cards", ("raises", "notice only", "with a card"))
def test_a_limit_hit_while_adding_cards_is_reported_once(ruled, monkeypatch, cards):
    def route(*args, **kwargs):
        if cards == "raises":
            raise push.Late()
        found = "harbor (owner, fresh)\n" if cards == "with a card" else ""
        return f"{limits.NOTICE}\n{found}[ColdMemory: 30 tok | L0:0 rules | L1:0 streams | L2:1 cards | verified 0/0]"

    monkeypatch.setattr(card_router, "route_snapshot", route)
    _, text = hook_cmd._execute_hook(hook_args(ruled, "--max-tokens", "400"), EVENT)
    assert text.startswith(limits.NOTICE) and text.count(limits.NOTICE) == 1 and "Thursday" in text
    assert ("harbor (owner, fresh)" in text) is (cards == "with a card")
    assert push.tokens(text) <= 400


def test_mcp_says_so_even_when_no_card_was_found(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Deploy.md").write_text("# Deploy\n\nProduction deploys run on Thursday.\n")
    store = tmp_path / "store"
    compile_bundle(store, "private", [parse_source(f"obsidian:{vault}")])
    views = store / "_ledger/private/views"
    views.mkdir(parents=True)
    (views / "streams.json").write_text("{}")
    packet = [f"{limits.NOTICE}\n[ColdMemory: 30 tok | L0:0 rules | L1:0 streams | L2:0 cards | verified 0/0]"]
    monkeypatch.setattr(card_router, "route_prompt", lambda *args, **kwargs: packet[0])
    server = Server(store, local_unsigned=True)
    for query in ("When do production deploys run?", "zeppelin hangar tariffs"):
        for packet[0] in (limits.NOTICE, packet[0]):
            answer = server.memory_ask(query, max_words=80)
            assert answer.endswith(limits.NOTICE) and answer.count(limits.NOTICE) == 1
    assert "Thursday" in server.memory_ask("When do production deploys run?")
    packet[0] = ""
    assert limits.NOTICE not in server.memory_ask("When do production deploys run?")


def test_the_hub_reports_an_archive_limit_and_the_client_does_not_replay_it(tmp_path, monkeypatch, capsys):
    from coldmemory import hub_server

    def slow(*args, late, **kwargs):
        late.append("archive")
        return []

    with HubServer(tmp_path / "hub", token=TOKEN, owner_token=OWNER, port=0) as hub:
        client = HubClient(hub.url, TOKEN, "phone", tmp_path / "phone")
        with monkeypatch.context() as limited:
            limited.setattr(hub_server, "wake_archived_cards", slow)
            assert client.route("harbor")["notice"] == limits.NOTICE
            assert not (tmp_path / "phone/hub_route_cache.json").exists()
            limited.setenv("HUB_TEST_TOKEN", TOKEN)
            asked = Namespace(url=hub.url, token_env="HUB_TEST_TOKEN", prompt="harbor", max_tokens=480, clean_slate=False)
            for as_json, where in ((True, "out"), (False, "err")):
                assert hub_cmd.route(Namespace(**vars(asked), json=as_json)) == 0
                shown = capsys.readouterr()
                assert (shown.out + shown.err).count(limits.NOTICE) == 1 and limits.NOTICE in getattr(shown, where)
        assert "notice" not in client.route("harbor")


def test_a_successful_archive_lookup_after_a_slow_warm_up_reports_nothing(tmp_path, monkeypatch):
    archive = tmp_path / "archive.sqlite"
    archive.write_bytes(b"")
    clock = [0.0]
    frozen = Namespace(**{name: getattr(time, name) for name in dir(time) if not name.startswith("_")})
    frozen.monotonic = lambda: clock[0]
    monkeypatch.setattr(card_router, "time", frozen)
    monkeypatch.setattr(cold_archive, "time", frozen)

    def warm(*args, **kwargs):
        clock[0] += 2.6
        return True

    monkeypatch.setattr(cold_archive, "warm_reader", warm)
    monkeypatch.setattr(cold_archive, "_wake", lambda *args: [])
    assert limits.NOTICE not in card_router.route_snapshot(snapshot(), "harbor", now=NOW, archive_path=archive)

    def hang(*args):
        clock[0] += 60
        return []

    monkeypatch.setattr(cold_archive, "_wake", hang)
    assert limits.NOTICE in card_router.route_snapshot(snapshot(), "harbor", now=NOW, archive_path=archive)


def test_an_unreadable_timestamp_is_checked_last_and_a_late_probe_is_reported(tmp_path, monkeypatch):
    spans, items = [], []
    for eid, when in (("bad", "not a date"), ("none", None), ("new", "2026-12-07T11:00:00Z"), ("old", "2026-12-01T11:00:00Z")):
        source = tmp_path / f"{eid}.md"
        source.write_text(eid)
        spans.append(dict(sid=eid, eid=eid, source_path=str(source), byte_lo=0, byte_hi=len(eid), line_lo=1, line_hi=1,
                          sha256=live_cards.hashlib.sha256(eid.encode()).hexdigest()))
        items.append(dict(eid=eid, quote=eid, timestamp=when))
    probe = dict(eid="probe", kind="probe", path=str(tmp_path / "new.md"), quote="", timestamp="2026-12-07T11:00:00Z")
    card = dict(slot_a=items, slot_b=[probe], slot_c=[], spans=spans, updated_at=NOW.isoformat())
    order, read = [], live_cards._span_bytes
    monkeypatch.setattr(live_cards, "_span_bytes", lambda path, span, *rest: order.append(span["eid"]) or read(path, span, *rest))
    checked = live_cards.verify_card_spans(card, now=NOW)
    assert order[:2] == ["new", "old"] and checked["spans"] == spans and checked["slot_b"] == [probe]
    assert "late" not in checked
    late = live_cards.verify_card_spans(dict(card, spans=[]), now=NOW, deadline_ms=0)
    assert late["late"] is True and late["slot_b"] == []
    assert "late" not in live_cards.verify_card_spans(dict(late, slot_b=[probe]), now=NOW)


def test_a_slow_flush_does_not_block_new_events(tmp_path):
    client = HubClient("http://127.0.0.1:1", TOKEN, "phone", tmp_path / "phone")
    other = HubClient("http://127.0.0.1:1", TOKEN, "phone", tmp_path / "phone")
    event = dict(tier="T2_AGENT", kind="milestone", text="x", timestamp=NOW.isoformat(), ref={})
    client.send_events([dict(event, native_id="first")])
    sent = []

    def post(batch, timeout_ms):
        if not sent:
            worker = threading.Thread(target=other.send_events, args=([dict(event, native_id="second")],), daemon=True)
            worker.start()
            worker.join(20)
            assert not worker.is_alive(), "an event could not be queued while a flush waited for the hub"
        sent.append(batch["events"][0]["native_id"])
        return dict(added=1)

    client._post = post
    assert client.flush_outbox() == dict(flushed=2, added=2, remaining=0, rejected=[])
    assert sent == ["first", "second"]


@pytest.mark.parametrize("prompt, expected", [((), limits.HOOK_SECONDS - 1), (("--prompt", "harbor"), 9)])
def test_only_a_direct_prompt_can_extend_the_host_deadline(ruled, monkeypatch, prompt, expected):
    asked = []
    monkeypatch.setattr(hook_cmd, "time", Namespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(hook_cmd, "spent_before", 1)
    monkeypatch.setattr(hook_cmd, "_with_deadline", lambda seconds, fn: asked.append(seconds) or fn())
    hook_cmd._execute_hook(hook_args(ruled, "--deadline", "10", *prompt), EVENT)
    assert asked[0] == expected


@pytest.mark.parametrize("seconds, expected", [("10", limits.HOOK_SECONDS), ("2", 2)])
def test_push_caps_the_save_and_recall_deadline(ruled, monkeypatch, seconds, expected):
    asked = []
    monkeypatch.setattr(push, "time", Namespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name":"SessionStart"}'))
    monkeypatch.setattr(ledger, "lock_by", lambda end: asked.append(end) or contextlib.nullcontext())
    monkeypatch.setattr(push, "handle", lambda *a, **kw: asked.append(kw["expires"]) or ("SessionStart", ""))
    push.main(["--store", str(ruled), "--local-unsigned", "--deadline", seconds])
    assert asked == [100 + expected] * 2
