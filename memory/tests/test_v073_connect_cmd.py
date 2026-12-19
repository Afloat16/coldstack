import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import speed

ROOT = Path(__file__).resolve().parent.parent
SIX = {'claude', 'cursor', 'codex', 'windsurf', 'hermes', 'openbot'}
OTHER_MCP = {'mcpServers': {'other': {'command': 'other-server', 'args': ['--flag']}}, 'theme': 'dark'}
CODEX_TOML = 'model = "gpt-test"\n\n[mcp_servers.other]\ncommand = "other-server"\n'
BACKUP_NAME = re.compile(r'\.coldmemory-backup-\d{8}-\d{6}$')


def install_six_tools(home):
    """Fake installs of all six tools, each with unrelated settings that connect must keep."""
    files = {
        '.claude.json': json.dumps(OTHER_MCP, indent=2) + '\n',
        '.claude/settings.json': json.dumps({'model': 'opus', 'permissions': {'allow': ['Bash(ls)']}}) + '\n',
        '.cursor/mcp.json': json.dumps(OTHER_MCP) + '\n',
        '.codex/config.toml': CODEX_TOML,
        '.codeium/windsurf/mcp_config.json': json.dumps(OTHER_MCP) + '\n',
        '.hermes/config.yaml': 'memory:\n  provider: builtin\nmodel: hermes-test\n',
        '.config/OpenBot/settings.json': json.dumps({'mcp': {'other': {'command': 'other-server'}}}) + '\n',
    }
    for rel, text in files.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
    return {rel: text.encode() for rel, text in files.items()}


def tree_hashes(home):
    return {str(p.relative_to(home)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(home.rglob('*')) if p.is_file()}


@pytest.fixture
def stranger(tmp_path):
    home = tmp_path / 'home'
    work = tmp_path / 'work'
    (tmp_path / 'tmp').mkdir()
    home.mkdir()
    work.mkdir()
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('COLDMEMORY', 'XDG_', 'CODEX_', 'HERMES_', 'T3_'))}
    env.update(HOME=str(home), TMPDIR=str(tmp_path / 'tmp'), PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE='1')

    def run(*argv):
        return subprocess.run([sys.executable, '-m', 'coldmemory', 'connect', *argv], capture_output=True, text=True,
                              env=env, cwd=work, timeout=120)

    return home, run


def test_dry_run_finds_all_six_tools_and_writes_nothing(stranger):
    home, run = stranger
    install_six_tools(home)
    before = tree_hashes(home)

    done = run()

    assert done.returncode == 0, done.stderr
    assert tree_hashes(home) == before
    for name in ('Claude Code', 'Cursor', 'Codex', 'Windsurf', 'Hermes', 'OpenBot'):
        assert f'[{name}]' in done.stdout
    assert 'T3 Code / Antigravity' in done.stdout
    assert '--tools memory_ask,memory_locate,memory_brief' in done.stdout
    assert 'nothing was written' in done.stdout
    assert 'connect --apply' in done.stdout
    assert str(home / '.cursor/mcp.json') in done.stdout
    assert not (home / '.local').exists()


def test_apply_backs_up_wires_and_shows_a_live_quote(stranger):
    home, run = stranger
    original = install_six_tools(home)

    done = run('--apply')

    assert done.returncode == 0, done.stderr
    store = home / '.local/share/coldmemory'
    assert stat.S_IMODE(store.stat().st_mode) == 0o700

    backups = [p for p in home.rglob('*') if BACKUP_NAME.search(p.name)]
    edited = ('.claude.json', '.claude/settings.json', '.cursor/mcp.json', '.codex/config.toml',
              '.codeium/windsurf/mcp_config.json')
    assert sorted(BACKUP_NAME.sub('', str(p.relative_to(home))) for p in backups) == sorted(edited)
    for backup in backups:
        rel = BACKUP_NAME.sub('', str(backup.relative_to(home)))
        assert backup.read_bytes() == original[rel]
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert str(backup) in done.stdout
    assert not list(home.rglob('*.coldmemory-bak-*'))

    for rel in ('.claude.json', '.cursor/mcp.json', '.codeium/windsurf/mcp_config.json'):
        config = json.loads((home / rel).read_text())
        assert config['mcpServers']['other'] == OTHER_MCP['mcpServers']['other']
        assert config['theme'] == 'dark'
        assert str(store) in config['mcpServers']['coldmemory']['args']
    settings = json.loads((home / '.claude/settings.json').read_text())
    assert settings['model'] == 'opus' and settings['permissions'] == {'allow': ['Bash(ls)']}
    assert 'coldmemory' in json.dumps(settings['hooks'])
    codex_text = (home / '.codex/config.toml').read_text()
    assert codex_text.startswith(CODEX_TOML)
    codex = tomllib.loads(codex_text)
    assert codex['model'] == 'gpt-test' and codex['mcp_servers']['other'] == {'command': 'other-server'}
    assert str(store) in codex['mcp_servers']['coldmemory']['args']
    assert (home / '.hermes/plugins/coldmemory/plugin.yaml').is_file()
    for untouched in ('.hermes/config.yaml', '.config/OpenBot/settings.json'):
        assert (home / untouched).read_bytes() == original[untouched]
    assert 'Name: coldmemory' in done.stdout

    cite = re.search(r'^  (\S+welcome\.md):(\d+)$', done.stdout, re.M)
    assert cite, done.stdout
    note = Path(cite.group(1))
    assert note == store / 'welcome/welcome.md'
    quoted = note.read_text().splitlines()[int(cite.group(2)) - 1]
    assert f'"{quoted}"' in done.stdout
    assert re.search(r'Live check passed in [\d.]+ ms', done.stdout)

    ask = subprocess.run([sys.executable, '-m', 'coldmemory', 'ask', '--store', str(store), 'welcome coldmemory'],
                         capture_output=True, text=True, timeout=120,
                         env={'HOME': str(home), 'PYTHONPATH': str(ROOT), 'PATH': os.environ['PATH'],
                              'PYTHONDONTWRITEBYTECODE': '1'})
    assert 'welcome.md' in ask.stdout and 'failed their checks' not in ask.stdout


