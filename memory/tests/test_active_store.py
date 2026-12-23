import io
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

from coldmemory import (__main__ as cli, active_store, connect_cmd, fast_hook, guard_cmd, hook_cmd, init_cmd, ledger,
                        recall_cmd, watch_cmd, watch_service)

ROOT = Path(__file__).resolve().parent.parent
ASK = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
       "params": {"name": "memory_ask", "arguments": {"query": "When do production deploys run?"}}}


@pytest.fixture
def room(tmp_path, monkeypatch):
    for name in ("home", "data", "config", "state"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("data", "config", "state"):
        monkeypatch.setenv(f"XDG_{name.upper()}_HOME", str(tmp_path / name))
    monkeypatch.delenv("COLDMEMORY_STORE", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "deploy-policy.md").write_text("# Deploy policy\n\nProduction deploys run Thursday at 14:00 UTC.\n",
                                            encoding="utf-8")
    return tmp_path


def _run(*argv, stdin=None, module=("-m", "coldmemory")):
    return subprocess.run([sys.executable, *module, *argv], input=stdin, capture_output=True, text=True, timeout=120,
                          check=False)


def _watch_args(store=None, **changes):
    return Namespace(**{**dict(store=store, id=None, sessions=False, sessions_out=None, interval=1.0, once=False,
                               max_cycles=None, quiet=True, json=False, owner_memory=False, t3_db=None, belt=None,
                               diary_interval=None, install_service=False, uninstall_service=False,
                               service_status=False, dry_run=False), **changes})


def test_precedence_is_env_then_pointer_then_fallback(room, monkeypatch):
    fallback = room / "data" / "coldmemory"
    assert active_store.default_store() == fallback
    active_store.save(room / "saved")
    assert active_store.default_store() == room / "saved"
    monkeypatch.setenv("COLDMEMORY_STORE", str(room / "from-env"))
    assert active_store.default_store() == room / "from-env"
    monkeypatch.setenv("COLDMEMORY_STORE", "~/mine")
    assert active_store.default_store() == room / "home" / "mine"
    assert active_store.default_store(home=room / "other", env=dict(os.environ)) == room / "other" / "mine"
    assert active_store.fallback_store() == str(fallback)


def test_explicit_store_beats_env_and_pointer(room, monkeypatch):
    active_store.save(room / "saved")
    monkeypatch.setenv("COLDMEMORY_STORE", str(room / "from-env"))
    done = _run("decide", "--store", str(room / "flag"), "deploy-day", "Deploy on Thursday.", "--json")
    assert json.loads(done.stdout)["store"] == str(room / "flag"), done.stderr
    assert not (room / "saved").exists() and not (room / "from-env").exists()


def test_forget_uses_the_same_saved_store_as_decide_and_decisions(room):
    active_store.save(room / "saved")
    assert _run("decide", "deploy-day", "Deploy on Thursday.").returncode == 0
    assert "deploy-day" in _run("decisions").stdout
    assert _run("forget", "--store", "", "deploy-day").returncode != 0
    done = _run("forget", "deploy-day")
    assert done.returncode == 0, done.stderr
    listed = _run("decisions")
    assert listed.returncode == 0 and "deploy-day" not in listed.stdout
    assert not (room / "data" / "coldmemory").exists()


def test_forget_does_not_guess_after_a_damaged_pointer(room):
    fallback = active_store.default_store()
    assert _run("decide", "--store", str(fallback), "deploy-day", "Deploy on Thursday.").returncode == 0
    active_store.save(room / "saved")
    Path(active_store.pointer_path()).write_text("broken", encoding="utf-8")
    done = _run("forget", "deploy-day")
    assert done.returncode != 0 and "--store" in done.stderr
    assert "deploy-day" in _run("decisions", "--store", str(fallback)).stdout


def test_every_entry_point_uses_the_one_resolver(room):
    active_store.save(room / "saved")
    want = room / "saved"
    assert hook_cmd.default_store() == init_cmd.default_store() == want
    assert recall_cmd._store(None) == str(want)
    assert hook_cmd._fast_parse_exec_args([]).store == str(want)
    assert hook_cmd.build_parser().parse_args([]).store == str(want)
    assert {str(want), str(room / "data" / "coldmemory")} <= set(guard_cmd._store_roots())


@pytest.mark.parametrize("content", ["not json", "[]", "{}", '{"store": 3}', '{"store": "relative/path"}'])
def test_damaged_pointer_is_reported_and_ignored(room, capsys, content):
    path = Path(active_store.pointer_path())
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    assert active_store.default_store() == room / "data" / "coldmemory"
    assert str(path) in capsys.readouterr().err
    active_store.save(room / "saved")
    assert active_store.default_store() == room / "saved"


def test_unwritable_config_is_reported_not_fatal(room, capsys):
    (room / "config" / "coldmemory").write_text("in the way", encoding="utf-8")
    active_store.save(room / "saved")
    assert "could not save the active store" in capsys.readouterr().err


def test_all_commands_share_the_store_init_saved(room):
    store = room / "custom"
    done = _run("init", str(room / "notes"), "--store", str(store))
    assert done.returncode == 0, done.stderr
    assert active_store.saved_store() == str(store)

    done = _run("decide", "deploy-day", "Production deploys run on Thursday.", "--json")
    assert json.loads(done.stdout)["store"] == str(store), done.stderr
    for argv in (["ask", "When do production deploys run?"], ["brief", "--scope", "private"],
                 ["hook", "--prompt", "When do production deploys run?"],
                 ["recall", "When do production deploys run?"]):
        done = _run(*argv)
        assert done.returncode == 0 and "Thursday" in done.stdout, (argv, done.stdout, done.stderr)

    done = _run("status")
    assert done.returncode == 0 and "no memory bundle is available" not in done.stdout + done.stderr, done.stderr
    done = _run("watch", "--once")
    assert done.returncode == 0 and str(store) in done.stdout, done.stderr
    done = _run("mcp", stdin=json.dumps(ASK) + "\n")
    assert "Thursday at 14:00" in done.stdout, done.stderr
    event = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "s1",
                        "prompt": "When do production deploys run?"})
    done = _run(stdin=event, module=("-I", "-S", str(ROOT / "coldmemory" / "fast_hook.py")))
    assert done.returncode == 0 and "Thursday" in done.stdout, done.stderr

    (store / "_ledger" / "private" / "events.sqlite").unlink(missing_ok=True)
    for argv in (["retire", "--eid", "x"], ["undo-rule", "--rule-key", "x", "--eid", "x"]):
        done = _run(*argv)
        assert f"no event log in {store}" in done.stderr, (argv, done.stderr)
    assert not (room / "data" / "coldmemory").exists()


