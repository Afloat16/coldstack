"""Unit and CLI integration tests for CM-7 multi-agent connect/init/snippet support."""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from coldmemory import hooks_snippet, init_cmd

ROOT = Path(__file__).resolve().parent.parent
BACKUP_NAME = re.compile(r"\.coldmemory-backup-\d{8}-\d{6}$")
ALL_CONNECT_CLIENTS = ("claude", "cursor", "codex", "windsurf", "t3code", "hermes", "openbot", "grokbot", "orca")


def _tree_hashes(root):
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _clean_env(home, tmp_dir, extra=None):
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("COLDMEMORY", "XDG_", "CODEX_", "HERMES_", "GROK_", "T3_"))
    }
    env.update(
        HOME=str(home),
        TMPDIR=str(tmp_dir),
        PYTHONPATH=str(ROOT),
        PYTHONDONTWRITEBYTECODE="1",
    )
    if extra:
        env.update(extra)
    return env


def _run_cli(argv, *, home, cwd, tmp_dir, extra_env=None):
    return subprocess.run(
        [sys.executable, "-m", "coldmemory", *argv],
        capture_output=True,
        text=True,
        env=_clean_env(home, tmp_dir, extra_env),
        cwd=cwd,
        timeout=120,
    )


def _make_notes(folder):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stack.md").write_text(
        "# Stack Rules\n\n## Decisions\n\n- Primary deploy window is Wednesday at 10am UTC.\n",
        encoding="utf-8",
    )
    return folder


def _parse_openbot_form(text):
    fields = [line.strip().split(": ", 1) for line in text.splitlines() if ": " in line]
    by_label = dict(fields)
    args = [value for label, value in fields if label.startswith("Argument ")]
    env = dict(
        zip(
            (v for label, v in fields if label.startswith("Environment variable ") and label.endswith(" key")),
            (v for label, v in fields if label.startswith("Environment variable ") and label.endswith(" value")),
        )
    )
    return {"command": by_label["Command to launch"], "args": args, "env": env}