@pytest.mark.parametrize('flags', [(), ('--apply',)])
def test_symlinked_config_is_refused_and_never_followed(stranger, flags, tmp_path):
    home, run = stranger
    (home / '.cursor').mkdir()
    target = tmp_path / 'elsewhere.json'
    target.write_text(json.dumps(OTHER_MCP))
    (home / '.cursor/mcp.json').symlink_to(target)
    before = target.read_bytes()

    done = run('--client', 'cursor', *flags)

    assert done.returncode != 0
    assert 'symlink' in done.stderr
    assert target.read_bytes() == before
    assert (home / '.cursor/mcp.json').is_symlink()
    assert sorted(p.name for p in (home / '.cursor').iterdir()) == ['mcp.json']
    assert sorted(p.name for p in tmp_path.iterdir() if BACKUP_NAME.search(p.name)) == []
    assert not (home / '.local').exists()


def test_json_output_schema(stranger):
    home, run = stranger
    install_six_tools(home)

    preview = json.loads(run('--json').stdout)
    assert preview['ok'] is True and preview['applied'] is False and preview['verification'] is None
    assert set(preview['detected']) == SIX and preview['wired'] == [] and preview['backups'] == []

    done = run('--apply', '--json')
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)
    assert result['ok'] is True and result['applied'] is True
    assert set(result['detected']) == SIX
    assert set(result['wired']) == SIX - {'openbot'}
    by_client = {tool['client']: tool for tool in result['tools']}
    assert set(by_client) == SIX
    assert by_client['openbot']['status'] == 'manual' and by_client['openbot']['manual_steps']
    assert by_client['cursor']['status'] == 'wired'
    assert {f['status'] for f in by_client['cursor']['files']} == {'updated', 'created'}
    assert len(result['backups']) == 5
    assert all(BACKUP_NAME.search(path) and Path(path).is_file() for path in result['backups'])
    check = result['verification']
    assert check['ok'] is True
    assert re.fullmatch(r'.+/welcome/welcome\.md:\d+', check['citation'])
    assert check['quote'] and check['query']
    speed.record("verification", check['latency_ms'])
    assert check['latency_ms'] > 0

    refused = run('--client', 'grok', '--json')
    assert refused.returncode == 1
    assert json.loads(refused.stdout)['ok'] is False


