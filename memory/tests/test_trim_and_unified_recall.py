import json
import os
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from coldmemory import cartridge_spec as spec
from coldmemory import (
    hook_cmd,
    ingest,
    ledger,
    live_cards,
    mcp_server,
    tap_shoulder,
    watch_cmd,
)
from coldmemory import event_log
from coldmemory.event_log import EventStore
from coldmemory.verifier import Engine


def vault(tmp_path, notes):
    folder = tmp_path / "vault"
    folder.mkdir()
    for name, text in notes.items():
        (folder / f"{name}.md").write_text(text, encoding="utf-8")
    return [ingest.Source("obsidian", "vault", str(folder))]


NOTES = {"cache": "# Cache\n\n## Decision\n\nThe cache keeps entries for 20 minutes.\n"}


def rows(bundle, name):
    return (bundle.path / name).read_text(encoding="utf-8").splitlines()


def test_compile_writes_no_training_rows_unless_asked(tmp_path):
    sources = vault(tmp_path, NOTES)
    plain = spec.compile_bundle(tmp_path / "plain", "notes", sources, "private")
    assert rows(plain, "train.jsonl") == [] and rows(plain, "val.jsonl") == []
    assert "20 minutes" in Engine(plain).ask("How long does the cache keep entries?")
    trained = spec.compile_bundle(tmp_path / "trained", "notes", sources, "private", training=True)
    assert rows(trained, "train.jsonl") and rows(trained, "val.jsonl")


def test_compile_cli_training_flag(tmp_path):
    folder = tmp_path / "vault"
    vault(tmp_path, NOTES)
    run = lambda store, *extra: subprocess.run(
        ["python3", "-m", "coldmemory", "compile", "--store", str(store), "--id", "notes",
         "--source", f"obsidian:{folder}", *extra], capture_output=True, text=True, check=False)
    plain, trained = run(tmp_path / "plain"), run(tmp_path / "trained", "--training-data")
    assert plain.returncode == 0 and trained.returncode == 0, plain.stderr + trained.stderr
    bundles = [next((tmp_path / name / "notes").glob("*/train.jsonl")) for name in ("plain", "trained")]
    assert bundles[0].read_text(encoding="utf-8") == "" and bundles[1].read_text(encoding="utf-8")


def test_codex_chat_decision_reaches_memory_ask_and_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", "1")
    with tempfile.TemporaryDirectory(prefix="c", dir=tmp_path.parent.parent) as directory:
        root = Path(directory)
        EventStore(root).close()
        folder = ledger.book(root, "private")
        logs = tmp_path / "codex" / "sessions"
        logs.mkdir(parents=True)
        decision = "For invoice_v2 we keep CSV export only; PDF waits on BUG-8812 in the renderer."
        (logs / "rollout.jsonl").write_text("\n".join(json.dumps(line) for line in [
            dict(type="session_meta", timestamp="2026-12-09T10:00:00Z", payload=dict(id="codex-thread", source="cli")),
            dict(type="response_item", timestamp="2026-12-09T10:01:00Z",
                 payload=dict(type="message", role="user", content=[dict(type="input_text", text=decision)])),
        ]) + "\n", encoding="utf-8")
        watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / "absent.sqlite", roots=(logs,)), 0)
        found = ledger.search_turns(folder, "invoice export decision blocking")
        assert [row["quote"] for row in found] == [decision]
        assert found[0]["source"] == "rollout"
        answer = mcp_server.ledger_answer(root, ["private"], "What did we decide about invoice_v2 export?", "")
        assert "BUG-8812" in answer
        assert any("BUG-8812" in line for line in tap_shoulder.said(folder, "invoice_v2 export blocking renderer"))
        watch_cmd._live_views_pass(dict(folder=folder, db=tmp_path / "absent.sqlite", roots=(logs,)), 1)
        assert len(ledger.search_turns(folder, "invoice export decision blocking", limit=10)) == 1


@pytest.mark.parametrize("event", [
    dict(hook_event_name="SessionStart", session_id="s", source="startup"),
    dict(hook_event_name="UserPromptSubmit", session_id="s", prompt="what did we decide about the cache"),
])
def test_prompt_hooks_skip_installer_and_dense_encoder(tmp_path, event):
    store = EventStore(tmp_path / "store")
    try:
        live_cards.materialize_views(store, store.path.parent / "views")
    finally:
        store.close()
    argv = shlex.split(hook_cmd.hook_command(tmp_path / "store", local_unsigned=True))
    result = subprocess.run([argv[0], "-X", "importtime", *argv[1:], "--no-capture", "--no-meter"],
                            input=json.dumps(event), capture_output=True, text=True, check=True,
                            env=dict(os.environ, XDG_STATE_HOME=str(tmp_path / "state"), COLDMEMORY_NO_USAGE_LOG="1"))
    loaded = {line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines() if "|" in line}
    assert "coldmemory" in loaded or any(name.startswith("coldmemory.") for name in loaded)
    assert not loaded & {"coldmemory.init_cmd", "coldmemory.hybrid", "coldmemory.hooks_snippet",
                         "coldmemory.wiki_preset", "init_cmd", "hybrid"}


