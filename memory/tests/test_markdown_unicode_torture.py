import sys
import time
import unicodedata
from pathlib import Path

import speed
import pytest

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from coldmemory import cartridge_spec as spec
from coldmemory.ingest import Corpus, Source, decode_text, frontmatter, parse_note
from coldmemory.verifier import Engine, terms

SOURCE = Source("obsidian", "vault", "/nonexistent")


def parse(text, rel="note.md"):
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    return parse_note(SOURCE, rel, data, (0, 0, 0, 0))


def headings(note):
    return [heading for _, heading, _ in note.sections]


# Fenced code blocks


@pytest.mark.parametrize("fence", ["```", "```python", "~~~", "~~~bash", "````"])
def test_fake_heading_inside_fence_is_not_a_heading(fence):
    close = fence.rstrip("pythonbash")
    note = parse(f"# Real\n\n{fence}\n# fake heading\n## another fake\n{close}\n\n## Second\n")
    assert headings(note) == ["Real", "Second"]


def test_unclosed_fence_hides_headings_to_the_end_of_the_note():
    note = parse("# Script\n\n```python\n# Narwhal fake heading\nimport os\n## also fake\n")
    assert headings(note) == ["Script"]


def test_unclosed_fence_hides_fake_properties_tags_and_links():
    note = parse("# Acme\n```\nStatus: rejected\n#faketag [[Fake Link]]\nSuperseded by [[Other]]\n")
    assert note.status == "" and note.tags == [] and note.raw_links == [] and note.raw_newer == []


def test_inline_triple_backticks_do_not_open_a_fence():
    note = parse("# Real\n```inline``` text\n## Kept\n")
    assert headings(note) == ["Real", "Kept"]


def test_indented_fence_in_a_list_hides_column_zero_comments():
    note = parse("# Deploy\n1. Run:\n   ```bash\n# shell comment\n   ```\n## After\n")
    assert headings(note) == ["Deploy", "After"]


def test_four_backtick_fence_holds_a_three_backtick_fence():
    note = parse("# Real\n````md\n```\n# fake\n```\n# still fake\n````\n## Two\n")
    assert headings(note) == ["Real", "Two"]


def test_tilde_fence_is_not_closed_by_backticks():
    note = parse("# Real\n~~~\n```\n# fake\n~~~\n## Two\n")
    assert headings(note) == ["Real", "Two"]


def test_fake_frontmatter_and_key_values_in_fence_are_not_properties():
    note = parse("# Client Acme\n```yaml\n---\nClient: Evil Corp\nStatus: superseded\n---\n```\nReal body.\n")
    assert note.status == "" and not note.stale
    assert note.title == "Client Acme"


def test_fenced_code_text_is_still_searchable_terms():
    note = parse("# Notes\n```\n# Quokka comment\n```\n")
    assert any("Quokka" in line for line in note.lines)


def test_tags_and_links_inside_closed_fence_are_ignored():
    note = parse("# H\n```\n#notatag [[Fake]]\n```\n#realtag [[Real]]\n")
    assert note.tags == ["realtag"] and note.raw_links == [("wiki", "Real")]


def test_long_and_unclosed_code_blocks_parse_in_linear_time():
    block = "```python\n# comment\nx = 1\n---\nkey: value\n```\n" * 4000
    started = time.perf_counter()
    note = parse("# Big\n" + block + "```\n# open\n" + "x\n---\n" * 4000)
    speed.record('4000 code blocks', (time.perf_counter() - started) * 1000)
    assert headings(note) == ["Big"]


# Frontmatter


def test_bom_and_crlf_frontmatter_is_read():
    note = parse("﻿---\r\ntitle: José Müller\r\ntags: [vip, eu]\r\n---\r\n# Heading\r\nBody\r\n")
    assert note.title == "José Müller" and note.tags == ["eu", "vip"]
    assert all("\r" not in line for line in note.lines)


def test_lone_cr_line_endings_are_line_breaks():
    note = parse("---\rtitle: Axolotl Plan\r---\r# Axolotl Plan\rBody\r")
    assert note.title == "Axolotl Plan" and headings(note) == ["Axolotl Plan"]
    assert note.lines[4] == "Body"


def test_mixed_line_endings():
    note = parse("# One\r\nalpha\n## Two\rbeta\r\n")
    assert headings(note) == ["One", "Two"] and note.lines == ["# One", "alpha", "## Two", "beta", ""]


