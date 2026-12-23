import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from coldmemory import __main__ as cli
from coldmemory.verifier import NO_MATCH

ROOT = Path(__file__).resolve().parent.parent
TRUST_KEY_ERROR = "coldmemory: every active scope requires a --trust-key"


@pytest.fixture
def clean_room(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    for name in [k for k in os.environ if k.startswith(("COLDMEMORY", "COLD_", "XDG_"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local/share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.chdir(tmp_path)

    def run(*argv):
        try:
            cli.main(list(argv))
            code = 0
        except SystemExit as stop:
            code = stop.code or 0
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


@pytest.fixture
def indexed(clean_room, tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "team.md").write_text("# Team\n\nDana owns billing.\n")
    code, out, err = clean_room("init", str(notes), "--clients", "none", "--apply")
    assert code == 0, out + err
    return clean_room


def test_ask_and_status_before_init_point_at_init_not_trust_keys(clean_room):
    for argv in (("ask", "When do deploys run?"), ("status",)):
        code, out, err = clean_room(*argv)
        assert code == 1, (argv, code)
        assert err.strip() == cli.NO_STORE and out == ""
        assert "trust-key" not in err


def test_signed_and_non_private_scopes_still_demand_a_trust_key(clean_room):
    for argv in (("ask", "--require-signed", "q"), ("ask", "--scope", "public", "q"),
                 ("ask", "--scope", "private,public", "q"), ("status", "--require-signed"),
                 ("status", "--scope", "public")):
        code, out, err = clean_room(*argv)
        assert code == TRUST_KEY_ERROR, (argv, code)
        assert cli.NO_STORE not in out + err


def test_bare_coldmemory_prints_a_five_line_start_here_and_exits_zero(clean_room):
    code, out, err = clean_room()
    assert code == 0 and err == ""
    lines = out.splitlines()
    assert len(lines) == 5 and lines[0].startswith("Start here:")
    for line, word in zip(lines, ("demo", "init", "ask", "status", "--help")):
        assert f"coldmemory {word}" in line


def test_bare_coldmemory_subprocess_exits_zero():
    done = subprocess.run([sys.executable, "-m", "coldmemory"], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert done.returncode == 0 and done.stdout.startswith("Start here:") and done.stderr == ""


def test_empty_question_is_a_usage_error(clean_room):
    for query in ("", "   "):
        code, out, err = clean_room("ask", query)
        assert code == 2 and out == ""
        assert err.startswith("coldmemory ask needs a question")


def test_zero_hit_question_gets_one_tip_and_a_hit_gets_none(indexed):
    code, out, err = indexed("ask", "who is responsible for invoices")
    assert code == 0, out + err
    assert out.splitlines() == [NO_MATCH, cli.NO_MATCH_TIP]
    assert "Tip:" not in NO_MATCH
    code, out, err = indexed("ask", "Who owns billing?")
    assert code == 0 and "Dana owns billing." in out and "Tip:" not in out


def test_status_defaults_to_the_store_init_made(indexed):
    code, out, err = indexed("status")
    assert code == 0 and out.strip(), out + err


def test_handoff_copy_without_a_clipboard_still_prints_the_brief(indexed, tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from coldmemory import handoff_cmd

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 12, 0, tzinfo=tz or UTC)

    monkeypatch.setattr(handoff_cmd, "datetime", FixedDateTime)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    plain = indexed("handoff", "--no-git")
    code, out, err = indexed("handoff", "--no-git", "--copy")
    assert code == 0, err
    assert out == plain[1] and out.strip()
    assert err.strip() == "Could not copy to the clipboard; printed brief above."


def test_quickstart_and_package_description_work_for_stock_linux():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    quickstart = readme.split("## Quickstart", 1)[1].split("\n## ", 1)[0]
    for command in ("python3 -m venv .venv && . .venv/bin/activate && pip install coldmemory",
                    "pipx install coldmemory", "uv tool install coldmemory", "uvx coldmemory demo",
                    "brew install coldstack-dev/tap/coldmemory", "python3-venv"):
        assert command in quickstart
    assert "nothing else needed" not in quickstart
    description = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["description"]
    assert "local-first" not in description.lower()
    for name in ("README.md", "pyproject.toml", "coldmemory/__main__.py", "coldmemory/handoff_cmd.py"):
        assert chr(0x2014) not in (ROOT / name).read_text(encoding="utf-8")
