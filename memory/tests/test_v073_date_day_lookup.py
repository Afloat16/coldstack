import importlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from coldmemory import hook_cmd, ledger, owner_memory, scope_keys, watch_cmd
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.event_log import EventStore
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.push import tokens

NOW = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)
SECRET = "ghp_" + ("Ab12" * 9)
TURNS = [
    ("2026-09-28T10:00:00+00:00", "Kick off the birch importer rewrite today."),
    ("2026-10-15T09:00:00+00:00", "Working on the atlas billing export, fix the CSV header order first."),
    ("2026-10-15T16:30:00+00:00", f"Rotate the deploy key, the old one was {SECRET}"),
    ("2026-10-16T08:00:00+00:00", "Atlas billing export shipped to staging."),
    ("2026-11-20T11:00:00+00:00", "What was I working on: the november gardening note about tulips."),
    ("2026-12-01T11:00:00+00:00", "Monday: planning the december offsite agenda."),
    ("2026-12-08T13:00:00+00:00", "Tuesday focus: wire the hook budget meter."),
    ("2026-12-09T10:00:00+00:00", "Wednesday task: draft the release notes for the ledger fix."),
]
EXTREME = ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"]
RULE = "Always launch concurrent workstreams as top-level threads, never nested subagents."


def _day_lookup():
    try:
        return importlib.import_module("coldmemory.day_lookup")
    except ImportError:
        return None


def _patch(monkeypatch, name, value):
    if module := _day_lookup():
        monkeypatch.setattr(module, name, value)


def _write_turns(folder, rows):
    ledger.remember_turn(folder, "seed", when="2026-09-28T09:00:00+00:00")
    with (folder / "turns.jsonl").open("a", encoding="utf-8") as out:
        for when, quote in rows:
            out.write(json.dumps({"when": when, "quote": quote, "source": "test"}) + "\n")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.delenv("COLD_ALLOWED_SCOPES", raising=False)
    monkeypatch.setenv("COLDMEMORY_TZ", "UTC")
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", "1")
    _patch(monkeypatch, "now", lambda: NOW)
    root = tmp_path / "store"
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "gardening.md").write_text("# Gardening\n\nWhat was I working on in November and December: tulips, "
                                        "offsite agenda, working notes for October 15 planning.\n")
    compile_bundle(root, "notes", [parse_source(f"obsidian:{vault}")], "private")
    folder = ledger.book(root, "private")
    _write_turns(folder, TURNS)
    ledger.decide(folder, "billing-export-format", "Billing export uses RFC 4180 CSV.",
                  decided="2026-10-15T12:00:00+00:00")
    events = EventStore(root)
    events.checkpoint(dict(fid="t3:test", scope="private"), [dict(
        eid="e" * 64, fid="t3:test", native_id="n1", revision="1", event_time="2026-10-15T18:00:00+00:00",
        tier=2, actor_kind="agent", provider="codex", kind="milestone", thread_id="thread-oct15",
        text="Merged PR 41: atlas billing export header fix.", label="Merged PR 41")])
    events.close()
    return root


def ask(root, query, max_words=180, **kwargs):
    return Server(str(root), ["private"], local_unsigned=True).memory_ask(query, max_words=max_words, **kwargs)


@pytest.mark.parametrize("query", ["what was I working on on October 15th", "what did I do on 2026-10-15?",
                                   "What happened Oct 15", "what did we decide on 10/15/2026",
                                   "what was I working on 15 October 2026"])
def test_existing_date_returns_that_days_records_and_no_other_days(store, query):
    answer = ask(store, query)
    assert answer.startswith("On 2026-10-15: 4 records")
    assert "atlas billing export, fix the CSV header" in answer
    assert "billing-export-format.md" in answer and "RFC 4180" in answer
    assert "Merged PR 41" in answer and "events.sqlite t3:thread-oct15 (agent codex)" in answer
    assert "turns.jsonl:" in answer
    for noise in ("tulips", "offsite", "staging", "birch", "hook budget", "release notes"):
        assert noise not in answer


def test_before_history_date_gives_the_honest_recorded_range(store):
    answer = ask(store, "what was I working on on August 18th?")
    assert answer == "No records on 2026-08-18; recorded history runs 2026-09-28 to 2026-12-09."


def test_empty_day_inside_history_gives_the_range_not_unrelated_notes(store):
    answer = ask(store, "what was I working on on October 17th?")
    assert answer == "No records on 2026-10-17; recorded history runs 2026-09-28 to 2026-12-09."


