# ColdMemory - Automated Installation Guide (`llms-install.md`)

Use these exact steps when setting up ColdMemory as a local MCP server from an AI coding agent such as Cline. ColdMemory runs locally on CPU using only the Python 3.11+ standard library (`dependencies = []`, zero API keys).

## Step 1: Install `coldmemory` from PyPI

With `uv`:

```bash
uv tool install coldmemory
```

Fallback if `uv` is not installed (use a dedicated virtual environment on PEP 668 Linux systems, then either invoke `~/.local/share/coldmemory-venv/bin/coldmemory` directly or add `~/.local/share/coldmemory-venv/bin` to `PATH`):

```bash
python3 -m venv ~/.local/share/coldmemory-venv
~/.local/share/coldmemory-venv/bin/pip install coldmemory
export PATH="$HOME/.local/share/coldmemory-venv/bin:$PATH"
```

Run `coldmemory --version` to identify the installed release. To test a checkout, activate a new virtual environment and run `python -m pip install --no-deps ./memory` from the repository root instead. Use the same executable in the client.

## Step 2: Initialize a local `0700` store over the user's Markdown notes or repo

Ask the user for the path to their Markdown notes or documentation folder (example: `~/notes`), then run:

```bash
STORE="${XDG_DATA_HOME:-$HOME/.local/share}/coldmemory"
coldmemory init /path/to/notes --store "$STORE" --clients none
```

This leaves client settings alone, records the active store and creates a private `0700` store at `"$STORE"`. It builds the local SQLite + `mmap` index and verifies one live `file:line` citation from disk.

## Step 3: Add ColdMemory to Cline's MCP settings (`cline_mcp_settings.json`)

Print the exact JSON block for Cline (the single-tool schema measured 196 `o200k_base` tokens in compact JSON and 234 with default spacing):

```bash
coldmemory snippet cline --store "$STORE" --local-unsigned --tools memory_ask
```

For manual setup, merge the `coldmemory` entry into the existing `mcpServers` object. Substitute the absolute paths from `command -v coldmemory` and `echo "$STORE"`.

```json
{
  "mcpServers": {
    "coldmemory": {
      "command": "/absolute/path/to/coldmemory",
      "args": [
        "mcp",
        "--local-unsigned",
        "--tools",
        "memory_ask",
        "--store",
        "/path/to/coldmemory-store"
      ]
    }
  }
}
```

## Step 4: Verify health and live recall

```bash
coldmemory ask --store "$STORE" "a question about your notes"
coldmemory doctor --store "$STORE"
```

Expected output: `[OK]` for `python`, `git`, `store`, `bundles`, and `live_query` (exit code `0`).