def test_slow_note_search_still_whispers_owner_turns(tmp_path):
    folder = ledger.book(tmp_path, "private")
    ledger._mkdir(folder)
    ledger.remember_turn(folder, "Note for later: the staging DB password rotation moved to Thursday 4pm, ticket OPS-4471.",
                         source="earlier")
    text = hook_cmd._tap_shoulder(lambda: time.sleep(2), "When is the staging DB password rotation?", "", seconds=0.05,
                                  folder=folder)
    assert tap_shoulder.SAID in text and "OPS-4471" in text


@pytest.mark.parametrize("surface", ["hook", "ask"])
@pytest.mark.parametrize("target", ["Acme Corp", "Acme Labs", "Acme Corp and Acme Labs"])
def test_saved_turns_keep_clients_apart(tmp_path, surface, target):
    folder = ledger.book(tmp_path, "private")
    ledger._mkdir(folder)
    for client, date, contact in [("Acme Corp", "March 3", "Luna"), ("Acme Labs", "April 14", "Milo")]:
        ledger.remember_turn(folder, f"The {client} renewal deadline is {date} and the contact is {contact}.",
                             source=client)
    query = f"When is the {target} renewal deadline and who is the contact?"
    text = (tap_shoulder.said_block(folder, query) if surface == "hook"
            else mcp_server.ledger_answer(tmp_path, ["private"], query, ""))
    assert ("March 3" in text) == ("Corp" in target) and ("April 14" in text) == ("Labs" in target)


