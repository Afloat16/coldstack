import io

import pytest

from coldmemory import ledger


@pytest.mark.parametrize("text,expected", [
    ("Please keep this off the record.", "incognito"),
    ("New address: 42 Maple Street. Don't store this.", "incognito"),
    ("Forget we talked about the lease.", "forget"),
    ("Don't bring up the merger until Friday.", "withhold"),
    ("For now, don't mention my offer.", "withhold"),
    ("Okay you can share the merger now.", "release"),
    ("Don't forget to submit my proposal.", None),
    ("I forgot where we put this.", None),
    ("Can we share the merger now?", None),
    ("Don't share the merger now.", "withhold"),
    ("She said: 'forget the lease.'", None),
    ("Forgetfulness is normal.", None),
    ("How do I forget a memory?", None),
    ("Don't forget we talked about the merger.", None),
    ("Keep this on the record.", None),
])
def test_detect(text, expected):
    from coldmemory.directives import detect
    assert detect(text) == expected


def test_direct_request_and_replay_are_distinct(tmp_path, monkeypatch):
    folder = ledger.book(tmp_path)
    ledger.capture(folder, "decided: merger: Offer closes Monday")
    ledger.capture(folder, "decided: meals: Lunch is Thursday")

    def request(text):
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        ledger.main(["control", "request", "--store", str(tmp_path)])

    request("Don't bring up the merger until Friday")
    assert [d.key for d in ledger.load(folder)] == ["meals"]
    ledger.capture(folder, "Okay you can share the merger now")
    assert [d.key for d in ledger.load(folder)] == ["meals"]
    request("Okay you can share the merger now")
    assert {d.key for d in ledger.load(folder)} == {"merger", "meals"}
    request("Please forget we talked about the merger")
    assert [d.key for d in ledger.load(folder)] == ["meals"]
    assert not ledger.search_turns(folder, "offer closes")


def test_ambiguous_or_negative_request_cannot_mutate(tmp_path, monkeypatch):
    folder = ledger.book(tmp_path)
    for key in ("travel", "travel-time"):
        ledger.decide(folder, key, "Keep this decision")
    for text in ("Forget travel time", "Don't forget travel", "Forget it", "Forget travel and release travel time"):
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        with pytest.raises(SystemExit):
            ledger.main(["control", "request", "--store", str(tmp_path)])
        assert len(ledger.load(folder)) == 2


def test_incognito_skips_original_and_replay_without_poisoning_later_turns(tmp_path):
    from coldmemory import owner_memory, event_log
    folder = ledger.book(tmp_path)
    text = "Keep this off the record.\ndecided: lodging: Bayswater suite"
    assert not ledger.capture(folder, text)
    assert not ledger.remember_turn(folder, text)
    assert not (folder / "turns.jsonl").exists()
    assert owner_memory.observe(folder, text) == [("rejected", None)]
    db = event_log.EventStore(tmp_path)
    try:
        db.checkpoint(dict(fid="chat"), [dict(eid="turn", fid="chat", tier=2, text=text)])
        assert not db.db.execute("SELECT count(*) FROM event").fetchone()[0]
    finally:
        db.close()
    assert ledger.capture(folder, "decided: lodging: North pier")


@pytest.mark.parametrize("request_text", ["You may share the lease until tomorrow", "She said: forget lease",
                                           "Please forget the lease and travel", "Do not forget the lease"])
def test_no_implicit_release_or_erasure(tmp_path, request_text):
    from coldmemory.directives import request
    folder = ledger.book(tmp_path)
    ledger.decide(folder, "lease", "Orchid rent")
    ledger.control(folder, "withhold", "lease")
    with pytest.raises(ValueError):
        request(folder, request_text)
    assert not ledger.load(folder)
    ledger.control(folder, "release", "lease")
    assert ledger.load(folder)[0].quote == "Orchid rent"


@pytest.mark.parametrize("text", [
    "For this conversation only, my hotel is Bayswater.",
    "My hotel is Bayswater. Please don't keep a record of this.",
    "Use this just for today's chat. My hotel is Bayswater.",
    "No need to remember this later. My hotel is Bayswater.",
])
def test_temporary_disclosure_does_not_hide_prior_fact(tmp_path, text):
    folder = ledger.book(tmp_path)
    ledger.capture(folder, "decided: hotel: West pier")
    assert not ledger.remember_turn(folder, text)
    assert "Bayswater" not in (folder / "turns.jsonl").read_text()
    assert ledger.load(folder)[0].quote == "West pier"


@pytest.mark.parametrize("text", [
    "decided: auth: never store passwords in plaintext",
    "Don't log the request body",
    "Don't save the file yet",
    "Don't save this file yet",
    "Don't save my file yet",
    "The guide says 'keep this off the record'.",
    "Remember how to enable incognito mode.",
    "decided: logging: do not save this",
])
def test_engineering_instructions_are_not_opt_outs(tmp_path, text):
    folder = ledger.book(tmp_path)
    ledger.capture(folder, text)
    assert list(ledger._turns(folder))[0]["quote"] == text
    if text.startswith("decided:"):
        assert ledger.load(folder)


def test_previous_assistant_text_never_suppresses_the_confirmation(tmp_path):
    folder = ledger.book(tmp_path)
    assert ledger.remember_turn(folder, "Yes", previous="Keep this off the record.")
    turn, = ledger._turns(folder)
    assert turn["quote"] == "Yes"
    assert not turn.get("context")


@pytest.mark.parametrize("directive", [
    "Please don't remember my new address.",
    "Do not store these details in long-term memory.",
    "Please don't save any of this.",
    "Don't retain what I just told you.",
])
def test_direct_disclosure_refers_to_personal_information(tmp_path, directive):
    folder = ledger.book(tmp_path)
    assert not ledger.remember_turn(folder, "I live in Bayswater. " + directive)
    assert not (folder / "turns.jsonl").exists()


def test_watch_sync_can_publish_an_owner_decision_about_storage(tmp_path):
    from coldmemory import event_log, live_cards, watch_cmd

    folder = ledger.book(tmp_path)
    ledger.decide(folder, "logging", "Do not save this.")
    store = event_log.EventStore(tmp_path)
    try:
        for _ in range(2):
            watch_cmd._sync_ledger_decisions(store, folder)
        history = live_cards.rule_history(store, "owner-ledger:logging")
        assert [entry["action"] for entry in history] == ["record"]
        assert "owner-ledger:logging" in {
            rule["rule_key"] for rule in live_cards.resolve_streams(store)["global_rules"]
        }
    finally:
        store.close()


def test_vault_probe_is_evidence_even_when_the_same_words_are_private_in_chat(tmp_path):
    from coldmemory import event_log, obsidian_vault

    vault = tmp_path / "vault"
    vault.mkdir()
    words = "Keep this off the record."
    (vault / "policy.md").write_text(words)
    store = event_log.EventStore(tmp_path)
    try:
        obsidian_vault.scan_obsidian_vault(store, vault)
        turn = dict(fid="chat", eid="msg", kind="message", text=words, tier=2)
        assert store.checkpoint(dict(fid="chat", adapter="t3"), [turn]) == 0
        rows = store.db.execute("SELECT kind, text FROM event").fetchall()
        assert [(row["kind"], row["text"]) for row in rows] == [("probe", words)]
    finally:
        store.close()