def test_fast_hook_hands_the_resolved_store_to_the_watcher(room, monkeypatch):
    active_store.save(room / "saved")
    seen = []
    monkeypatch.setattr(sys, "argv", ["fast_hook.py", "--scope", "private"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "stdin", Namespace(buffer=io.BytesIO(b"{}")))
    monkeypatch.setattr(fast_hook, "run_in_process", lambda argv, raw, *_: seen.append(argv) or 0)
    assert fast_hook.main() == 0
    monkeypatch.setattr(sys, "argv", ["fast_hook.py", f"--store={room / 'flag'}"])
    monkeypatch.setattr(sys, "stdin", Namespace(buffer=io.BytesIO(b"{}")))
    assert fast_hook.main() == 0
    assert seen == [["--store", str(room / "saved"), "--scope", "private"], [f"--store={room / 'flag'}"]]


def test_init_dry_run_does_not_save(room):
    done = _run("init", str(room / "notes"), "--store", str(room / "custom"), "--dry-run")
    assert done.returncode == 0, done.stderr
    assert active_store.saved_store() is None


def test_connect_saves_only_when_applied(room):
    store = room / "custom"
    (room / "home" / ".claude").mkdir()
    args = Namespace(store=str(store), notes=str(room / "notes"), client=["claude"], apply=False, json=True)
    connect_cmd.run(args, stdout=io.StringIO())
    assert active_store.saved_store() is None
    args.apply = True
    assert connect_cmd.run(args, stdout=io.StringIO()) == 0
    assert active_store.saved_store() == str(store)
    Path(active_store.pointer_path()).unlink()
    assert connect_cmd.run(args, stdout=io.StringIO()) == 0
    assert active_store.saved_store() == str(store)


def test_continuous_watch_saves_the_store_and_one_shot_does_not(room):
    store = room / "custom"
    ledger.decide(ledger.book(store, "private"), "deploy-day", "Deploy on Thursday.")
    store.chmod(0o700)
    def stop(_seconds):
        raise KeyboardInterrupt

    assert watch_cmd.run(_watch_args(str(store), once=True), stdout=io.StringIO()) == 0
    assert active_store.saved_store() is None
    assert watch_cmd.run(_watch_args(str(store)), stdout=io.StringIO(), sleep_fn=stop) == 0
    assert active_store.saved_store() == str(store)


def test_watch_without_a_flag_keeps_owner_memory_on_for_the_saved_store(room):
    store = room / "custom"
    active_store.save(store)
    settings = watch_cmd._owner_memory_settings
    assert settings(_watch_args(), store, room / "home", os.environ)["folder"] == ledger.book(store, "private")
    assert settings(_watch_args(str(store)), store, room / "home", os.environ) is None


def test_install_service_saves_the_store_unless_dry_run(room):
    store = room / "custom"
    store.mkdir(mode=0o700)

    def install(**changes):
        out = io.StringIO()
        watch_service.install_service(
            _watch_args(install_service=True, json=True, **changes), home=room / "home", env=dict(os.environ),
            platform="linux", python="/usr/bin/python3", argv0="pytest", which=lambda name, path=None: f"/bin/{name}",
            runner=lambda *a, **k: subprocess.CompletedProcess(a, 0, "", ""), stdout=out)
        return json.loads(out.getvalue())["command"]

    assert "--owner-memory" not in install(store=str(store), dry_run=True)
    assert active_store.saved_store() is None
    install(store=str(store))
    assert active_store.saved_store() == str(store)
    command = install(dry_run=True)
    assert command[command.index("--store") + 1] == str(store) and "--owner-memory" in command


def test_rule_commands_take_the_saved_store(room, monkeypatch, capsys):
    active_store.save(room / "saved")
    for argv in (["retire", "--eid", "x"], ["undo-rule", "--rule-key", "x", "--eid", "x"]):
        monkeypatch.setattr(sys, "argv", ["coldmemory", *argv])
        with pytest.raises(SystemExit, match=str(room / "saved")):
            cli.main()
    seen = []
    monkeypatch.setattr("coldmemory.missed_hunt.learn_line",
                        lambda store, *rest: seen.append(store) or dict(topic_terms=[], path="p", line_lo=1))
    monkeypatch.setattr(sys, "argv", ["coldmemory", "learn-miss", "--prompt", "q", "--path", "p", "--line", "1"])
    cli.main()
    assert seen == [str(room / "saved")]
