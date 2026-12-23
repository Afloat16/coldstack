import pytest

from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

EXAMPLES = [
    ("Copper", "Gate", "Gates", "Which ferry serves Copper Gate?", "Sunray", "Indigo"),
    ("Violet", "Gates", "Gate", "What ferry stops at Violet Gates?", "Osprey", "Thistle"),
    ("Birch", "Port", "Portal", "What's the ferry for Birch Port?", "Marigold", "Bison"),
    ("Sage", "Hall", "Hallow", "Name the ferry serving Sage Hall.", "Comet", "Garnet"),
    ("Amber", "Portal", "Port", "Which ferry calls at Amber Portal?", "Finch", "Cliff"),
]


@pytest.fixture
def ferries(tmp_path):
    root = tmp_path / "notes"
    root.mkdir()
    for place, target, other, _, right, wrong in EXAMPLES:
        for suffix, end, boat in [("", target, right), ("s", other, wrong)]:
            (root / f"{place}{suffix}.md").write_text(
                f"# {place}{suffix}\n\n{place} {end} is served by the {boat} ferry.\n", encoding="utf-8")
    compile_bundle(tmp_path / "store", "x", [parse_source(f"obsidian:{root}")])
    return Server(tmp_path / "store", local_unsigned=True)


@pytest.mark.parametrize("place,target,other,question,right,wrong", EXAMPLES)
def test_only_the_named_destination(ferries, place, target, other, question, right, wrong):
    answer = ferries.memory_ask(question)
    assert right in answer and wrong not in answer, answer


def test_explicit_comparison_keeps_both(ferries):
    answer = ferries.memory_ask("Which ferries serve Copper Gate and Copper Gates?")
    assert "Sunray" in answer and "Indigo" in answer, answer