def test_connect_is_registered_and_runs_in_process(tmp_path, monkeypatch, capsys):
    import coldmemory.__main__ as cli

    with pytest.raises(SystemExit):
        cli.main(['--help'])
    assert re.search(r'^\s+connect\s', capsys.readouterr().out, re.M), 'coldmemory connect is not registered'

    from coldmemory import connect_cmd

    home = tmp_path / 'home'
    notes = tmp_path / 'notes'
    home.mkdir()
    notes.mkdir()
    (notes / 'deploys.md').write_text('# Deploys\n\n## Rules\n\n- Deploys ship on Tuesday after the smoke test.\n')
    original = install_six_tools(home)
    for key in ('XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_CONFIG_HOME', 'CODEX_HOME', 'HERMES_HOME', 'T3_HOME'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(home))
    env = dict(os.environ)

    def connect(**flags):
        args = argparse.Namespace(**{'apply': False, 'client': None, 'store': None, 'notes': None, 'json': True,
                                     **flags})
        out = io.StringIO()
        code = connect_cmd.run(args, home=home, env=env, which=lambda *a, **k: None, stdout=out)
        return code, json.loads(out.getvalue())

    before = tree_hashes(home)
    code, preview = connect(notes=str(notes))
    assert code == 0 and set(preview['detected']) == SIX
    assert tree_hashes(home) == before
    assert preview['apply_command'].endswith(f'connect --notes {notes} --apply')

    code, first = connect(notes=str(notes), apply=True, client=['claude', 'codex'])
    assert code == 0 and first['wired'] == ['claude', 'codex']
    assert first['verification']['citation'].startswith(str(notes / 'deploys.md') + ':')
    assert 'Tuesday' in first['verification']['quote']
    assert (home / '.cursor/mcp.json').read_bytes() == original['.cursor/mcp.json']
    assert len(first['backups']) == 3

    code, again = connect(apply=True, client=['claude-code', 'codex'])
    assert code == 0 and again['backups'] == []
    assert {tool['status'] for tool in again['tools']} == {'already wired'}
    assert not (home / '.local/share/coldmemory/welcome').exists()

    text = io.StringIO()
    args = argparse.Namespace(apply=True, client=['windsurf'], store=None, notes=None, json=False)
    assert connect_cmd.run(args, home=home, env=env, which=lambda *a, **k: None, stdout=text) == 0
    assert 'undo:   cp -p ' in text.getvalue() and 'Live check passed' in text.getvalue()

    with pytest.raises(ValueError, match='connect does not wire'):
        connect_cmd.run(argparse.Namespace(apply=False, client=['grok'], store=None, notes=None, json=False),
                        home=home, env=env, stdout=io.StringIO())

    empty = tmp_path / 'empty-home'
    empty.mkdir()
    out = io.StringIO()
    args = argparse.Namespace(apply=True, client=None, store=str(tmp_path / 'store'), notes=None, json=False)
    assert connect_cmd.run(args, home=empty, env={'HOME': str(empty)}, which=lambda *a, **k: None, stdout=out) == 1
    assert 'No supported AI coding tools were found' in out.getvalue()
    assert not (tmp_path / 'store').exists() and list(empty.iterdir()) == []


def test_live_check_error_after_apply_keeps_applied_and_backups(tmp_path, monkeypatch):
    from coldmemory import connect_cmd

    home = tmp_path / 'home'
    home.mkdir()
    install_six_tools(home)
    for key in ('XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_CONFIG_HOME', 'CODEX_HOME', 'HERMES_HOME', 'T3_HOME'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(home))

    def notes_folder_gone(store):
        raise OSError('notes folder is unavailable')

    monkeypatch.setattr(connect_cmd, '_live_check', notes_folder_gone)

    def connect(as_json):
        args = argparse.Namespace(apply=True, client=['cursor'] if as_json else ['windsurf'], store=None, notes=None,
                                  json=as_json)
        out = io.StringIO()
        code = connect_cmd.run(args, home=home, env=dict(os.environ), which=lambda *a, **k: None, stdout=out)
        return code, out.getvalue()

    code, raw = connect(as_json=True)
    result = json.loads(raw)
    assert code == 1 and result['ok'] is False and result['applied'] is True
    assert result['wired'] == ['cursor']
    assert result['verification']['ok'] is False
    assert 'notes folder is unavailable' in result['verification']['error']
    assert len(result['backups']) == 1 and Path(result['backups'][0]).is_file()
    assert 'coldmemory' in json.loads((home / '.cursor/mcp.json').read_text())['mcpServers']

    code, text = connect(as_json=False)
    backup = next(p for p in (home / '.codeium/windsurf').iterdir() if BACKUP_NAME.search(p.name))
    assert code == 1 and str(backup) in text
    assert 'Live check FAILED: notes folder is unavailable' in text


def test_backup_rename_failure_keeps_applied_and_original_backup(tmp_path, monkeypatch):
    from coldmemory import connect_cmd

    home = tmp_path / 'home'
    home.mkdir()
    install_six_tools(home)
    for key in ('XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME', 'XDG_CONFIG_HOME', 'CODEX_HOME', 'HERMES_HOME', 'T3_HOME'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('HOME', str(home))

    real_link = os.link

    def no_hardlink(src, dst, *args, **kwargs):
        if '.coldmemory-backup-' in str(dst):
            raise OSError(errno.EOPNOTSUPP, 'Operation not supported')
        return real_link(src, dst, *args, **kwargs)

    import errno
    monkeypatch.setattr(os, 'link', no_hardlink)

    out = io.StringIO()
    args = argparse.Namespace(apply=True, client=['cursor'], store=None, notes=None, json=True)
    code = connect_cmd.run(args, home=home, env=dict(os.environ), which=lambda *a, **k: None, stdout=out)
    result = json.loads(out.getvalue())
    assert code == 0 and result['ok'] is True and result['applied'] is True
    assert result['wired'] == ['cursor']
    assert len(result['backups']) == 1
    backup = Path(result['backups'][0])
    assert backup.is_file() and '.coldmemory-bak-' in backup.name
    assert 'coldmemory' in json.loads((home / '.cursor/mcp.json').read_text())['mcpServers']
