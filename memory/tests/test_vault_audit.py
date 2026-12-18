import json
from datetime import datetime, timezone

import pytest

from coldmemory import cartridge_spec, ingest, mcp_server, vault_audit
from coldmemory.__main__ import main
from coldmemory.recall_cmd import recall


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "old.md").write_bytes(b"---\r\ntopic: Atlas\r\n---\r\n\r\nDecision: Enable cobalt caching.\r\n")
    (root / "new.md").write_text("# Atlas\nDecision: Disable cobalt caching.\n")
    return root


def test_exact_lines_and_stale_metadata(vault, capsys):
    (vault / "expired.md").write_text("---\nexpires: 2000-01-01\n---\n# Atlas\nDecision: Old\n")
    (vault / "retired.md").write_text("---\ntopic: Atlas\nstatus: reversed\n---\nDecision: Older\n")
    before = {p: p.read_bytes() for p in vault.iterdir()}
    main(["audit", str(vault), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["scanned"] == 4
    assert report["findings"] == [
        {"kind": "stale", "reason": "expires", "cites": ["expired.md:2"]},
        {"kind": "stale", "reason": "status", "cites": ["retired.md:3"]},
        {"kind": "contradiction", "topic": "atlas", "field": "decision", "cites": ["new.md:2", "old.md:5"]},
    ]
    assert before == {p: p.read_bytes() for p in vault.iterdir()}


def test_ignore_agreement_examples_other_topics_symlinks_and_future_expiry(vault):
    (vault / "new.md").write_text("# ATLAS\nDecision: enable  cobalt caching.\n~~~\nDecision: no\n~~~\n")
    (vault / "example.md").write_text("# Atlas\n```md\nDecision: no\n```\nExample: never\n")
    (vault / "other.md").write_text("---\nexpires: 2031-01-01\n---\n# Elsewhere\nDecision: no\n")
    (vault / "alias.md").symlink_to(vault / "old.md")
    report, _ = vault_audit.scan(vault, datetime(2030, 1, 1, tzinfo=timezone.utc))
    assert report == {"scanned": 4, "findings": [], "skipped": []}


def test_proposal_does_not_allow_same_value_or_unrelated_pair(vault):
    (vault / "same.md").write_text((vault / "old.md").read_text())
    for other in ("same.md", "../new.md", "old.md"):
        with pytest.raises(SystemExit, match="conflicting"):
            main(["audit", str(vault), "--propose", "old.md", other])


def test_recall_only_changes_for_owner_approved_pair(vault, capsys):
    store = vault.parent / "store"
    sources = [ingest.Source("obsidian", "vault", str(vault))]
    cartridge_spec.compile_bundle(store, "notes", sources, "private")
    server = mcp_server.Server(store, ["private"], local_unsigned=True)
    query = "Enable cobalt caching"
    before = server.memory_ask(query)
    assert "Enable cobalt" in before
    main(["audit", str(vault), "--propose", "old.md", "new.md"])
    proposal = capsys.readouterr().out
    assert server.memory_ask(query) == before
    (vault / vault_audit.APPROVALS).write_text(proposal)
    assert server.memory_ask(query) == before
    owner = store / vault_audit.APPROVALS
    owner.write_text(proposal)
    owner.chmod(0o644)
    assert server.memory_ask(query) == before
    owner.chmod(0o600)
    after = server.memory_ask(query)
    assert "Enable cobalt" not in after and "Disable cobalt" in after
    quotes = recall(query, store=store)["quotes"]
    assert quotes and all("Enable cobalt" not in q["quote"] for q in quotes)
    owner.unlink()
    assert server.memory_ask(query) == before
    owner.write_text(proposal)
    owner.chmod(0o600)
    (vault / "new.md").write_text("# Atlas\nDecision: Rethink cobalt caching.\n")
    assert "Enable cobalt" in server.memory_ask(query)


def test_bad_approval_rows_symlinks_and_cycles_do_not_retire_notes(vault):
    sources = [ingest.Source("obsidian", "vault", str(vault))]
    store = vault.parent / "store"
    store.mkdir()
    owner = store / vault_audit.APPROVALS
    _, row = vault_audit.scan(vault, propose=("old.md", "new.md"))
    _, reverse = vault_audit.scan(vault, propose=("new.md", "old.md"))
    owner.write_text(json.dumps(row) + "\n" + json.dumps(reverse))
    owner.chmod(0o600)
    assert not vault_audit.approvals(store, sources)
    owner.write_text("invalid\n" + json.dumps(dict(row, old=1)))
    assert not vault_audit.approvals(store, sources)
    planted = vault / "planted.json"
    planted.write_text(json.dumps(row))
    planted.chmod(0o600)
    owner.unlink()
    owner.symlink_to(planted)
    assert not vault_audit.approvals(store, sources)


def test_live_card_excludes_only_retired_evidence(vault, monkeypatch):
    from coldmemory import card_router

    spans = [dict(eid=name, source_path=str(vault / name)) for name in ("old.md", "new.md")]
    card = dict(spans=spans, slot_a=[], slot_b=[dict(eid=s["eid"]) for s in spans], slot_c=[])
    monkeypatch.setattr(card_router, "load_views", lambda *a, **kw: {"streams": {"one": card}})
    monkeypatch.setattr(card_router, "route_snapshot", lambda snapshot, *a, **kw: snapshot["streams"]["one"])
    result = card_router.route_prompt(vault, "cobalt", excluded_paths={str(vault / "old.md")})
    assert result["spans"] == spans[1:]
    assert result["slot_b"] == [{"eid": "new.md"}]


def test_cached_project_status_and_real_live_cards_follow_approval(vault):
    from coldmemory import init_cmd, zoom_map

    store = vault.parent / "store"
    old = vault / "old.md"
    old.write_text("---\nproject: harbor\ntopic: harbor\n---\nDecision: Enable harbor caching.\n"
                   "Harbor status: blocked by old cache.\nBlocker: old cache.\n")
    (vault / "new.md").write_text("---\nproject: harbor\ntopic: harbor\n---\nDecision: Disable harbor caching.\n")
    cartridge_spec.compile_bundle(store, "notes", [ingest.parse_source(f"obsidian:{vault}")], "private")
    assert init_cmd._build_live_cards(store, [vault])["hot_cards"]
    server = mcp_server.Server(store, local_unsigned=True)
    query = "where is harbor?"
    assert "old.md:5)" in server.memory_ask(query, max_words=500)
    assert "old cache" in server.memory_ask("Harbor status?")
    _, row = vault_audit.scan(vault, propose=("old.md", "new.md"))
    owner = store / vault_audit.APPROVALS
    owner.write_text(json.dumps(row))
    owner.chmod(0o600)
    engine = server._engines()["notes"]
    assert not zoom_map._collect(engine)
    assert "old cache" not in server.memory_ask("Harbor status?")
    after = server.memory_ask(query, max_words=500)
    assert "Enable harbor" not in after and "new.md:5)" in after
    old.write_text(old.read_text() + "\nChanged.\n")
    assert "Enable harbor" in server.memory_ask(query, max_words=500)
