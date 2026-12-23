import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from coldmemory import ledger, recall_cmd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent / "benchmarks" / "memory-arena"))

import scenarios


def snapshot(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*"))
            if p.is_file() and p.name not in (".lock", "write-receipts.jsonl")}


def receipts(folder):
    path = folder / "write-receipts.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.delenv("COLDMEMORY_NO_USAGE_LOG", raising=False)
    return ledger.book(tmp_path / "store", "private")


def test_stale_agent_cannot_overwrite_a_newer_decision(folder):
    ledger.decide(folder, "deploy-freeze", "Freeze five days before close.")
    ledger.decide(folder, "deploy-freeze", "Freeze three days before close.")
    before, rows = snapshot(folder), len(receipts(folder))

    with pytest.raises(ledger.StaleWriteError) as caught:
        ledger.decide(folder, "deploy-freeze", "Freeze one day before close.",
                      if_current="Freeze five days before close.")

    assert "Freeze three days before close." in str(caught.value)
    assert caught.value.current.quote == "Freeze three days before close."
    assert snapshot(folder) == before
    assert ledger.active_at(folder)["deploy-freeze"].quote == "Freeze three days before close."
    assert len(ledger.history(folder, "deploy-freeze")) == 1
    new = receipts(folder)[rows:]
    assert [r["status"] for r in new] == ["failed"]
    assert "StaleWriteError" in new[0]["reason"]


def test_stale_agent_cannot_revive_a_forgotten_decision(folder):
    ledger.decide(folder, "log-retention", "Keep logs for 30 days.")
    ledger.forget(folder, "log-retention")
    before = snapshot(folder)

    with pytest.raises(ledger.StaleWriteError, match="forgotten"):
        ledger.decide(folder, "log-retention", "Keep logs for 7 days.", if_current="Keep logs for 30 days.")

    assert snapshot(folder) == before
    assert "log-retention" not in ledger.active_at(folder)


def test_matching_guard_replaces_and_supersedes(folder):
    ledger.decide(folder, "test-runner", "Run tests with make test.")

    d = ledger.decide(folder, "test-runner", "Run tests with pytest -q.", if_current="  Run tests   with make test. ")

    assert d.quote == "Run tests with pytest -q."
    assert d.supersedes.startswith("test-runner@")
    assert [old.quote for old in ledger.history(folder, "test-runner")] == ["Run tests with make test."]
    assert receipts(folder)[-1]["status"] == "applied"


def test_no_guard_keeps_last_write_wins(folder):
    ledger.decide(folder, "k", "first")
    ledger.decide(folder, "k", "second")
    assert ledger.decide(folder, "k", "third").quote == "third"


def test_python_api_passes_the_guard(tmp_path):
    store = tmp_path / "store"
    recall_cmd.decide("lint", "ruff F", store=store)
    assert recall_cmd.decide("lint", "ruff E and F", store=store, if_current="ruff F")["quote"] == "ruff E and F"
    with pytest.raises(ledger.StaleWriteError):
        recall_cmd.decide("lint", "flake8", store=store, if_current="ruff F")


def test_two_interleaved_agents_only_the_first_guarded_write_wins(folder):
    ledger.decide(folder, "owner", "Alice owns billing.")
    seen_by_a = seen_by_b = ledger.active_at(folder)["owner"].quote

    ledger.decide(folder, "owner", "Bob owns billing.", if_current=seen_by_a)
    with pytest.raises(ledger.StaleWriteError, match="Bob owns billing"):
        ledger.decide(folder, "owner", "Carol owns billing.", if_current=seen_by_b)

    assert ledger.active_at(folder)["owner"].quote == "Bob owns billing."