@pytest.mark.parametrize("state", ["new", "upgrade", "append"])
def test_rollout_turn_is_saved_once(tmp_path, state):
    root = tmp_path / "store"
    store = EventStore(root)
    folder = ledger.book(root, "private")
    logs = tmp_path / "codex" / "sessions"
    logs.mkdir(parents=True)
    log = logs / "rollout-2026-12-09-thread.jsonl"
    log.write_text(json.dumps({"type": "session_meta", "timestamp": "2026-12-09T10:00:00Z",
                               "payload": {"id": "thread", "source": "cli"}}) + "\n")
    if state == "append":
        ledger.tail(folder, (logs,))
    decision = "For invoice_v2 we keep CSV export only; PDF waits on BUG-8812 in the renderer."
    with log.open("a") as out:
        out.write(json.dumps({"type": "response_item", "timestamp": "2026-12-09T10:01:00Z", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": decision}]}}) + "\n")
    ledger.tail(folder, (logs,))
    if state == "upgrade":
        event_log.ingest_jsonl_transcript(store, log, "codex")
    store.close()
    watch_cmd._live_views_pass({"folder": folder, "db": tmp_path / "absent.sqlite", "roots": (logs,)}, 0)
    watch_cmd._live_views_pass({"folder": folder, "db": tmp_path / "absent.sqlite", "roots": (logs,)}, 1)
    assert [row["quote"] for row in ledger.search_turns(folder, "invoice export decision blocking", limit=10)] == [decision]


@pytest.mark.parametrize("mode", ["retry", "confirmation"])
def test_rollout_delivery_across_passes(tmp_path, monkeypatch, mode):
    root = tmp_path / "store"
    EventStore(root).close()
    folder = ledger.book(root, "private")
    logs = tmp_path / "codex" / "sessions"
    logs.mkdir(parents=True)
    log = logs / "rollout-thread.jsonl"
    log.write_text(json.dumps({"type": "session_meta", "payload": {"source": "cli"}}) + "\n")
    om = {"folder": folder, "db": tmp_path / "absent.sqlite", "roots": (logs,)}

    def append(role, text):
        with log.open("a") as out:
            out.write(json.dumps({"type": "response_item", "timestamp": "2026-12-09T10:01:00Z",
                                  "payload": {"type": "message", "role": role, "content": text}}) + "\n")

    proposal = "Should I move the team check-in to Thursday?"
    if mode == "confirmation":
        ledger.tail(folder, (logs,))
        append("assistant", proposal)
        watch_cmd._live_views_pass(om, 0)
    decision = "Yes, go ahead" if mode == "confirmation" else "Move the team check-in to Thursday."
    append("user", decision)
    ledger.tail(folder, (logs,))
    if mode == "retry":
        def fail(*args, **kwargs):
            raise OSError("ledger unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(ledger, "remember_turn", fail)
            with pytest.raises(OSError, match="ledger unavailable"):
                watch_cmd._live_views_pass(om, 0)
    watch_cmd._live_views_pass(om, 1)
    watch_cmd._live_views_pass(om, 2)
    rows = list(ledger._turns(folder))
    assert [row["quote"] for row in rows] == [decision]
    if mode == "confirmation":
        assert rows[0]["context"] == proposal


FILLER = {f"topic-{n}": f"# {topic} notes\n\nWe reviewed the {topic} again; nothing changed.\n"
          for n, topic in enumerate(["billing ledger", "deploy pipeline", "redis cache", "login button",
                                     "audit log export", "onboarding flow", "staging database", "mobile release",
                                     "search index", "invoice email", "backup job", "feature flag",
                                     "error budget", "design review", "load test", "team offsite"])}
FAMILIES = {"one word": ("Acme", "Corp", "Labs"), "two words": ("Laurel Hill", "Freight", "Orchard"),
            "three words": ("North Laurel Hill", "Freight", "Orchard")}
FACTS = (("March 3", "Dana Whitfield"), ("April 14", "Priya Raman"))
CASINGS = {"as written": (str, str), "lower title": (str.lower, str), "lower body": (str, str.lower),
           "all lower": (str.lower, str.lower)}


def client_cases(stem, first, second):
    a, b = f"{stem} {first}", f"{stem} {second}"
    return [(a, {"March 3"}), (a.lower(), {"March 3"}), (b.upper(), {"April 14"}), (b, {"April 14"}),
            (f"{a} and {b}", {"March 3", "April 14"}), (stem, set()), (f"{stem} Studio", set())]


@pytest.fixture(scope="module", params=[(family, casing) for family in FAMILIES for casing in CASINGS])
def family_engine(request, tmp_path_factory):
    family, casing = request.param
    stem, *members = FAMILIES[family]
    title, body = CASINGS[casing]
    notes = {}
    for member, (date, who) in zip(members, FACTS):
        client = f"{stem} {member}"
        notes[client.lower().replace(" ", "-")] = (f"# {title(client)} account\n\n{body(client)} renewal deadline is "
                                                   f"{date}. Primary contact: {who}.\n")
    tmp_path = tmp_path_factory.mktemp("clients")
    engine = Engine(spec.compile_bundle(tmp_path / "store", "notes", vault(tmp_path, {**FILLER, **notes}), "private"))
    engine.refresh()
    return engine, client_cases(stem, *members)


def facts(text):
    return {date for date, contact in FACTS if date in text or contact in text}


@pytest.mark.parametrize("case", range(7))
def test_memory_ask_keeps_clients_apart(family_engine, case):
    engine, cases = family_engine
    name, expected = cases[case]
    assert facts(engine.ask(f"When is the {name} renewal deadline and who is the contact?")) == expected


@pytest.mark.parametrize("case", range(7))
def test_hook_whisper_keeps_clients_apart(family_engine, case):
    engine, cases = family_engine
    name, expected = cases[case]
    text = tap_shoulder.whisper([engine], f"When is the {name} renewal deadline and who is the contact?")
    assert facts(text) <= expected and bool(facts(text)) == bool(expected)


@pytest.mark.parametrize("first,second", [("inlet", "outlet"), ("previous", "revised")])
def test_heading_qualifiers_are_not_client_names(tmp_path, first, second):
    notes = {**FILLER, "a": f"# Lumen {first} diameter\nThe diameter is 3 mm.\n",
             "b": f"# Lumen {second} diameter\nThe diameter is 6 mm.\n",
             "acme-corp": "# Acme Corp account\n\nAcme Corp renewal deadline is March 3.\n",
             "acme-labs": "# Acme Labs account\n\nAcme Labs renewal deadline is April 14.\n"}
    engine = Engine(spec.compile_bundle(tmp_path / "store", "notes", vault(tmp_path, notes), "private"))
    lumen = engine.ask("Lumen diameter")
    assert "3 mm" in lumen and "6 mm" in lumen
    assert facts(engine.ask("When is the Acme Labs renewal deadline?")) == {"April 14"}


@pytest.mark.parametrize("case", [str, str.lower])
def test_common_title_words_are_not_client_names(tmp_path, case):
    notes = {**FILLER, "release-plan": case("# Release Plan\n\nThe release ships on May 9 after the freeze.\n"),
             "release-notes": case("# Release Notes\n\nThe release notes list the May 9 fixes.\n")}
    engine = Engine(spec.compile_bundle(tmp_path / "store", "notes", vault(tmp_path, notes), "private"))
    assert "may 9" in engine.ask("When does the release ship?").lower()