def test_connect_t3code_autodetect_preview_apply_idempotent_and_safe(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    work.mkdir()
    tmp_dir.mkdir()

    userdata = home / ".t3" / "userdata"
    userdata.mkdir(parents=True)
    settings_path = userdata / "settings.json"
    original = {
        "theme": "light",
        "mcpServers": {
            "existing": {
                "command": "node",
                "args": ["server.js"],
                "env": {"SECRET": {"valueRedacted": True}},
            }
        },
    }
    settings_path.write_text(json.dumps(original, indent=2) + "\n", encoding="utf-8")
    before = _tree_hashes(home)

    # 1. Dry-run auto-detects t3code and writes nothing
    preview = _run_cli(["connect", "--json"], home=home, cwd=work, tmp_dir=tmp_dir)
    assert preview.returncode == 0, preview.stderr
    assert _tree_hashes(home) == before
    preview_data = json.loads(preview.stdout)
    assert preview_data["ok"] is True and preview_data["applied"] is False
    assert "t3code" in preview_data["detected"]
    t3_row = next(t for t in preview_data["tools"] if t["client"] == "t3code")
    assert t3_row["name"] == "T3 Code" and t3_row["status"] == "will wire"
    assert t3_row["files"][0]["status"] == "would update"

    # 2. --apply via alias t3-code backs up, wires safely, preserves other servers & valueRedacted secrets
    applied = _run_cli(["connect", "--client", "t3-code", "--apply", "--json"], home=home, cwd=work, tmp_dir=tmp_dir)
    assert applied.returncode == 0, applied.stderr
    applied_data = json.loads(applied.stdout)
    assert applied_data["ok"] is True and applied_data["wired"] == ["t3code"]
    assert applied_data["verification"]["ok"] is True
    assert len(applied_data["backups"]) == 1
    backup_path = Path(applied_data["backups"][0])
    assert BACKUP_NAME.search(backup_path.name) and stat.S_IMODE(backup_path.stat().st_mode) == 0o600
    assert json.loads(backup_path.read_text(encoding="utf-8")) == original

    wired = json.loads(settings_path.read_text(encoding="utf-8"))
    assert wired["theme"] == "light"
    assert wired["mcpServers"]["existing"] == original["mcpServers"]["existing"]
    assert "coldmemory" in wired["mcpServers"]
    assert "coldmemory.mcp_server" in wired["mcpServers"]["coldmemory"]["args"]

    # 3. Second --apply is idempotent (no new backup, file bytes unchanged)
    raw_after_first = settings_path.read_bytes()
    again = _run_cli(["connect", "--client", "t3_code", "--apply", "--json"], home=home, cwd=work, tmp_dir=tmp_dir)
    assert again.returncode == 0, again.stderr
    again_data = json.loads(again.stdout)
    assert again_data["backups"] == []
    assert again_data["tools"][0]["status"] == "already wired"
    assert settings_path.read_bytes() == raw_after_first

    # 4. Symlinked settings.json is refused without following
    target = tmp_path / "outside.json"
    target.write_text('{"keep": true}\n', encoding="utf-8")
    settings_path.unlink()
    settings_path.symlink_to(target)
    refused = _run_cli(["connect", "--client", "t3code", "--apply"], home=home, cwd=work, tmp_dir=tmp_dir)
    assert refused.returncode != 0
    assert "symlink" in refused.stderr
    assert target.read_text(encoding="utf-8") == '{"keep": true}\n'


@pytest.mark.parametrize("client,label", [("grokbot", "GrokBot"), ("orca", "Orca")])
def test_grokbot_and_orca_emit_copyable_stdio_mcp_without_fake_files(tmp_path, client, label):
    home = tmp_path / "home"
    work = tmp_path / "work"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    work.mkdir()
    tmp_dir.mkdir()
    store = tmp_path / "store"
    notes = _make_notes(work / "notes")

    # Never auto-detected (no invented config paths)
    assert client not in init_cmd.detect_clients(home=home, env={"HOME": str(home)}, which=lambda _: None)

    # 1. connect preview writes nothing and prints exact copyable MCP JSON + stdio command
    preview = _run_cli(
        ["connect", "--client", client, "--store", str(store), "--notes", str(notes), "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert preview.returncode == 0, preview.stderr
    assert not store.exists()
    assert list(home.iterdir()) == []
    pdata = json.loads(preview.stdout)
    assert pdata["ok"] is True and pdata["applied"] is False
    row = pdata["tools"][0]
    assert row["client"] == client and row["name"] == label
    assert row["status"] == "manual" and row["files"] == []
    joined = "\n".join(row["manual_steps"])
    assert '"mcpServers"' in joined and '"coldmemory"' in joined and "coldmemory mcp --store" in joined

    # 2. connect --apply builds store, runs live quote check, writes ZERO fake client config files
    applied = _run_cli(
        ["connect", "--client", client, "--store", str(store), "--notes", str(notes), "--apply", "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert applied.returncode == 0, applied.stderr
    adata = json.loads(applied.stdout)
    assert adata["ok"] is True and adata["applied"] is True
    assert adata["backups"] == [] and adata["wired"] == []
    assert adata["verification"]["ok"] is True and "Wednesday" in adata["verification"]["quote"]
    assert not (home / f".{client}").exists() and not (home / ".config" / client).exists()

    # 3. connect --apply twice is idempotent
    second = _run_cli(
        ["connect", "--client", client, "--store", str(store), "--apply", "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["backups"] == []

    # 4. init . --clients <client> --apply works and creates no fake client files
    init_store = tmp_path / "init-store"
    init_done = _run_cli(
        ["init", ".", "--store", str(init_store), "--clients", client, "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert init_done.returncode == 0, init_done.stderr
    assert f"[{client}]" in init_done.stdout and '"mcpServers"' in init_done.stdout
    assert "no local config file edited" in init_done.stdout
    assert not (home / f".{client}").exists()

    # 5. snippet <client> outputs valid stdio MCP JSON that actually boots and answers JSON-RPC ping
    snip = _run_cli(
        ["snippet", client, "--store", str(store), "--local-unsigned"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert snip.returncode == 0, snip.stderr
    server = json.loads(snip.stdout)["mcpServers"]["coldmemory"]
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    proc = subprocess.run(
        [server["command"], *server["args"]],
        input=ping,
        capture_output=True,
        text=True,
        env=os.environ | server["env"] | {"PYTHONDONTWRITEBYTECODE": "1"},
        cwd="/",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_openbot_preset_in_connect_init_and_snippet_launches_auto_save_mcp(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    work.mkdir()
    tmp_dir.mkdir()
    notes = _make_notes(work / "notes")
    store = tmp_path / "openbot-store"

    # 1. connect --preset openbot preview writes nothing and preserves --preset in apply_command
    preview = _run_cli(
        ["connect", "--preset", "openbot", "--store", str(store), "--notes", str(notes), "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert preview.returncode == 0, preview.stderr
    assert not store.exists()
    pdata = json.loads(preview.stdout)
    assert pdata["ok"] is True and pdata["applied"] is False
    assert "--preset openbot" in pdata["apply_command"] and pdata["apply_command"].endswith("--apply")
    row = pdata["tools"][0]
    assert row["client"] == "openbot" and row["status"] == "manual"
    steps = "\n".join(row["manual_steps"])
    assert "--preset" in steps and "openbot" in steps and "coldmemory mcp --preset openbot" in steps

    # 2. connect --preset openbot --apply ensures store, verifies live quote, and is idempotent
    applied = _run_cli(
        ["connect", "--preset", "openbot", "--store", str(store), "--notes", str(notes), "--apply", "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert applied.returncode == 0, applied.stderr
    adata = json.loads(applied.stdout)
    assert adata["ok"] is True and adata["verification"]["ok"] is True
    again = _run_cli(
        ["connect", "--preset", "openbot", "--store", str(store), "--apply", "--json"],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert again.returncode == 0, again.stderr

    # 3. init . --preset openbot --apply selects openbot even when not auto-detected and is idempotent
    init_store = tmp_path / "init-openbot-store"
    init_preview = _run_cli(
        ["init", ".", "--preset", "openbot", "--store", str(init_store), "--dry-run"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert init_preview.returncode == 0, init_preview.stderr
    assert not init_store.exists()
    assert "[openbot]" in init_preview.stdout and "--preset openbot" in init_preview.stdout

    init_applied = _run_cli(
        ["init", ".", "--preset", "openbot", "--store", str(init_store), "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert init_applied.returncode == 0, init_applied.stderr
    assert "[openbot]" in init_applied.stdout and "memory_remember" in init_applied.stdout

    # 4. snippet openbot --preset openbot spawns MCP server with memory_ask + memory_remember
    snip = _run_cli(
        ["snippet", "openbot", "--preset", "openbot", "--store", str(store)],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert snip.returncode == 0, snip.stderr
    server = _parse_openbot_form(snip.stdout)
    assert "--preset" in server["args"] and "openbot" in server["args"]
    reqs = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "openbot", "version": "0"}}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
    )
    proc = subprocess.run(
        [server["command"], *server["args"]],
        input=reqs,
        capture_output=True,
        text=True,
        env=os.environ | server["env"] | {"PYTHONDONTWRITEBYTECODE": "1"},
        cwd="/",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["memory_ask", "memory_remember"]

    # 5. snippet rejects --preset openbot with signed/non-private scope or --hooks/--push
    bad_scope = _run_cli(
        ["snippet", "openbot", "--preset", "openbot", "--scope", "team", "--store", str(store)],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert bad_scope.returncode == 2
    bad_hermes = _run_cli(
        ["snippet", "hermes", "--preset", "openbot", "--store", str(store)],
        home=home, cwd=work, tmp_dir=tmp_dir,
    )
    assert bad_hermes.returncode == 2


def test_connect_and_init_dot_apply_all_nine_clients_idempotently(tmp_path):
    home = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    tmp_dir.mkdir()
    notes = _make_notes(tmp_path / "notes")
    store = tmp_path / "store"

    # Seed existing configs so backups, merging, and preservation are exercised for all auto-wired clients
    (home / ".claude").mkdir(parents=True)
    (home / ".claude.json").write_text('{"mcpServers": {"other": {"command": "other"}}}\n', encoding="utf-8")
    (home / ".claude/settings.json").write_text('{"model": "opus"}\n', encoding="utf-8")
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor/mcp.json").write_text('{"mcpServers": {"other": {"command": "other"}}}\n', encoding="utf-8")
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/config.toml").write_text('model = "gpt-test"\n', encoding="utf-8")
    (home / ".codeium/windsurf").mkdir(parents=True)
    (home / ".codeium/windsurf/mcp_config.json").write_text('{"mcpServers": {"other": {"command": "other"}}}\n', encoding="utf-8")
    (home / ".t3/userdata").mkdir(parents=True)
    (home / ".t3/userdata/settings.json").write_text('{"theme": "light"}\n', encoding="utf-8")
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes/config.yaml").write_text("memory:\n  provider: builtin\n", encoding="utf-8")

    # 1. init . --apply wires all 9 clients consistently
    clients_csv = ",".join(ALL_CONNECT_CLIENTS)
    first_init = _run_cli(
        ["init", ".", "--store", str(store), "--clients", clients_csv, "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert first_init.returncode == 0, first_init.stderr
    for client in ALL_CONNECT_CLIENTS:
        assert f"[{client}]" in first_init.stdout

    # Verify files written cleanly and preserved existing entries
    assert "coldmemory" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert "other" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert "coldmemory" in json.loads((home / ".cursor/mcp.json").read_text())["mcpServers"]
    assert "coldmemory" in json.loads((home / ".codeium/windsurf/mcp_config.json").read_text())["mcpServers"]
    assert "coldmemory" in json.loads((home / ".t3/userdata/settings.json").read_text())["mcpServers"]
    assert "coldmemory" in tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]
    assert (home / ".hermes/plugins/coldmemory/plugin.yaml").is_file()

    # 2. Running connect --apply across the exact same 9 clients sees everything already wired (idempotent!)
    after_init = _tree_hashes(home)
    second_connect = _run_cli(
        ["connect", "--store", str(store), "--client", clients_csv, "--apply", "--json"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert second_connect.returncode == 0, second_connect.stderr
    cdata = json.loads(second_connect.stdout)
    assert cdata["ok"] is True and cdata["backups"] == []
    by_client = {t["client"]: t for t in cdata["tools"]}
    assert set(by_client) == set(ALL_CONNECT_CLIENTS)
    for auto_wired in ("claude", "cursor", "codex", "windsurf", "t3code", "hermes"):
        assert by_client[auto_wired]["status"] == "already wired"
    for manual in ("openbot", "grokbot", "orca"):
        assert by_client[manual]["status"] == "manual"
    # No config file changed on repeat run (ignore lock/active-store metadata)
    for rel in (
        ".claude.json",
        ".claude/settings.json",
        ".cursor/mcp.json",
        ".cursor/hooks.json",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".codeium/windsurf/mcp_config.json",
        ".t3/userdata/settings.json",
        ".hermes/plugins/coldmemory/plugin.yaml",
    ):
        assert _tree_hashes(home)[rel] == after_init[rel]


@pytest.mark.parametrize("bad_client", ["unknown-agent", "", "claude,", "grok"])
def test_invalid_client_handling_in_connect_and_init(tmp_path, bad_client):
    home = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    tmp_dir.mkdir()
    notes = _make_notes(tmp_path / "notes")

    # connect rejects every invalid client cleanly in both text and JSON modes
    res_json = _run_cli(["connect", "--client", bad_client, "--json"], home=home, cwd=notes, tmp_dir=tmp_dir)
    assert res_json.returncode == 1
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is False and "connect does not wire" in payload["error"]

    res_text = _run_cli(["connect", "--client", bad_client], home=home, cwd=notes, tmp_dir=tmp_dir)
    assert res_text.returncode != 0
    assert "connect does not wire" in res_text.stderr

    # init rejects truly unknown clients cleanly (grok is valid in init)
    if bad_client not in ("grok", "", "claude,"):
        init_bad = _run_cli(
            ["init", ".", "--store", str(tmp_path / "store"), "--clients", bad_client],
            home=home, cwd=notes, tmp_dir=tmp_dir,
        )
        assert init_bad.returncode != 0
        assert "unknown client" in init_bad.stderr
        assert "grokbot" in init_bad.stderr and "orca" in init_bad.stderr

    # hooks_snippet rejects unknown clients and unknown presets cleanly
    with pytest.raises(ValueError, match="unknown client"):
        hooks_snippet.snippet("not-a-client", tmp_path / "store", local_unsigned=True)
    with pytest.raises(ValueError, match="unknown preset"):
        hooks_snippet.server_config(tmp_path / "store", local_unsigned=True, preset="nope")


def test_t3code_refuses_symlinked_parent_directory_without_touching_target(tmp_path):
    home = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"
    outside = tmp_path / "outside-t3"
    home.mkdir()
    tmp_dir.mkdir()
    outside.mkdir()
    notes = _make_notes(tmp_path / "notes")
    (outside / "settings.json").write_text('{"keep": "real-t3"}\n', encoding="utf-8")
    before_outside = _tree_hashes(outside)

    (home / ".t3").mkdir()
    (home / ".t3" / "userdata").symlink_to(outside)

    # connect --client t3code --apply must refuse symlinked parent dir and never touch outside/
    conn = _run_cli(
        ["connect", "--client", "t3code", "--store", str(tmp_path / "cstore"), "--notes", str(notes), "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert conn.returncode != 0
    assert "symlink" in conn.stderr.lower()
    assert _tree_hashes(outside) == before_outside

    # init . --clients t3code --apply must also refuse symlinked parent dir and never touch outside/
    init_res = _run_cli(
        ["init", ".", "--store", str(tmp_path / "istore"), "--clients", "t3code", "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert init_res.returncode != 0
    assert "symlink" in init_res.stderr.lower()
    assert _tree_hashes(outside) == before_outside


def test_cli_aliases_repeated_client_flags_and_openbot_preset_consistency(tmp_path):
    home = tmp_path / "home"
    tmp_dir = tmp_path / "tmp"
    home.mkdir()
    tmp_dir.mkdir()
    notes = _make_notes(tmp_path / "notes")
    store = tmp_path / "store"

    # 1. snippet supports t3_code, t3code, t3-code, and --client flag form
    s_under = _run_cli(["snippet", "t3_code", "--store", str(store), "--local-unsigned"],
                       home=home, cwd=notes, tmp_dir=tmp_dir)
    s_flag = _run_cli(["snippet", "--client", "t3code", "--store", str(store), "--local-unsigned"],
                      home=home, cwd=notes, tmp_dir=tmp_dir)
    s_dash = _run_cli(["snippet", "--client", "t3-code", "--store", str(store), "--local-unsigned"],
                      home=home, cwd=notes, tmp_dir=tmp_dir)
    assert s_under.returncode == 0 and s_flag.returncode == 0 and s_dash.returncode == 0
    assert json.loads(s_under.stdout) == json.loads(s_flag.stdout)
    assert "coldmemory" in json.loads(s_flag.stdout)["mcpServers"]
    assert json.loads(s_dash.stdout)["name"] == "coldmemory"

    # Passing both positional and --client is rejected cleanly
    s_both = _run_cli(["snippet", "t3code", "--client", "t3code", "--store", str(store), "--local-unsigned"],
                      home=home, cwd=notes, tmp_dir=tmp_dir)
    assert s_both.returncode == 2

    # 2. init supports repeated --client flags without dropping earlier selections
    rep_init = _run_cli(
        ["init", ".", "--store", str(store), "--client", "claude", "--client", "codex", "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert rep_init.returncode == 0, rep_init.stderr
    assert "[claude]" in rep_init.stdout and "[codex]" in rep_init.stdout
    assert "coldmemory" in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert "coldmemory" in tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]

    # 3. init --preset openbot with explicit --clients codex includes BOTH codex and openbot preset
    preset_store = tmp_path / "preset-store"
    preset_init = _run_cli(
        ["init", ".", "--store", str(preset_store), "--preset", "openbot", "--clients", "codex", "--apply"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert preset_init.returncode == 0, preset_init.stderr
    assert "[codex]" in preset_init.stdout and "[openbot]" in preset_init.stdout
    assert "--preset openbot" in preset_init.stdout and "memory_remember" in preset_init.stdout

    # 4. init --preset openbot --clients none is explicitly rejected
    contradictory = _run_cli(
        ["init", ".", "--store", str(preset_store), "--preset", "openbot", "--clients", "none"],
        home=home, cwd=notes, tmp_dir=tmp_dir,
    )
    assert contradictory.returncode != 0
    assert "--preset openbot cannot be combined with --clients none" in contradictory.stderr


def test_in_process_connect_init_and_snippet_cover_new_agents(tmp_path):
    import argparse
    import io
    from coldmemory import connect_cmd

    home = tmp_path / "home"
    home.mkdir()
    (home / ".t3" / "userdata").mkdir(parents=True)
    (home / ".t3" / "userdata" / "settings.json").write_text('{"theme": "light"}\n', encoding="utf-8")
    notes = _make_notes(tmp_path / "notes")
    store = tmp_path / "store"
    env = {"HOME": str(home), "PATH": ""}

    # connect_cmd in-process: t3code, grokbot, orca, openbot preset, and invalid client
    out = io.StringIO()
    args = argparse.Namespace(
        apply=True,
        client=["t3-code,grokbot", "orca"],
        store=str(store),
        notes=str(notes),
        preset="openbot",
        json=True,
    )
    assert connect_cmd.run(args, home=home, env=env, which=lambda *a, **k: None, stdout=out) == 0
    payload = json.loads(out.getvalue())
    assert payload["ok"] is True and payload["wired"] == ["t3code"]
    assert {t["client"] for t in payload["tools"]} == {"t3code", "grokbot", "orca", "openbot"}

    # init_cmd in-process: repeated client list normalization and --preset openbot
    assert init_cmd._normalize_clients_arg(["claude", "t3_code"]) == "claude,t3_code"
    init_out = io.StringIO()
    init_args = argparse.Namespace(
        vault=[str(notes)],
        store=str(tmp_path / "init-store"),
        id=None,
        force=False,
        clients=["grokbot", "orca"],
        apply=True,
        dry_run=False,
        query=None,
        preset="openbot",
        no_hooks=False,
        sessions=False,
        sessions_out=None,
        notion=False,
        notion_out=None,
        notion_token_env=None,
        notion_database_id=None,
        obsidian=False,
    )
    assert init_cmd.run(init_args, home=home, env=env, which=lambda *a, **k: None, stdout=init_out, stderr=io.StringIO()) == 0
    assert "[grokbot]" in init_out.getvalue() and "[orca]" in init_out.getvalue() and "[openbot]" in init_out.getvalue()

    # hooks_snippet in-process: t3_code alias, grokbot, orca, and --preset openbot
    assert "coldmemory" in json.loads(hooks_snippet.snippet("t3_code", store, local_unsigned=True))["mcpServers"]
    assert "coldmemory" in json.loads(hooks_snippet.snippet("grokbot", store, local_unsigned=True))["mcpServers"]
    assert "coldmemory" in json.loads(hooks_snippet.snippet("orca", store, local_unsigned=True))["mcpServers"]
    ob_form = hooks_snippet.snippet("openbot", store, preset="openbot")
    assert "--preset" in ob_form and "openbot" in ob_form