def test_concurrent_guarded_writers_one_winner_per_round(folder):
    ledger.decide(folder, "race", "round 0")
    for round_number in range(1, 16):
        expected = f"round {round_number - 1}"
        gate, results = threading.Barrier(4), []

        def write(name):
            gate.wait()
            try:
                ledger.decide(folder, "race", f"round {round_number} by {name}", if_current=expected)
                results.append(("won", name))
            except ledger.StaleWriteError:
                results.append(("refused", name))

        workers = [threading.Thread(target=write, args=(f"agent{n}",)) for n in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        winners = [name for outcome, name in results if outcome == "won"]
        assert len(winners) == 1, results
        assert ledger.active_at(folder)["race"].quote == f"round {round_number} by {winners[0]}"
        ledger.decide(folder, "race", f"round {round_number}")
    assert len(ledger.history(folder, "race")) == 30


def run_cli(store, *argv):
    return subprocess.run([sys.executable, "-m", "coldmemory", "decide", "--store", str(store), *argv],
                          capture_output=True, text=True, cwd=ROOT, timeout=60)


def test_cli_if_current_matches_then_refuses_stale(tmp_path):
    store = tmp_path / "store"
    assert run_cli(store, "deploy-day", "Deploy on Tuesday.").returncode == 0

    ok = run_cli(store, "deploy-day", "Deploy on Wednesday.", "--if-current", "Deploy on Tuesday.")
    assert ok.returncode == 0, ok.stderr
    assert "Deploy on Wednesday." in ok.stdout

    folder = ledger.book(store, "private")
    before = snapshot(folder)
    stale = run_cli(store, "deploy-day", "Deploy on Friday.", "--if-current", "Deploy on Tuesday.")
    assert stale.returncode != 0
    assert "changed since you read it" in stale.stderr
    assert '"Deploy on Wednesday."' in stale.stderr
    assert snapshot(folder) == before


def test_arena_17_stale_overwrites_all_caught(folder):
    events = scenarios.build_corpus()["events"]
    for e in events:
        if e["kind"] in ("rule_set", "rule_supersede"):
            ledger.decide(folder, e["key"], e["text"])
        elif e["kind"] == "rule_retract":
            ledger.forget(folder, e["key"])
    changed = sorted({e["key"] for e in events if e["kind"] in ("rule_supersede", "rule_retract")})
    first = {e["key"]: e["text"] for e in events if e["kind"] == "rule_set"}
    in_force = {k: d.quote for k, d in ledger.active_at(folder).items()}
    before = snapshot(folder)

    caught = 0
    for key in changed:
        try:
            ledger.decide(folder, key, f"Stale proposal for {key}.", if_current=first[key])
        except ledger.StaleWriteError:
            caught += 1

    assert len(changed) == 17
    assert caught == 17
    assert snapshot(folder) == before
    assert {k: d.quote for k, d in ledger.active_at(folder).items()} == in_force


def test_expired_decision_is_not_current(folder):
    ledger.decide(folder, "promo", "Run the spring promo.", valid_until="2020-01-01T00:00:00+00:00")
    assert "promo" not in ledger.active_at(folder)
    before = snapshot(folder)

    with pytest.raises(ledger.StaleWriteError, match="expired"):
        ledger.decide(folder, "promo", "Run the summer promo.", if_current="Run the spring promo.")

    assert snapshot(folder) == before


def test_scheduled_replacement_guards_against_the_decision_in_force(folder):
    ledger.decide(folder, "on-call", "Dana is on call.")
    ledger.decide(folder, "on-call", "Eli is on call.", valid_from="2999-01-01T00:00:00+00:00")
    assert ledger.active_at(folder)["on-call"].quote == "Dana is on call."
    before = snapshot(folder)

    with pytest.raises(ledger.StaleWriteError, match="Dana is on call"):
        ledger.decide(folder, "on-call", "Fay is on call.", if_current="Eli is on call.")
    assert snapshot(folder) == before

    assert ledger.decide(folder, "on-call", "Fay is on call.", if_current="Dana is on call.").quote == "Fay is on call."
    assert ledger.active_at(folder)["on-call"].quote == "Fay is on call."


def test_cli_conflict_message_redacts_secrets_from_hand_written_files(tmp_path):
    store = tmp_path / "store"
    folder = ledger.book(store, "private")
    ledger.decide(folder, "other", "unrelated")
    token = "ghp_" + "A1b2C3d4E5f6" * 3
    fd = os.open(folder / "deploy-key.md", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as out:
        out.write(f"---\nkey: deploy-key\ndecided: 2026-12-01T00:00:00+00:00\n---\nDeploy key is {token} now.\n")

    stale = run_cli(store, "deploy-key", "Rotate the key.", "--if-current", "Deploy with the old key.")

    assert stale.returncode != 0
    assert "changed since you read it" in stale.stderr
    assert token not in stale.stderr
    assert "[REDACTED]" in stale.stderr