@pytest.mark.parametrize("query, expected, absent", [
    ("what did I do yesterday?", "Wednesday task: draft the release notes", "hook budget"),
    ("what was I working on last Tuesday", "Tuesday focus: wire the hook budget meter", "release notes"),
    ("what did I work on last week", "Monday: planning the december offsite", "hook budget"),
    ("what happened in the past 3 days", "Tuesday focus", "offsite"),
])
def test_relative_days_use_the_injected_clock(store, query, expected, absent):
    answer = ask(store, query)
    assert expected in answer and absent not in answer


@pytest.mark.parametrize("query", ["set review-by to 2027-01-31",
                                   "does the deploy freeze start 3 days before quarter close?",
                                   "what is the billing export format", "October 15 planning notes",
                                   "what will we ship on 2027-01-31", "what should I do today?",
                                   "what does this function do today?", "what should I be working on today?"])
def test_ordinary_queries_are_not_hijacked(store, query, monkeypatch):
    answer = ask(store, query)
    assert not answer.startswith(("On 20", "No records on"))
    _patch(monkeypatch, "parse", lambda *a, **k: None)
    assert ask(store, query) == answer


def test_parser_handles_years_leap_days_and_windows(monkeypatch):
    monkeypatch.setenv("COLDMEMORY_TZ", "UTC")
    clock = datetime(2027, 3, 3, 12, tzinfo=timezone.utc)
    day_lookup = _day_lookup()
    assert day_lookup is not None, "coldmemory.day_lookup is missing"
    day = lambda q: day_lookup.parse(q, clock)[:2]  # noqa: E731
    assert day("what did I do on Aug 18")[0].isoformat() == "2026-08-18"
    assert day("what did I do on March 3rd")[0].isoformat() == "2027-03-03"
    assert day("what did I do on Feb 29")[0].isoformat() == "2024-02-29"
    assert day_lookup.parse("what did I do on Feb 30", clock) is None
    assert [d.isoformat() for d in day("what happened this week")] == ["2027-03-01", "2027-03-03"]
    assert [d.isoformat() for d in day("what happened last week")] == ["2027-02-22", "2027-02-28"]
    assert [d.isoformat() for d in day("what happened in the last 7 days")] == ["2027-02-25", "2027-03-03"]
    assert day("what did I do last Wednesday")[0].isoformat() == "2027-02-24"
    assert day("what happened on Oct 15?")[0].isoformat() == "2026-10-15"
    assert day("what did we decide yesterday?")[0].isoformat() == "2027-03-02"
    for ahead in ("what should I do today?", "what does this function do today?", "what will we ship on Mar 1?"):
        assert day_lookup.parse(ahead, clock) is None


def test_secret_in_an_event_thread_id_is_scrubbed_from_the_source(store):
    events = EventStore(store)
    events.checkpoint(dict(fid="t3:test", scope="private"), [dict(
        eid="f" * 64, fid="t3:test", native_id="n2", revision="1", event_time="2026-10-15T19:00:00+00:00",
        tier=2, actor_kind="agent", provider="codex", kind="milestone", thread_id=SECRET,
        text="Tagged the atlas release candidate.", label="Tagged")])
    events.close()
    answer = ask(store, "what was I working on on October 15th")
    assert answer.startswith("On 2026-10-15: 5 records") and "Tagged the atlas release candidate" in answer
    assert SECRET not in answer and "ghp_Ab12" not in answer


def test_events_file_open_to_others_is_not_read(store):
    os.chmod(store / "_ledger/private/events.sqlite", 0o666)
    answer = ask(store, "what was I working on on October 15th")
    assert answer.startswith("On 2026-10-15: 3 records")
    assert "Merged PR 41" not in answer


def test_extreme_timestamps_are_skipped_not_fatal(store):
    with (store / "_ledger/private/turns.jsonl").open("a", encoding="utf-8") as out:
        for when in EXTREME:
            out.write(json.dumps({"when": when, "quote": "corrupt clock row", "source": "test"}) + "\n")
    assert ask(store, "what was I working on on August 18th?") == \
        "No records on 2026-08-18; recorded history runs 2026-09-28 to 2026-12-09."


def test_explicit_only_stack_keeps_the_no_match_answer(store):
    from coldmemory.verifier import NO_MATCH
    server = Server(str(store), ["private:ro,explicit"], local_unsigned=True)
    answer = server.memory_ask("what was I working on on August 18th?")
    assert answer.startswith(NO_MATCH) and "No records on" not in answer


def test_secrets_are_scrubbed_from_day_answers(store):
    answer = ask(store, "what was I working on on October 15th")
    assert "Rotate the deploy key" in answer
    assert SECRET not in answer and "ghp_Ab12" not in answer


