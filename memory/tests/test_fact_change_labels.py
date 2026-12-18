import pytest

from coldmemory import cartridge_spec as spec
from coldmemory import ledger
from coldmemory.citations import parse_citations
from coldmemory.ingest import Source
from coldmemory.mcp_server import ledger_answer
from coldmemory.verifier import Engine, newer_answer

ASK = "What database does Halden Labs use?"
OLD = "Halden Labs uses OldDB as its database."
NEW = "We moved the Halden Labs database to NewDB."


def ask(tmp_path, notes, question):
    root = tmp_path / "notes"
    root.mkdir()
    for title, lines in notes.items():
        (root / f"{title}.md").write_text(f"# {title}\n\n" + "".join(f"- {line}\n" for line in lines), encoding="utf-8")
    return Engine(spec.compile_bundle(tmp_path / "store", "n", [Source("obsidian", "notes", str(root))])).ask(question)


def current(answer, words):
    return [c.is_current for c in parse_citations(answer) if words in c.quote]


def test_a_dated_note_about_someone_else_never_hides_the_answer(tmp_path):
    answer = ask(tmp_path, {
        "Weekly sync 2026-01-12": ["On-call lead for Nordale Media: Stefan Jansen.", "Nordale Media liked the slides."],
        "Weekly sync 2026-04-13": ["The on-call lead for Nordale Retail is now Ada Novak."]},
        "Who is the on-call lead for Nordale Media?")
    assert current(answer, "Stefan Jansen") == [True] and "out of date" not in answer


def test_an_older_dated_entry_stays_visible_but_is_not_current(tmp_path):
    answer = ask(tmp_path, {"Ops review 2026-01-12": [OLD], "Delivery standup 2026-04-13": [NEW]}, ASK)
    assert current(answer, "NewDB") == [True] and current(answer, "OldDB") == [False]
    assert answer.index("NewDB") < answer.index("OldDB")
    assert "[older, an entry dated 2026-04-13 answers this differently]" in answer


def test_the_date_decides_and_not_the_order_notes_were_written(tmp_path):
    answer = ask(tmp_path, {"Delivery standup 2026-04-13": [NEW], "Ops review 2026-01-12": [OLD]}, ASK)
    assert current(answer, "NewDB") == [True] and current(answer, "OldDB") == [False]


def test_a_total_keeps_every_dated_entry_current(tmp_path):
    answer = ask(tmp_path, {"Ops review 2026-01-12": ["Halden Labs paid 400 for support."],
                            "Delivery standup 2026-04-13": ["Halden Labs paid 900 for support."]},
                 "What is the total Halden Labs paid for support?")
    assert current(answer, "400") == [True] and current(answer, "900") == [True]


def said(tmp_path, *turns, query=ASK):
    folder = ledger.book(tmp_path, "private")
    for n, text in enumerate(turns):
        ledger.remember_turn(folder, text, source="s", when=f"2026-12-01T10:{n:02}:00+00:00")
    return ledger_answer(tmp_path, ["private"], query, "")


def test_the_message_naming_the_client_beats_newer_look_alikes(tmp_path):
    others = [f"{name} Media runs on a {name}DB database now." for name in ("Garvane", "Solby", "Orrin", "Kalden")]
    answer = said(tmp_path, OLD, *others)
    assert current(answer, "OldDB") == [True]


def test_an_owner_message_replaced_later_is_not_current(tmp_path):
    answer = said(tmp_path, OLD, NEW)
    assert current(answer, "NewDB") == [True] and current(answer, "OldDB") == [False]
    assert "; a newer message replaces it]" in answer


def test_a_replacement_is_shown_even_when_it_shares_fewer_words(tmp_path):
    query = "How many requests per minute is the Pelquist Robotics API rate limit?"
    others = [f"The {name} Robotics API rate limit is {n} requests per minute." for n, name in
              enumerate(("Garmere", "Solby", "Orrin"), 4000)]
    answer = said(tmp_path, "The API rate limit for Pelquist Robotics is 8676 requests per minute.", *others,
                  "Pelquist Robotics no longer has an API rate limit.", query=query)
    assert current(answer, "no longer has") == [True] and current(answer, "8676") == [False]


@pytest.mark.parametrize("query, newer, older, expected", [
    (ASK, NEW, OLD, True),
    (ASK, "We stopped using OldDB as the database for Halden Labs.", OLD, True),
    (ASK, "The Halden Foods database is NewDB.", OLD, False),
    (ASK, "Halden Labs is hiring two analysts.", OLD, False),
    (ASK, "Does Halden Labs still use the OldDB database?", OLD, False),
    (ASK, OLD, OLD, False),
    ("What is the API rate limit for Ullow Media?", "Verby Paper API rate limit: 9.", "Pelton Retail API rate limit: 7.",
     False),
    ("Is the Holgrave Labs deploy window still Thursday 18:43?", "Verton Retail deploys moved to a Thursday 07:17 window.",
     "Holgrave Labs deploy window: Thursday 18:43.", False),
    ("Is Ada Novak still the on-call lead for Barlow Paper?", "The on-call lead for Barlow Paper is now Bo Kerr.",
     "On-call lead for Barlow Paper: Ada Novak.", True),
    ("when do we deploy to production?", "We deploy to production on Friday now.", "We deploy to production on Tuesday.",
     True),
    ("List every Halden Labs database", NEW, OLD, False),
])
def test_only_a_different_answer_about_the_same_thing_replaces(query, newer, older, expected):
    assert newer_answer(query, newer, older) is expected
