import json
import secrets
import subprocess
import sys
from pathlib import Path

from coldmemory.compact_cmd import compact
from coldmemory.mcp_server import TOOLS

PROJECT = Path(__file__).resolve().parents[1]
FAKE_TOKEN = "ghp_" + "A" * 36
sys.path.insert(0, str(PROJECT / "benchmarks"))
import compaction_retention_bench as bench  # noqa: E402

SESSION = """User: Set the api port to 8080.
Assistant: Maybe the retry limit is 3?
Assistant: retry limit = 5
User: Always run tests before pushing.
User: Never touch the prod database.
Assistant: Blocked on: staging credentials from ops.
Assistant: Blocked on: design sign-off for the onboarding screens.
Tool: port = 1234
User: Actually, the api port should be 9090.
User: Decision: we will ship behind a feature flag.
User: Final decision: the cache ttl is 30s
User: Update the cache ttl to 45s.
Assistant: Resolved: got the staging credentials.
User: Drop the rule about prod database.
"""


def test_keeps_current_values_and_prunes_superseded_ones():
    briefing, receipt = compact(SESSION)
    assert "- api port: 9090" in briefing and "8080" not in briefing
    assert "- cache ttl: 45s" in briefing and "30s" not in briefing
    assert "- retry limit: 5" in briefing and "3" not in briefing.split("## Current facts")[1]
    assert "1234" not in briefing
    assert receipt["stale_facts_pruned"] == 2 and receipt["facts_preserved"] == 3


def test_owner_rules_decisions_and_blockers():
    briefing, receipt = compact(SESSION)
    assert "- Always run tests before pushing" in briefing
    assert "prod database" not in briefing
    assert "- we will ship behind a feature flag" in briefing
    assert "design sign-off" in briefing and "staging credentials" not in briefing
    assert receipt["rules_preserved"] == 1 and receipt["decisions_preserved"] == 1 and receipt["blockers_open"] == 1


def test_jsonl_files_come_from_tool_calls_not_tool_output():
    rows = [{"type": "user", "message": {"role": "user", "content": "Set the log level to warn."}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Editing src/app.py now."},
                {"type": "tool_use", "id": "1", "name": "Edit", "input": {"file_path": "config/settings.toml"}}]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "1", "content": "see vendor/noise.py and x = 1"}]}},
            {"type": "response_item", "payload": {"type": "function_call", "arguments": "{\"cmd\": \"cat lib/c.go\"}"}},
            {"type": {"nested": "dict"}}]
    briefing, receipt = compact("\n".join(json.dumps(row) for row in rows) + "\n")
    assert "- log level: warn" in briefing
    assert all(f"- {path}" in briefing for path in ("src/app.py", "config/settings.toml", "lib/c.go"))
    assert "vendor/noise.py" not in briefing and receipt["files_touched"] == 3


def test_budget_is_strict_and_cuts_are_counted():
    text = "\n".join(f"User: Set the key{n} to value{n}." for n in range(200))
    briefing, receipt = compact(text, max_tokens=120)
    assert receipt["output_tokens"] <= 120
    assert receipt["facts_preserved"] + receipt["dropped_for_budget"]["Current facts"] == 200
    assert "- key199: value199" not in briefing and "- key0: value0" in briefing


def test_briefing_never_carries_credentials():
    password = secrets.token_hex(12)
    briefing, _ = compact(SESSION + f"User: Set the deploy token to {FAKE_TOKEN}.\nUser: DB_PASSWORD: {password}\n")
    assert FAKE_TOKEN not in briefing and password not in briefing and "- deploy token:" in briefing


def test_cli_writes_briefing_and_receipt(tmp_path):
    transcript, receipt = tmp_path / "session.md", tmp_path / "receipt.json"
    transcript.write_text(SESSION)
    done = subprocess.run([sys.executable, "-B", "-m", "coldmemory", "compact", str(transcript), "--json",
                           "--receipt", str(receipt), "--max-tokens", "500"],
                          capture_output=True, text=True, cwd=PROJECT, timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert "- api port: 9090" in out["briefing"] and json.loads(receipt.read_text()) == out["receipt"]
    missing = subprocess.run([sys.executable, "-B", "-m", "coldmemory", "compact", str(tmp_path / "nope.md")],
                             capture_output=True, text=True, cwd=PROJECT, timeout=60)
    assert missing.returncode == 1 and "no transcript" in missing.stderr


def test_benchmark_meets_its_targets_on_a_small_run():
    assert bench.main(["--count", "3", "--min-chars", "100000", "--max-chars", "150000"]) == 0


def test_mcp_tool_is_served_only_when_named(tmp_path):
    messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "coldmemory_compact_session", "arguments": {
                        "transcript": SESSION + f"User: Set the deploy token to {FAKE_TOKEN}.\n",
                        "max_tokens": 500}}}]
    store = tmp_path / "store"
    store.mkdir(mode=0o700)

    def serve(*tools):
        done = subprocess.run([sys.executable, "-B", "-m", "coldmemory", "mcp", "--local-unsigned", "--backend", "mock",
                               "--store", str(store), *tools], input="".join(json.dumps(m) + "\n" for m in messages),
                              capture_output=True, text=True, cwd=PROJECT, timeout=60)
        return [json.loads(line) for line in done.stdout.splitlines()]

    listed, called = serve("--tools", "memory_ask,coldmemory_compact_session")
    assert [t["name"] for t in listed["result"]["tools"]] == ["memory_ask", "coldmemory_compact_session"]
    text = called["result"]["content"][0]["text"]
    assert not called["result"]["isError"] and "- api port: 9090" in text and "8080" not in text
    assert FAKE_TOKEN not in text and "- deploy token:" in text
    receipt = json.loads(text.splitlines()[-1])
    assert receipt["stale_facts_pruned"] == 2 and isinstance(receipt["token_savings_pct"], float)
    listed, called = serve()
    assert [t["name"] for t in listed["result"]["tools"]] == [t["name"] for t in TOOLS]
    assert called["error"]["message"] == "unknown tool"