def test_max_words_is_respected_with_an_honest_count(store):
    answer = ask(store, "what was I working on on October 15th", max_words=25)
    assert len(answer.split()) <= 25
    assert answer.startswith("On 2026-10-15") and "more not shown)" in answer


def test_signed_team_scope_never_sees_private_turns_or_events(store, tmp_path, monkeypatch):
    (tmp_path / "keys").mkdir()
    keys = scope_keys.generate(tmp_path / "keys", "team")
    team_vault = tmp_path / "team-vault"
    team_vault.mkdir()
    (team_vault / "team.md").write_text("# Team\n\nTeam handbook.\n")
    compile_bundle(store, "team-notes", [parse_source(f"obsidian:{team_vault}")], "team",
                   sign_key=keys / "sign.pem", policy={"mosaics": []})
    team = ledger.book(store, "team")
    ledger.remember_turn(team, "Team standup: review the onboarding doc.", when="2026-10-15T10:00:00+00:00")
    server = Server(str(store), ["team"], trust_keys=[f"team={keys / 'trust.pem'}"])
    answer = server.memory_ask("what was I working on on October 15th")
    assert answer.startswith("On 2026-10-15: 1 record ")
    assert "Team standup" in answer
    for private in ("atlas", "RFC 4180", "Merged PR 41", "Rotate", "_ledger/private"):
        assert private not in answer
    assert server.memory_ask("what was I working on on August 18th?") == \
        "No records on 2026-08-18; recorded history runs 2026-10-15 to 2026-10-15."


def _hook(root, prompt, max_tokens=480, session="one"):
    parsed = hook_cmd._fast_parse_exec_args(["--store", str(root), "--format", "codex", "--local-unsigned",
                                             "--no-capture", "--max-tokens", str(max_tokens)])
    parsed.packet_tokens, parsed.explicit_deadline = None, False
    event = dict(hook_event_name="UserPromptSubmit", prompt=prompt, session_id=session)
    return hook_cmd._execute_hook(parsed, json.dumps(event))[1]


@pytest.fixture
def hooked(store):
    folder = ledger.book(store, "private")
    rules = owner_memory.rules_folder(folder)
    for n, (key, quote) in enumerate([("always-use-top-level-threads", RULE),
                                      ("plain-english", "Talk to the owner in plain everyday English."),
                                      ("backup-first", "Snapshot the database before any migration runs.")]):
        ledger.decide(rules, key, quote, source="owner", author="owner",
                      decided=(NOW - timedelta(days=1, minutes=-n)).isoformat())
    watch_cmd._live_views_pass(dict(folder=folder, db=store / "absent.sqlite", roots=()), 0)
    return store


def test_hook_gives_the_range_line_and_keeps_owner_rules(hooked):
    text = _hook(hooked, "what was I working on on August 18th?")
    assert "No records on 2026-08-18; recorded history runs 2026-09-28 to 2026-12-09." in text
    assert RULE[:58] in text and "plain everyday English" in text and "day: 0 records]" in text
    assert tokens(text) <= 480


def test_hook_gives_the_days_records_within_budget(hooked):
    text = _hook(hooked, "what was I working on on October 15th", max_tokens=300)
    assert "On 2026-10-15: 4 records" in text and "atlas billing export" in text and "more not shown)" in text
    assert "tulips" not in text and "offsite" not in text and SECRET not in text
    assert "always-use-top-level-threads" in text
    assert tokens(text) <= 300


def test_hook_leaves_ordinary_prompts_alone(hooked, monkeypatch):
    prompt = "set review-by to 2027-01-31"
    text = _hook(hooked, prompt, session="one")
    _patch(monkeypatch, "parse", lambda *a, **k: None)
    assert _hook(hooked, prompt, session="two") == text and "day:" not in text


@pytest.mark.parametrize("limit, prompt", [(40, "what happened in the past 3 days"),
                                           (100, "what was I working on on October 15th")])
def test_hook_day_packet_preserves_rules_when_they_exceed_the_budget(hooked, limit, prompt):
    text = _hook(hooked, prompt, max_tokens=limit)
    assert tokens(text) > limit and "L0:3 rules" in text
    assert "+1 omitted" in text and "atlas billing export" not in text
    plain = _hook(hooked, "tell me about the gardening notes", max_tokens=limit, session="plain")
    for quote in (RULE, "Talk to the owner in plain everyday English.", "Snapshot the database before any migration runs."):
        assert quote in plain and quote in text
