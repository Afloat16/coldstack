"""Tests and benchmarks must never write the owner's live usage log."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coldmemory import hook_cmd, live_cards, usage
from coldmemory.benchmark import Client
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.event_log import EventStore, scan_reality_paths
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.watch_socket import WatchSocket

ROOT = Path(__file__).resolve().parents[1]
LIVE = Path(".local/state/coldmemory/usage.jsonl")
SWITCHES = ("COLDMEMORY_NO_USAGE_LOG", "COLDMEMORY_USAGE_LOG", "XDG_STATE_HOME")


def make_store(root):
    notes = root / "notes"
    notes.mkdir()
    (notes / "port.md").write_text("# Database port\n\nThe database port is 5432.\n")
    compile_bundle(root / "store", "notes", [parse_source(f"obsidian:{notes}")])
    return root / "store"


def clean_env(home, **extra):
    home.mkdir(exist_ok=True)
    return {k: v for k, v in os.environ.items() if k not in SWITCHES} | {"HOME": str(home)} | extra


@pytest.fixture(scope="module")
def asked_before_function_fixtures(tmp_path_factory):
    root = tmp_path_factory.mktemp("module-scope")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(root))
        patch.delenv("XDG_STATE_HOME", raising=False)
        answer = Server(make_store(root), local_unsigned=True).memory_ask("What is the database port?")
    return root, answer


def test_module_scoped_fixture_leaves_no_live_log(asked_before_function_fixtures):
    home, answer = asked_before_function_fixtures
    assert "5432" in answer
    assert not (home / LIVE).exists()


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", " TRUE "])
def test_switch_stops_every_usage_writer(tmp_path, monkeypatch, value):
    log = tmp_path / "state" / "usage.jsonl"
    monkeypatch.setenv("COLDMEMORY_USAGE_LOG", str(log))
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", value)
    text = '- notes/port.md:3: "The database port is 5432."\n'
    assert usage.record_recall("mcp_ask", tmp_path, "private", ["notes/port.md:3"]) == 0
    assert usage.record_from_answer("mcp_ask", tmp_path, "private", text) == 0
    hook_cmd._record_hook_usage("UserPromptSubmit", tmp_path, "private", text)
    assert "5432" in Server(make_store(tmp_path), local_unsigned=True).memory_ask("What is the database port?")
    assert not log.parent.exists()


def test_explicit_log_path_still_records(tmp_path, monkeypatch):
    log = tmp_path / "state" / "usage.jsonl"
    monkeypatch.setenv("COLDMEMORY_USAGE_LOG", str(log))
    monkeypatch.delenv("COLDMEMORY_NO_USAGE_LOG", raising=False)
    Server(make_store(tmp_path), local_unsigned=True).memory_ask("What is the database port?")
    assert [json.loads(line)["source"] for line in log.read_text().splitlines()] == ["mcp_ask"]


@pytest.mark.parametrize("override", [None, "0"])
def test_benchmark_client_logs_only_when_asked(tmp_path, override):
    home = tmp_path / "home"
    env = clean_env(home, **({"COLDMEMORY_NO_USAGE_LOG": override} if override else {}))
    with Client(make_store(tmp_path), "--backend", "disk", env=env) as client:
        assert "5432" in client.call("memory_ask", query="What is the database port?")
    assert (home / LIVE).exists() is (override == "0")


@pytest.mark.parametrize("code", [
    "from coldmemory import benchmark; benchmark.run()",
    "import sys; sys.path.insert(0, 'benchmarks'); import dolphinbench_eval; dolphinbench_eval.run(limit=2)",
    "import sys; sys.path.insert(0, 'benchmarks'); import rotbench_rival_proof; rotbench_rival_proof.run(['exact'])",
], ids=["benchmark", "dolphinbench", "rotbench"])
def test_benchmark_run_leaves_no_live_log(tmp_path, code):
    home = tmp_path / "home"
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=300,
                          env=clean_env(home, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1"))
    assert done.returncode == 0, done.stderr
    assert not (home / LIVE).exists()


@pytest.mark.parametrize("daemon, caller, logged", [
    ("1", {}, False), (None, {"COLDMEMORY_NO_USAGE_LOG": "1"}, False), (None, {}, True),
    ("1", {"COLDMEMORY_NO_USAGE_LOG": "0"}, True)])
def test_watch_daemon_honors_its_own_and_the_callers_switch(tmp_path, monkeypatch, daemon, caller, logged):
    if daemon is None:
        monkeypatch.delenv("COLDMEMORY_NO_USAGE_LOG", raising=False)
    else:
        monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", daemon)
    note = tmp_path / "proof.md"
    note.write_text("Status: READY\n")
    store = EventStore(tmp_path)
    try:
        scan_reality_paths(store, [note])
        live_cards.materialize_views(store, store.path.parent / "views")
    finally:
        store.close()
    server = WatchSocket(tmp_path)
    monkeypatch.setattr(server, "capture", lambda *args: None)
    state = tmp_path / "state"
    event = json.dumps(dict(hook_event_name="UserPromptSubmit", session_id="s", prompt="proof status"))
    output = server.raw_hook(["--store", str(tmp_path)], event, {"XDG_STATE_HOME": str(state), **caller})
    assert b"READY" in output[0]
    output[1]()
    assert (state / "coldmemory" / "usage.jsonl").exists() is logged