def test_unclosed_frontmatter_is_ignored():
    meta, start = frontmatter(["---", "title: X", "# Heading", "body"])
    assert (meta, start) == ({}, 0)


def test_malformed_yaml_values_do_not_crash():
    note = parse("---\ntitle: \"unterminated\ntags: [a, b\n: nokey\n\tweird: [[\nstatus\n---\n# H\n")
    assert note.title == "unterminated" and note.tags == ["a", "b"]


def test_empty_quoted_title_falls_back_to_heading():
    assert parse("---\ntitle: \"\"\n---\n# Real Title\n").title == "Real Title"


def test_horizontal_rule_then_code_fence_is_not_frontmatter():
    note = parse("---\n# Runbook\n```yaml\nstatus: rejected\n---\n```\n")
    assert note.status == "" and not note.stale and note.title == "Runbook"


def test_yaml_comments_in_frontmatter_are_not_headings():
    note = parse("---\n# a yaml comment\ntitle: Real\n---\nBody\n")
    assert note.title == "Real" and headings(note) == ["Real"]


# Encodings and odd files


def test_zero_byte_and_bom_only_notes():
    for data in (b"", b"\xef\xbb\xbf"):
        note = parse(data, "empty.md")
        assert note.title == "empty" and note.sections == []


def test_windows_1252_file_is_decoded():
    note = parse("# Café Ñandú\n\nLe café coûte 3€.\n".encode("cp1252"))
    assert note.title == "Café Ñandú" and "3€" in note.lines[2]


def test_stray_bad_byte_keeps_the_utf8_around_it():
    assert decode_text("José ".encode() + b"\xe9t\xe9") == "José été"


def test_bom_in_the_middle_of_a_concatenated_file():
    note = parse("# One\n﻿# Two\n")
    assert headings(note) == ["One", "Two"]


def test_nfd_title_is_kept():
    note = parse(unicodedata.normalize("NFD", "# José\n"))
    assert unicodedata.normalize("NFC", note.title) == "José"


# Tables


def test_tables_with_escaped_pipes_currencies_and_blank_cells():
    note = parse("# Pricing\n| Item | Price | Note |\n|---|---|---|\n| Retainer | $1,250.00 | a \\| b |\n"
                 "| Audit | €99 | |\n| Tokyo | ¥15,000 |\n")
    assert headings(note) == ["Pricing"] and note.status == ""


def test_table_cell_with_status_colon_is_not_a_property():
    note = parse("# Board\n| Status: | rejected |\n|---|---|\n")
    assert note.status == "" and not note.stale


def test_wide_fifteen_column_table():
    header = "|" + "|".join(f" c{i} " for i in range(15)) + "|"
    row = "|" + "|".join(f" v{i} " for i in range(15)) + "|"
    note = parse(f"# Wide\n{header}\n|{'---|' * 15}\n{row}\n")
    assert headings(note) == ["Wide"] and note.lines[3] == row


# Search terms


@pytest.mark.parametrize("query,text", [
    ("Jose", "José"), ("José", "Jose"), ("Francois", "François"), ("Lefevre", "Lefèvre"),
    ("Muller", "Müller"), ("Strasse", "Straße"), ("москва", "Москва"),
    (unicodedata.normalize("NFD", "José"), "José"), ("José", unicodedata.normalize("NFD", "José")),
])
def test_terms_fold_accents_case_and_normal_forms(query, text):
    assert terms(query) == terms(text)


def test_cjk_terms_hold_each_pair():
    assert {"東京", "価格"} <= set(terms("東京の価格は高い"))


def test_emoji_status_markers_are_terms():
    assert {"✅", "❌", "🚀"} <= set(terms("✅ done ❌ blocked 🚀 next"))


