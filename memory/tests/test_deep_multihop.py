"""Questions answered by joining two to four unlinked notes, in domains the multi-hop benchmark does not use."""

import json
import re
from pathlib import Path

import pytest

from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server
from coldmemory.verifier import NO_MATCH, WEAK

CASES = json.loads((Path(__file__).parent / "fixtures/multihop_unseen.json").read_text(encoding="utf-8"))
CITE = re.compile(r'^- (.+?):(\d+)(?:-(\d+))? \[(current[^\]\n]*)\]\n  "(.*)"$', re.M)
FILLER = {f"Filler {n}.md": f"# Filler {n}\n\n{text}\n" for n, text in enumerate((
    "The coffee machine on the second floor is fixed.", "Parking passes are handed out at reception.",
    "New chairs arrive next week.", "The all-hands recording is on the shared drive.",
    "Please label your boxes before the move.", "Fire drill went fine, everyone out in four minutes."))}


def serve(tmp_path, notes):
    root = tmp_path / "vault"
    root.mkdir()
    for name, text in (FILLER | notes).items():
        (root / name).write_text(text, encoding="utf-8")
    compile_bundle(tmp_path / "store", "x", [parse_source(f"obsidian:{root}")])
    return Server(tmp_path / "store", local_unsigned=True)


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_unseen_question(tmp_path, case):
    answer = serve(tmp_path, case["notes"]).memory_ask(case["ask"])
    cites = [(Path(path).name, quote) for path, _, _, _, quote in CITE.findall(answer)]
    unsure = answer.startswith((NO_MATCH, WEAK))
    assert case["kind"] == "trap" or not unsure, answer
    for file, text in case.get("show", {}).items():
        assert any(name == file and text in quote for name, quote in cites), answer
    if not unsure:
        for text in case.get("hide", ()):
            assert not any(text in quote for _, quote in cites), answer
