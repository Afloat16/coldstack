import json

import pytest

from coldmemory import ledger, push
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.recall_cmd import recall


def record(store, text, *options):
    try:
        ledger.main(["decide", "--store", str(store), "brand-renewal", text, "--json", *options])
    except SystemExit as error:
        return error.code


def test_sourced_facts_stay_in_their_client_store(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COLDMEMORY_NO_USAGE_LOG", "1")
    clients = [("north", "Indigo", "approval-A.md:7", "2098-04-07"),
               ("south", "Vermilion", "approval-B.md:9", "2099-08-11")]
    for name, code, source, end in clients:
        notes = tmp_path / (name + "-notes")
        notes.mkdir()
        (notes / "guide.md").write_text("# Guide\n\nThe archive is local.")
        store = tmp_path / name
        compile_bundle(store, "notes", [parse_source(f"obsidian:{notes}")])
        assert record(store, f"Brand renewal code is {code}.", "--source", source, "--expires", end) is None
        row = json.loads(capsys.readouterr().out)
        assert row["source"] == source and row["valid_until"] == end + "T00:00:00+00:00"

    for own, other in (clients, clients[::-1]):
        store = tmp_path / own[0]
        server = Server(store, local_unsigned=True)
        query = "What is the brand renewal code?"
        for text in (server.memory_ask(query), server.memory_ask(query),
                     push.render_now(ledger.book(store, "private"))[0],
                     json.dumps(recall(query, store=store, local_unsigned=True)["decisions"])):
            assert all(value in text for value in own[1:]), text
            assert not any(value in text for value in other[1:]), text
        assert other[1] not in server.memory_ask(f"Is the brand renewal code {other[1]}?")


def test_expiry_is_exclusive_and_source_corrections_are_retained(tmp_path):
    folder = ledger.book(tmp_path, "private")
    args = (folder, "brand-renewal", "Brand renewal code is Indigo.")
    end = "2098-04-07T00:00:00Z"
    for source in ("draft.md:1", "approval.md:7", "approval.md:7"):
        ledger.decide(*args, source=source, valid_until=end)
    assert ledger.load(folder, "2098-04-06T23:59:59Z")[0].source == "approval.md:7"
    assert len(ledger.history(folder, "brand-renewal")) == 1
    assert not ledger.load(folder, end)


def test_expired_fact_is_absent_from_live_recall(tmp_path):
    assert record(tmp_path, "Brand renewal code is Indigo.", "--source", "old.md:5", "--expires", "2001-01-02") is None
    result = recall("brand renewal code", store=tmp_path, local_unsigned=True)
    assert not result["decisions"]
    assert "Indigo" not in result["raw_text"] and "old.md:5" not in result["raw_text"]


@pytest.mark.parametrize("options", [
    ["--expires", "2099-05-01"],
    ["--expires", "2099-05-01", "--source", "  "],
    ["--expires", "2099-02-29", "--source", "guide.md:1"],
    ["--expires", "2099-05-01", "--source", "guide.md:1", "--valid-until", "2099-05-01T12:00:00Z"],
])
def test_invalid_expiry_input_writes_no_fact(tmp_path, options):
    assert record(tmp_path, "Brand renewal code is Indigo.", *options)
    assert not ledger.load(ledger.book(tmp_path, "private"))


def test_corrected_source_reaches_an_active_session(tmp_path):
    folder = ledger.book(tmp_path, "private")
    state = push._load_state(tmp_path / "session.json")
    for source in ("draft.md:1", "signed.md:8"):
        ledger.decide(folder, "brand-renewal", "Brand renewal code is Indigo.", source=source,
                      decided="2026-01-01T12:00:00Z", valid_until="2098-04-07T00:00:00Z")
        if source == "draft.md:1":
            assert source in push.start(folder, state, False, owner=False)
    delta = push.turn(folder, state, "brand renewal", capture=False, owner=False)
    assert "signed.md:8" in delta and "2098-04-07" in delta and "draft.md:1" not in delta


@pytest.mark.parametrize("expires", [None, "2098-04-07T00:00:00Z"])
def test_history_does_not_call_replacement_time_expiry(tmp_path, expires, capsys):
    folder = ledger.book(tmp_path, "private")
    ledger.decide(folder, "brand", "First offer", source="plan.md:7", valid_until=expires,
                  decided="2025-01-01T00:00:00Z")
    ledger.decide(folder, "brand", "New offer", decided="2025-02-01T00:00:00Z")
    for args in (["history", "brand"], ["list", "--as-of", "2025-01-15T00:00:00Z"]):
        ledger.main([*args, "--store", str(tmp_path)])
        text = capsys.readouterr().out
        assert "First offer" in text and "expires: 2025-02" not in text


def test_prompt_after_tiny_start_keeps_fact_metadata(tmp_path):
    folder = ledger.book(tmp_path, "private")
    ledger.decide(folder, "brand-renewal", "Brand renewal code is Indigo.", source="plan.md:7",
                  valid_until="2098-04-07T00:00:00Z")
    state = push._load_state(tmp_path / "session.json")
    assert "Indigo" not in push.start(folder, state, False, budget=40, owner=False)
    text = push.turn(folder, state, "brand renewal", capture=False, owner=False)
    assert "Indigo" in text and "plan.md:7" in text and "2098-04-07" in text


def test_bounded_and_cartridge_recall_keep_expiry_and_source(tmp_path):
    from coldmemory.recall_cmd import _cartridge_evidence

    ledger.decide(ledger.book(tmp_path, "private"), "brand-renewal", "Brand renewal code is Indigo.",
                  source="approved offer from agency in campaign plan.md:7", valid_until="2098-04-07T00:00:00Z")
    result = recall("brand renewal", store=tmp_path, local_unsigned=True, max_words=40)
    for text in (result["raw_text"], _cartridge_evidence(result["decisions"], result["quotes"], 100)):
        assert "Indigo" in text and "plan.md:7" in text and "2098-04-07" in text


def test_scheduled_change_preserves_declared_expiry_until_handover(tmp_path):
    from coldmemory.recall_cmd import _cartridge_evidence

    folder = ledger.book(tmp_path, "private")
    ledger.decide(folder, "brand-renewal", "Brand renewal code is Indigo.", source="plan.md:7",
                  valid_until="2099-05-01T00:00:00Z")
    start = "2098-01-01T00:00:00+00:00"
    ledger.decide(folder, "brand-renewal", "Brand renewal code is Violet.", valid_from=start)
    result = recall("brand renewal", store=tmp_path, local_unsigned=True)
    for text in (push.render_now(folder)[0], result["raw_text"],
                 _cartridge_evidence(result["decisions"], result["quotes"], 100)):
        assert "Indigo" in text and "plan.md:7" in text and "expires: 2099-05-01" in text
        assert "Violet" not in text and "expires: 2098" not in text
    row, = result["decisions"]
    assert row["valid_until"] == start and row["declared_expiry"] == "2099-05-01T00:00:00+00:00"
    assert [d.quote for d in ledger.load(folder, start)] == ["Brand renewal code is Violet."]


def test_long_source_reports_budget_overflow_for_a_real_match(tmp_path):
    source = "approved " * 30 + "plan.md:7"
    ledger.decide(ledger.book(tmp_path, "private"), "brand-renewal", "Brand renewal code is Indigo.",
                  source=source, valid_until="2099-05-01T00:00:00Z")
    result = recall("brand renewal", store=tmp_path, local_unsigned=True, max_words=40)
    assert result["matched"] and result["decisions"][0]["source"] == source
    assert "word budget" in result["raw_text"] and len(result["raw_text"].split()) <= 40
    assert "no verified match" not in result["raw_text"].lower()


def test_decide_expires_recall_cli_utc(tmp_path, capsys):
    from coldmemory.__main__ import main

    store = ["--store", str(tmp_path)]
    try:
        main(["decide", *store, "brand-offer", "Indigo offer is 15% off.",
              "--source", "offers.md:12", "--expires", "2099-05-01"])
    except SystemExit as error:
        assert error.code == 0
    capsys.readouterr()
    main(["recall", *store, "Indigo offer"])
    text = capsys.readouterr().out
    assert "Indigo offer is 15% off." in text
    assert "[source: offers.md:12]" in text
    assert "[expires: 2099-05-01T00:00:00+00:00]" in text


def test_cli_expires_in_force_before_but_not_at_midnight_utc(tmp_path, capsys):
    from coldmemory.__main__ import main

    store = ["--store", str(tmp_path)]
    try:
        main(["decide", *store, "brand-offer", "Indigo offer is 15% off.",
              "--source", "offers.md:12", "--expires", "2099-05-01"])
    except SystemExit as error:
        assert error.code == 0
    capsys.readouterr()
    main(["decisions", *store, "--as-of", "2099-04-30T23:59:59Z"])
    assert "Indigo offer is 15% off." in capsys.readouterr().out
    main(["decisions", *store, "--as-of", "2099-05-01T00:00:00Z"])
    assert not capsys.readouterr().out.strip()
