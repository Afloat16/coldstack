"""Multiple sections can supply independently verified evidence in the same brief."""

import unicodedata

import pytest

from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server


@pytest.fixture
def library(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "handbook.md").write_text(
        "# Shift handbook\n\n## Dispatch\n\nA lantern signal starts the delivery.\n\n"
        "## Loading\n\nThe lantern signal authorizes the forklift.\n\n"
        "## Return\n\nRepeat the lantern signal at the gatehouse.\n\n"
        "## Lunch\n\nThe kitchen opens at noon.\n", encoding="utf-8")
    (notes / "radio.md").write_text("# Radio protocol\n\nConfirm the lantern signal by radio.\n", encoding="utf-8")
    (notes / "chat.md").write_text(
        "# Planning\n\n## User\n\nExplique o procedimento de migração\n\n"
        "## Assistant\n\nA janela começa domingo às oito.\n", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    compile_bundle(store, "manuals", [parse_source(f"obsidian:{notes}")])
    server = Server(str(store), ["private"], local_unsigned=True)
    engine = server.engines["manuals"]
    engine.refresh()
    try:
        yield server, engine
    finally:
        engine.close()


def test_several_sections_compete_with_other_notes(library):
    server, engine = library
    query = "lantern signal"
    hits, _ = engine.search(query, 4)
    assert {h.section[1] for h in hits} == {"Dispatch", "Loading", "Return", "Radio protocol"}
    assert {h.key for h in hits[:2]} == {"notes/handbook.md", "notes/radio.md"}
    listing = server.memory_locate(query, top_k=4)
    assert all(heading in listing for heading in ("Dispatch", "Loading", "Return", "Radio protocol"))
    brief = server.memory_ask(query)
    assert all(word in brief for word in ("forklift", "delivery", "gatehouse", "radio"))
    assert len(brief.split()) <= 180


@pytest.mark.parametrize("cap,expected", [(1, 1), (2, 2), (None, 3)])
def test_explicit_limit_survives_alternating_default_calls(library, cap, expected):
    _, engine = library
    for limit in (cap, "default", cap):
        kwargs = {} if limit == "default" else {"per_note": limit}
        hits, _ = engine.search("lantern signal", 8, **kwargs)
        assert sum(h.key.endswith("handbook.md") for h in hits) == (3 if limit == "default" else expected)


def test_shared_title_alone_does_not_fill_the_brief(library):
    _, engine = library
    hits, _ = engine.search("shift handbook", 8)
    assert len(hits) == 1


@pytest.mark.parametrize("query", ["procedimento de migracao", unicodedata.normalize("NFD", "procedimento de migração")])
def test_unpunctuated_prompt_cites_its_reply_within_budget(library, query):
    server, _ = library
    answer = server.memory_ask(query, max_words=100)
    assert "domingo às oito" in answer
    assert len(answer.split()) <= 100


def test_clipped_quote_cites_only_the_turn_still_visible(library):
    server, _ = library
    clipped = []
    for budget in range(36, 101):
        brief = server.memory_ask("procedimento de migracao", max_words=budget)
        if '  "Explique' in brief and "## Assistant" not in brief:
            clipped.append(brief)
    assert clipped
    assert all(":5 [current]" in brief for brief in clipped)


def test_locate_reply_respects_explicit_limits(library):
    _, engine = library
    for cap, expected in ((1, 1), (2, 2), (None, 2)):
        assert len(engine.locate("procedimento de migracao", per_note=cap).splitlines()) == expected
    assert engine.search('"procedimento de migração"', 3, per_note=0)[0] == []


def test_unrelated_turn_cannot_expand_the_query(tmp_path):
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "chat.md").write_text(
        "# Log\n\n## user\n\nThe generator needs a copper winding.\n\n## assistant\n\nAgreed.\n\n"
        "## user\n\nTopiary topiary topiary in the garden.\n\n## assistant\n\nBring shears.\n")
    for name in ("topiary", "library", "kitchen", "traffic"):
        (notes / f"{name}.md").write_text(f"# {name}\n\nWeekday opening hours.\n")
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    compile_bundle(store, "vault", [parse_source(f"obsidian:{notes}")])
    engine = Server(str(store), ["private"], local_unsigned=True).engines["vault"]
    try:
        engine.refresh()
        hits, _ = engine.search("copper generator winding", 8)
        assert [hit.key for hit in hits] == ["notes/chat.md"]
    finally:
        engine.close()
