"""A first-time stranger's mistakes end in one plain message and a clean exit code, never a traceback."""

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def room(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COLDMEMORY", "COLD_", "XDG_"))}
    env.update(HOME=str(home), XDG_DATA_HOME=str(home / ".local/share"), XDG_CONFIG_HOME=str(home / ".config"),
               PYTHONPATH=str(ROOT))
    (tmp_path / "afile").write_text("hi\n")
    (tmp_path / "adir").mkdir()
    (tmp_path / "bad.json").write_text("{bad")
    (tmp_path / "bin.md").write_bytes(b"\xff\xfe\x00binary")

    class Room:
        path, store = tmp_path, home / ".local/share/coldmemory"

        def popen(self, *argv, extra_env=(), **kw):
            return subprocess.Popen([sys.executable, "-m", "coldmemory", *argv], cwd=tmp_path, env={**env, **dict(extra_env)},
                                    text=True,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)

        def run(self, *argv, stdin=""):
            done = subprocess.run([sys.executable, "-m", "coldmemory", *argv], cwd=tmp_path, env=env, input=stdin,
                                  capture_output=True, text=True, timeout=120)
            assert "Traceback" not in done.stdout + done.stderr, done.stderr
            return done.returncode, done.stdout, done.stderr

        def index(self):
            notes = tmp_path / "notes"
            notes.mkdir(exist_ok=True)
            (notes / "deploy.md").write_text("# Deploys\n\nDeploys run on Fridays at 3pm.\n")
            code, out, err = self.run("init", str(notes), "--clients", "none", "--apply")
            assert code == 0, out + err

    return Room()


@pytest.mark.parametrize("typo, suggestion", [
    ("serach", "ask"), ("stats", "status"), ("qeury", "ask"), ("stauts", "status"), ("iint", "init"),
    ("list", "decisions"), ("record", "decide"), ("import", "migrate"), ("Ask", "ask"),
])
def test_unknown_command_suggests_the_right_one(room, typo, suggestion):
    code, out, err = room.run(typo, "foo")
    assert code == 2 and out == ""
    assert f"unknown command '{typo}'. Did you mean 'coldmemory {suggestion}'?" in err
    assert "coldmemory --help" in err and "invalid choice" not in err


def test_unknown_command_with_no_close_match_points_at_help(room):
    code, _, err = room.run("zzzzzzzz")
    assert code == 2 and "Did you mean" not in err and "See every command: coldmemory --help" in err


def test_help_alone_lists_commands(room):
    code, out, _ = room.run("help")
    assert code == 0 and "usage: coldmemory" in out and "ask" in out


def test_help_for_a_command_shows_its_options(room):
    code, out, _ = room.run("help", "ask")
    assert code == 0 and out.startswith("usage: coldmemory ask")


def test_help_for_a_typo_suggests_the_command(room):
    code, _, err = room.run("help", "serach")
    assert code == 2 and "Did you mean 'coldmemory ask'?" in err


def test_version_and_bare_command(room):
    assert room.run("--version")[1].startswith("coldmemory ")
    code, out, _ = room.run()
    assert code == 0 and out.startswith("Start here:")


@pytest.mark.parametrize("argv, command", [
    (("init", "--badflag"), "init"), (("watch", "notes"), "watch"), (("status", "--nope"), "status"),
])
def test_unknown_option_names_the_command(room, argv, command):
    code, out, err = room.run(*argv)
    assert code == 2 and out == ""
    assert f"coldmemory {command}: unknown option or argument: {argv[1]}" in err
    assert f"coldmemory {command} --help" in err and "{compile," not in err


def test_subcommand_usage_uses_the_real_command_names(room):
    for argv, prog in ((("decide",), "usage: coldmemory decide"), (("mcp", "--badflag"), "usage: coldmemory mcp")):
        code, _, err = room.run(*argv)
        assert code == 2 and prog in err and "coldmemory.ledger" not in err and "coldmemory.mcp_server" not in err


@pytest.mark.parametrize("query", ["", "   "])
def test_empty_question_shows_an_example(room, query):
    code, _, err = room.run("ask", query)
    assert code == 2 and 'coldmemory ask "When do deploys run?"' in err


@pytest.mark.parametrize("argv", [("ask", "hi"), ("status",), ("brief", "--scope", "private")])
def test_before_init_points_at_init(room, argv):
    code, out, err = room.run(*argv)
    assert code == 1 and "coldmemory init" in err and "trust-key" not in err and "denied" not in err


def test_damaged_index_file_says_rebuild_not_trust_key(room):
    room.index()
    (room.store / "notes" / "current.json").write_text("{bad json")
    for argv in (("ask", "deploys"), ("status",)):
        code, _, err = room.run(*argv)
        assert code == 1 and "is damaged" in err and "coldmemory init" in err and "trust-key" not in err


def test_init_missing_folder(room):
    code, _, err = room.run("init", "/nonexistent/notes")
    assert code == 1 and "folder not found" in err


def test_init_on_a_file(room):
    code, _, err = room.run("init", "afile")
    assert code == 1 and "not a file" in err


def test_store_flag_pointed_at_a_file_does_not_suggest_chmod(room):
    room.index()
    code, _, err = room.run("init", "notes", "--store", "afile", "--clients", "none")
    assert code == 1 and "afile is a file, not a folder" in err and "chmod" not in err
    code, out, _ = room.run("doctor", "--store", "afile")
    assert code == 1 and "is a file, not a folder" in out and "chmod" not in out


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder permissions")
def test_read_only_target_folder_is_plain_english(room):
    readonly = room.path / "ro"
    readonly.mkdir(mode=0o555)
    (room.path / "notes").mkdir()
    (room.path / "notes" / "a.md").write_text("# A\n\nhello\n")
    code, _, err = room.run("init", "notes", "--store", str(readonly / "store"), "--clients", "none")
    assert code == 1 and "permission denied for" in err and "[Errno" not in err


@pytest.mark.parametrize("argv", [
    ("queue", "--store", "/nonexistent/s", "--id", "x"),
    ("approve", "--store", "/nonexistent/s", "--id", "x", "1"),
    ("activate", "--store", "/nonexistent/s", "--id", "x"),
    ("audit", "/nonexistent/vault"),
])
def test_missing_paths_say_does_not_exist(room, argv):
    code, _, err = room.run(*argv)
    assert code == 1 and "does not exist; check the path" in err and "[Errno" not in err


def test_file_in_the_way_of_a_store(room):
    code, _, err = room.run("decide", "k", "text", "--store", "afile")
    assert code == 1 and "a file is in the way of" in err and "[Errno" not in err


def test_folder_passed_as_a_file(room):
    code, _, err = room.run("compile", "--store", "s", "--id", "x", "--source", "obsidian:adir", "--policy", "adir")
    assert code == 1 and "adir is a folder; pass a file path instead" in err and "[Errno" not in err


@pytest.mark.parametrize("policy, detail", [("bad.json", "Expecting property name"), ("bin.md", "utf-8")])
def test_corrupted_policy_file_names_the_file(room, policy, detail):
    code, _, err = room.run("compile", "--store", "s", "--id", "x", "--source", "obsidian:adir", "--policy", policy)
    assert code == 1 and f"--policy {policy} is not a valid UTF-8 JSON file" in err and detail in err


def test_binary_context_file_for_slim(room):
    code, _, err = room.run("slim", "bin.md")
    assert code == 1 and "bin.md is not UTF-8 text" in err


def test_folder_passed_to_slim(room):
    code, _, err = room.run("slim", "adir")
    assert code == 2 and "is a folder; pass the CLAUDE.md or AGENTS.md file inside it" in err


def test_file_passed_to_garden(room):
    code, _, err = room.run("garden", "afile")
    assert code == 1 and "afile is a file; pass the vault folder" in err


def test_malformed_trust_key(room):
    room.index()
    code, _, err = room.run("ask", "deploys", "--trust-key", "bogus")
    assert code == 1 and "needs the form SCOPE=PATH" in err and "Is a directory" not in err


def test_learn_miss_with_a_missing_note(room):
    room.index()
    code, _, err = room.run("learn-miss", "--store", str(room.store), "--prompt", "a", "--path", "/nonexistent/q.md", "--line", "1")
    assert code == 1 and "is not a file" in err and "has no line" not in err


@pytest.mark.parametrize("root", ["/nonexistent/sessions", "afile"])
def test_sessions_with_a_bad_folder_is_not_silent(room, root):
    code, out, err = room.run("sessions", root)
    assert code == 1 and "not a folder" in err and out == ""


def test_empty_piped_stdin_for_seen_links(room):
    room.index()
    code, _, err = room.run("seen-links", "--store", str(room.store), "--stdin", stdin="")
    assert code == 1 and "no URLs found on stdin" in err


def test_empty_piped_stdin_for_mcp_exits_cleanly(room):
    assert room.run("mcp", stdin="")[0] == 0


@pytest.mark.parametrize("port", ["99999", "abc"])
def test_hub_rejects_impossible_port(room, port):
    code, _, err = room.run("hub", "serve", "--store", "s", "--port", port)
    assert code == 2 and "is not a port; use a number from 0 to 65535" in err


def test_hub_busy_port(room):
    room.index()
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        tokens = dict(COLDMEMORY_HUB_OWNER_TOKEN="o" * 40, COLDMEMORY_HUB_AGENT_TOKEN="a" * 40)
        proc = room.popen("hub", "serve", "--store", str(room.store), "--port", str(port), extra_env=tokens)
        out, err = proc.communicate(timeout=60)
    assert "Traceback" not in out + err
    assert proc.returncode == 1 and "that port is already in use" in err


def _interrupt(room, *argv):
    proc = room.popen(*argv, stdin=subprocess.PIPE)
    try:
        if argv[0] == "watch":
            assert select.select([proc.stdout], [], [], 30)[0], "watch did not start"
            assert "ColdMemory watch started" in proc.stdout.readline()
        else:
            time.sleep(1.5)
        proc.send_signal(signal.SIGINT)
        out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert "Traceback" not in out + err and "KeyboardInterrupt" not in err
    return proc.returncode, out, err


def test_ctrl_c_while_mcp_waits_on_stdin(room):
    code, _, err = _interrupt(room, "mcp")
    assert code == 130 and err.strip().endswith("Stopped.")


def test_ctrl_c_while_seen_links_reads_stdin(room):
    room.index()
    code, _, err = _interrupt(room, "seen-links", "--store", str(room.store), "--stdin")
    assert code == 130 and err.strip().endswith("Stopped.")


def test_ctrl_c_in_watch_stops_cleanly(room):
    room.index()
    code, out, _ = _interrupt(room, "watch", "--interval", "0.2")
    assert code == 0 and "ColdMemory watch stopped" in out


def test_plain_error_covers_common_errnos():
    import errno
    from coldmemory import plain_error

    assert "already in use" in plain_error(OSError(errno.EADDRINUSE, "Address already in use"))
    assert "read-only" in plain_error(OSError(errno.EROFS, "Read-only file system", "/x"))
    assert "symlink" in plain_error(OSError(errno.ELOOP, "Too many levels of symbolic links", "/x"))
    assert "disk is full" in plain_error(OSError(errno.ENOSPC, "No space left on device", "/x"))
    assert "malformed" in plain_error(json.JSONDecodeError("Expecting value", "x", 0))
    assert plain_error(ValueError("plain words")) == "plain words"