# Whole vault


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("torture")
    root = tmp / "vault"
    files = {
        "clients/José.md": "# José García\n\nJosé owns the Lisbon retainer worth €4,800 per month.\n".encode(),
        "clients/Müller.md": "# Müller GmbH\n\nHerr Müller approved the Düsseldorf rollout on the Straße.\n".encode(),
        "clients/Tokyo.md": "# 東京オフィス\n\n東京の価格は¥15,000です。\n".encode(),
        "clients/Moscow.md": "# Москва\n\nКлиент Иван подписал договор.\n".encode(),
        "clients/Dubai.md": "# دبي\n\nالعميل وافق على العقد في دبي.\n".encode(),
        "status.md": "# Launch board\n\n- ✅ Billing shipped\n- ❌ Payroll blocked\n- 🚀 Zeppelin next\n".encode(),
        "nfd.md": unicodedata.normalize("NFD", "# François Lefèvre\n\nFrançois signed Marseille.\n").encode(),
        "code.md": b"# Deploy notes\n\n```bash\n# Quokka secret heading\n---\nclient: Wombat\n```\nreal penguins\n",
        "unclosed.md": b"# Script\n\n```python\n# Narwhal fake heading\nx = 1\n",
        "table.md": "# Pricing\n\n| Item | Price |\n|---|---|\n| Retainer | $1,250.00 |\n| Audit | €99 |\n".encode(),
        "crlf.md": "﻿---\r\ntitle: Platypus Plan\r\n---\r\n# Platypus Plan\r\nPlatypus budget.\r\n".encode(),
        "mac.md": b"---\rtitle: Axolotl Plan\r---\r# Axolotl Plan\rThe axolotl budget is 40k.\r",
        "latin.md": "# Café Ñandú\n\nLe café coûte 3€.\n".encode("cp1252"),
        "big.md": ("# Big log\n" + "INFO routine line\n" * 12000 + "ERROR kraken overflow\n").encode(),
        "empty.md": b"",
        "bin.md": b"\x89PNG\r\n\x1a\n\x00\x00\x00IHDR" + bytes(range(256)),
        "utf16.md": "# Wide chars\n".encode("utf-16"),
        "image.png": b"\x89PNG\r\n\x1a\n\x00",
    }
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    bundle = spec.compile_bundle(tmp / "store", "torture", [Source("obsidian", "vault", str(root))])
    result = Engine(bundle)
    result.refresh()
    yield result
    result.close()


def top(engine, query):
    hits, _ = engine.search(query, 3)
    return hits[0] if hits else None


@pytest.mark.parametrize("query,key", [
    ("Jose", "clients/José.md"), ("Garcia", "clients/José.md"), (unicodedata.normalize("NFD", "José"), "clients/José.md"),
    ("Mueller", "clients/Müller.md"), ("Muller", "clients/Müller.md"), ("Dusseldorf", "clients/Müller.md"),
    ("Strasse", "clients/Müller.md"), ("東京", "clients/Tokyo.md"), ("価格", "clients/Tokyo.md"),
    ("Иван", "clients/Moscow.md"), ("دبي", "clients/Dubai.md"), ("Francois", "nfd.md"), ("Lefèvre", "nfd.md"),
    ("✅", "status.md"), ("Zeppelin", "status.md"), ("Quokka", "code.md"), ("Wombat", "code.md"),
    ("Narwhal", "unclosed.md"), ("Retainer", "table.md"), ("Platypus", "crlf.md"), ("Axolotl", "mac.md"),
    ("Ñandú", "latin.md"), ("Cafe", "latin.md"), ("kraken", "big.md"),
])
def test_vault_search_finds(engine, query, key):
    hit = top(engine, query)
    assert hit is not None and hit.key == f"vault/{key}", query


def test_fenced_comment_is_not_a_section_heading_in_the_index(engine):
    assert top(engine, "Quokka").section[1] == "Deploy notes"
    assert top(engine, "Narwhal").section[1] == "Script"


def test_lone_cr_note_cites_the_real_line(engine):
    hit = top(engine, "Axolotl")
    assert hit.section[1] == "Axolotl Plan"
    assert engine.corpus.notes[hit.key].lines[4] == "The axolotl budget is 40k."


def test_binary_files_are_skipped_and_odd_files_indexed(engine):
    notes = engine.corpus.notes
    assert "vault/bin.md" not in notes and "vault/utf16.md" not in notes and "vault/image.png" not in notes
    assert "vault/empty.md" in notes and "vault/big.md" in notes


def test_corpus_refresh_counts_binary_skips(tmp_path):
    root = tmp_path / "v"
    root.mkdir()
    (root / "ok.md").write_text("# Ok\n")
    (root / "bin.md").write_bytes(b"\x00\x01\x02")
    corpus = Corpus([Source("obsidian", "v", str(root))])
    corpus.refresh()
    assert list(corpus.notes) == ["v/ok.md"] and corpus.skipped["not a text file"] == 1
