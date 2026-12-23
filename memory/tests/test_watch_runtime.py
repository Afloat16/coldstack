"""Real-vault tests for the long-running watcher: live edits, bursts, exclusions, one instance, stops and crashes."""

import hashlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

import pytest
import speed

from coldmemory import cartridge_spec as spec
from coldmemory import ingest, init_cmd, sync_cmd, watch_cmd, watch_runtime

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ["polling", *(["watchfiles"] if importlib.util.find_spec("watchfiles") else [])]


def _vault(tmp_path, notes=1):
    vault = tmp_path / "vault"
    vault.mkdir()
    for number in range(notes):
        (vault / f"note{number}.md").write_text(f"# Note {number}\nDeploy window {number}.\n", encoding="utf-8")
    store = tmp_path / "store"
    args = Namespace(vault=[str(vault)], store=str(store), id="notes", clients="none", apply=False, dry_run=False,
                     force=False, sessions=False, sessions_out=None, preset=None, query=None)
    init_cmd.run(args, home=tmp_path, env={}, stdout=io.StringIO())
    return vault, store


def _graph(store):
    return {key.split("/", 1)[1]: entry["sha256"] for key, entry in spec.load(store, "notes").graph.items()}


def _until(check, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


class Watcher:
    """One real `coldmemory watch` process whose JSON lines go to a file."""

    def __init__(self, tmp_path, store, backend="polling", interval=0.3, name="out"):
        env = {**os.environ, "HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path / "data"), "PYTHONPATH": str(ROOT)}
        code = "import sys\n"
        if backend == "polling":
            code += "sys.modules['watchfiles'] = None\n"
        code += "from coldmemory.__main__ import main\nmain(sys.argv[1:])\n"
        self.store, self.log = store, tmp_path / f"{name}.jsonl"
        with self.log.open("wb") as out:
            self.process = subprocess.Popen(
                [sys.executable, "-c", code, "watch", "--store", str(store), "--interval", str(interval), "--json"],
                stdout=out, stderr=subprocess.STDOUT, env=env, cwd=tmp_path)

    def events(self, reason="change"):
        rows = [json.loads(line) for line in self.log.read_text().splitlines() if line.startswith("{")]
        return [row for row in rows if row.get("reason") == reason]

    def ready(self):
        assert _until(lambda: self.events("startup")), self.log.read_text()
        time.sleep(0.5)
        return self

    def stop(self, number=signal.SIGTERM):
        self.process.send_signal(number)
        return self.process.wait(timeout=20)


@pytest.fixture
def watch(tmp_path):
    started = []

    def start(*args, **kwargs):
        started.append(Watcher(tmp_path, *args, **kwargs))
        return started[-1]

    yield start
    for watcher in started:
        if watcher.process.poll() is None:
            watcher.process.kill()
            watcher.process.wait()


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


def test_create_edit_rename_and_delete_reach_the_live_index(tmp_path, watch, backend):
    vault, store = _vault(tmp_path)
    watcher = watch(store, backend).ready()
    assert watch_runtime.read_status(store)["backend"] == backend

    (vault / "sub").mkdir()
    (vault / "sub/new.md").write_text("# New\nCache uses WAL.\n")
    assert _until(lambda: "sub/new.md" in _graph(store))

    before = _graph(store)["note0.md"]
    (vault / "note0.md").write_text("# Note 0\nDeploy window moved.\n")
    assert _until(lambda: _graph(store)["note0.md"] != before)

    (vault / "sub").rename(vault / "moved")
    assert _until(lambda: set(_graph(store)) == {"note0.md", "moved/new.md"})

    (vault / "moved/new.md").unlink()
    assert _until(lambda: set(_graph(store)) == {"note0.md"})
    assert watcher.stop() == 0


def test_editor_style_atomic_replace_is_one_edit(tmp_path, watch, backend):
    vault, store = _vault(tmp_path)
    watcher = watch(store, backend).ready()
    before = _graph(store)["note0.md"]
    (vault / "note0.md.tmp").write_text("# Note 0\nSaved through a temp file.\n")
    os.replace(vault / "note0.md.tmp", vault / "note0.md")
    assert _until(lambda: _graph(store)["note0.md"] != before)
    time.sleep(1)
    assert len(watcher.events()) == 1
    assert set(_graph(store)) == {"note0.md"}


def test_rapid_saves_become_one_update(tmp_path, watch, backend):
    vault, store = _vault(tmp_path)
    watcher = watch(store, backend).ready()
    start = time.monotonic()
    for number in range(20):
        (vault / "note0.md").write_text(f"# Note 0\nsave {number}\n")
        (vault / f"burst{number % 4}.md").write_text(f"# Burst\n{number}\n")
        time.sleep(max(0.0, start + 0.03 * (number + 1) - time.monotonic()))
    assert _until(lambda: "burst3.md" in _graph(store))
    time.sleep(1)
    assert len(watcher.events()) == 1
    assert _graph(store)["note0.md"] == hashlib.sha256((vault / "note0.md").read_bytes()).hexdigest()


def test_saves_during_the_quiet_window_join_the_same_update(tmp_path, monkeypatch):
    vault, store = _vault(tmp_path)
    saves = []

    def save(*_):
        if len(saves) < 6:
            saves.append(1)
            (vault / "note0.md").write_text(f"# Note 0\nsave {'x' * len(saves)}\n")

    monkeypatch.setattr(watch_runtime.Stop, "pause", save)
    out = io.StringIO()
    args = Namespace(store=str(store), interval=0.2, max_cycles=4, json=True)
    assert watch_cmd.run(args, home=tmp_path, env={}, stdout=out, sleep_fn=save) == 0
    changes = [row for row in map(json.loads, out.getvalue().splitlines()) if row["reason"] == "change"]
    assert len(saves) == 6 and len(changes) == 1
    assert _graph(store)["note0.md"] == hashlib.sha256((vault / "note0.md").read_bytes()).hexdigest()


def test_hidden_temp_and_skipped_files_never_cause_an_update(tmp_path, watch, backend):
    vault, store = _vault(tmp_path)
    watcher = watch(store, backend).ready()
    for rel in (".obsidian/workspace.md", ".hidden.md", "node_modules/pkg/readme.md", "draft.md~", "note0.md.swp",
                "4913", "image.png"):
        (vault / rel).parent.mkdir(parents=True, exist_ok=True)
        (vault / rel).write_text("# No\n")
    time.sleep(1.5)
    assert watcher.events() == []
    assert set(_graph(store)) == {"note0.md"}


def test_gitignored_files_stay_out_of_a_repo_source(tmp_path, watch, backend):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    (repo / ".gitignore").write_text("private.md\n")
    (repo / "a.md").write_text("# A\nkept\n")
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    store = tmp_path / "store"
    spec.compile_bundle(store, "notes", (ingest.Source("repo", "repo", str(repo)),))
    watcher = watch(store, backend).ready()
    (repo / "private.md").write_text("# Private\nignored\n")
    time.sleep(1.2)
    assert watcher.events() == []
    (repo / "b.md").write_text("# B\n")
    subprocess.run([*git, "add", "b.md"], check=True)
    assert _until(lambda: set(_graph(store)) == {"a.md", "b.md"})


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_signals_stop_an_idle_watcher_cleanly(tmp_path, watch, backend, number):
    _, store = _vault(tmp_path)
    watcher = watch(store, backend, interval=30).ready()
    started = time.monotonic()
    assert watcher.stop(number) == 0
    speed.record("signal shutdown", (time.monotonic() - started) * 1000)
    assert watch_runtime.read_status(store)["state"] == "stopped"
    assert not watch_runtime.is_running(store)


def test_second_watcher_is_refused_and_once_still_works(tmp_path, watch):
    vault, store = _vault(tmp_path)
    first = watch(store).ready()
    second = watch(store, name="second")
    assert second.process.wait(timeout=20) == 1
    assert f"another watcher (pid {first.process.pid}) is already running" in second.log.read_text()
    args = Namespace(store=str(store), once=True, json=True)
    assert watch_cmd.run(args, home=tmp_path, env={}, stdout=io.StringIO()) == 0
    assert first.process.poll() is None
    assert watch_runtime.read_status(store)["pid"] == first.process.pid


def test_killed_watcher_leaves_nothing_stuck(tmp_path, watch):
    vault, store = _vault(tmp_path)
    first = watch(store).ready()
    assert first.stop(signal.SIGKILL) == -signal.SIGKILL
    out = io.StringIO()
    assert watch_cmd.run(Namespace(store=str(store), status=True, json=True), home=tmp_path, env={}, stdout=out) == 3
    assert json.loads(out.getvalue())["state"] == "crashed"

    (vault / "while-down.md").write_text("# Written while no watcher ran\n")
    second = watch(store, name="second").ready()
    assert "while-down.md" in _graph(store)
    assert second.stop() == 0


def test_status_before_during_and_after(tmp_path, watch):
    _, store = _vault(tmp_path)

    def status():
        out = io.StringIO()
        return watch_cmd.run(Namespace(store=str(store), status=True), home=tmp_path, env={}, stdout=out), out.getvalue()

    assert status() == (3, "ColdMemory watch: not running\n")
    watcher = watch(store).ready()
    code, text = status()
    assert code == 0 and f"running (pid {watcher.process.pid}, watching, polling)" in text and "Last update:" in text
    watcher.stop()
    code, text = status()
    assert code == 3 and "stopped cleanly" in text


def test_a_signal_during_an_update_waits_for_it_and_a_second_one_does_not():
    with watch_runtime.Stop() as stop:
        os.kill(os.getpid(), signal.SIGTERM)
        assert stop.asked
        with pytest.raises(KeyboardInterrupt):
            stop.pause(0)
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL


def test_one_edit_reads_one_file_and_matches_a_full_read(tmp_path, monkeypatch):
    vault, store = _vault(tmp_path, notes=30)
    args, corpora = Namespace(store=str(store)), {}
    monkeypatch.setattr(spec, "warm_index", lambda bundle, corpus=None: None)
    sync_cmd.sync_store(args, home=tmp_path, env={}, corpora=corpora)
    read, names = ingest.Corpus.read, []
    monkeypatch.setattr(ingest.Corpus, "read", staticmethod(lambda source, rel: names.append(rel) or read(source, rel)))
    monkeypatch.setenv("COLDMEMORY_WALK_SECONDS", "3600")

    (vault / "note3.md").write_text("# Note 3\nsuperseded by [[note4]]\n")
    (vault / "note5.md").rename(vault / "renamed.md")
    (vault / "note6.md").unlink()
    payload, _ = sync_cmd.sync_store(args, home=tmp_path, env={}, corpora=corpora)
    assert payload["bundles"][0]["status"] == "updated"
    assert sorted(names) == ["note3.md", "renamed.md"]
    full = ingest.Corpus(spec.load(store, "notes").sources)
    full.refresh()
    assert json.loads(spec.encode(full.graph())) == dict(spec.load(store, "notes").graph)


def test_failed_update_keeps_the_last_index_and_recovers(tmp_path, monkeypatch):
    vault, store = _vault(tmp_path)
    before, real, calls = spec.load(store, "notes").revision, sync_cmd.sync_store, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise FileNotFoundError("vault went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(sync_cmd, "sync_store", flaky)
    seen = []

    def sleeper(_seconds):
        seen.append(spec.load(store, "notes").revision)
        if len(seen) == 1:
            (vault / "late.md").write_text("# Late\n")

    out = io.StringIO()
    args = Namespace(store=str(store), interval=0.2, max_cycles=3, json=True)
    assert watch_cmd.run(args, home=tmp_path, env={}, stdout=out, sleep_fn=sleeper) == 0
    assert seen == [before, before]
    assert "late.md" in _graph(store)
    assert "update failed, will retry: vault went away" in out.getvalue()


def test_polling_speeds_up_after_a_change_and_backs_off():
    slept = []
    waiter = watch_runtime.Waiter(5.0, watch_runtime.Stop(), sleep_fn=slept.append)
    waiter.next([])
    waiter.changed()
    for _ in range(5):
        waiter.next([])
    assert slept == [5.0, 1.0, 2.0, 4.0, 5.0, 5.0]


def test_event_backend_filters_noise_and_falls_back_to_polling(tmp_path):
    vault = str(tmp_path)
    batches = [{(1, f"{vault}/.obsidian/workspace.json"), (1, f"{vault}/x.png")}, {(2, f"{vault}/a.md")}]

    def events(*_roots, **_options):
        yield from batches
        raise OSError("OS file watch limit reached")

    notices = []
    waiter = watch_runtime.Waiter(0.1, watch_runtime.Stop(), notice=notices.append)
    waiter.watch = events
    assert waiter.next([vault]) is True
    waiter.interval = 60
    assert waiter.next([vault]) is True
    waiter.interval = waiter.delay = 0.1
    assert waiter.next([vault]) is False
    assert waiter.backend == "polling" and "watch limit" in notices[0]
