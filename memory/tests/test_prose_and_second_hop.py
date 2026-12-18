"""Facts stated in sentences, the second lookup from a code or nickname, and dated lines that rely on their heading."""
import subprocess
import sys
from types import SimpleNamespace

import pytest

from coldmemory import ledger, prose, records
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import Server

NOTES = {
    "Wineries/Marlow Vale.md": "# Marlow Vale\n\nMarlow Vale is a Reserve winery in the Douro valley, managed by Ines Duarte. It pays\n"
                               "$1,200 per month.\n",
    "Wineries/Marlow Ridge.md": "# Marlow Ridge\n\nMarlow Ridge is a Classic winery in the Douro valley. Tom Okafor is the cellar lead for\n"
                                "Marlow Ridge.\n",
    "Wineries/Quarry Hill.md": "# Quarry Hill\n\nThis winery is based in the Rioja valley. Quarry Hill is on the Reserve tier.\n\n## History\n\n"
                               "- On 2025-02-01, this winery joined the list.\n- On 2025-09-01, this winery upgraded to Reserve.\n",
    "Directory.md": "# Directory\n\n| Code | Winery name |\n|---|---|\n| WN-311 | Marlow Vale |\n| WN-312 | Marlow Ridge |\n\n"
                    "Quarry Hill, nicknamed Pelican, came in by referral.\n",
    "Visits/Marlow Vale tasting.md": "# Marlow Vale tasting visit\n\n- Host: Clara Voss\n- Arrival window: 14:00\n",
    "Visits/Marlow Ridge tasting.md": "# Marlow Ridge tasting visit\n\n- Host: Noah Feld\n- Arrival window: 16:00\n",
    "Visits/Spring.md": "# Spring plans\n\nThe shuttle parking for Quarry Hill is behind the old mill.\n",
    "Deals.md": "# Deals\n\nMarlow Vale signed a $48,000 supply contract on 2025-03-12. Quarry Hill signed a $9,500 supply contract on 2025-06-02.\n"
                "Marlow Ridge might sign a $70,000 supply contract on 2025-07-01.\n",
}


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "notes"

    def write(rel, text):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)

    for rel, text in NOTES.items():
        write(rel, text)

    def serve():
        compile_bundle(tmp_path / "store", "notes", [parse_source(f"obsidian:{root}")])
        return Server(tmp_path / "store", local_unsigned=True)

    serve.write, serve.store = write, tmp_path / "store"
    return serve


def said(text, title="Alder Works", date=""):
    return prose.read(SimpleNamespace(lines=text.split("\n"), title=title, date=date))


def facts(text, **note):
    return {(s.who, s.field or s.guess, s.value, s.date) for s in said(text, **note) if s.sort in ("value", "event", "either")}


@pytest.mark.parametrize("text, fact", [
    ("Apex Corp signed a $48,000 annual contract on 2025-03-12.", ("Apex Corp", "annual contract", "$48,000", "2025-03-12")),
    ("Apex Corp. has signed an annual contract worth $48,000 on March 12, 2025.", ("Apex Corp", "annual contract", "$48,000", "2025-03-12")),
    ("Birch Labs is based in Lisbon and has 40 seats.", ("Birch Labs", "location", "Lisbon", "")),
    ("Birch Labs is based in Lisbon and has 40 seats.", ("Birch Labs", "seats", "40", "")),
    ("Dana Reyes is the account manager for Birch Labs.", ("Birch Labs", "account manager", "Dana Reyes", "")),
    ("The renewal date for Birch Labs is 4 May 2027.", ("Birch Labs", "renewal date", "2027-05-04", "")),
    ("Birch Labs' billing contact is now Owen Hart.", ("Birch Labs", "billing contact", "Owen Hart", "")),
    ("As of Q3 2025, Birch Labs is on the Growth plan.", ("Birch Labs", "plan", "Growth", "2025-07")),
    ("Birch Labs moved from the Starter plan to the Growth plan in June 2025.", ("Birch Labs", "plan", "Growth", "2025-06")),
])
def test_a_sentence_gives_the_name_attribute_value_and_day(text, fact):
    assert fact in facts(text)


def test_a_bare_attribute_takes_the_heading_and_the_notes_year():
    assert ("Status", "status", "paused", "2025-04") in facts("Status changed to paused in Q2.", date="2025-12-01")
    assert ("", "tier", "Gold", "2025-01-04") in facts("- 2025-01-04: moved to the Gold tier")


@pytest.mark.parametrize("text", [
    "Is Birch Labs on the Growth plan?", "Birch Labs might move to the Growth plan.", "Birch Labs is not on the Growth plan.",
    "Birch Labs is no longer on the Growth plan.", "If Birch Labs is on the Growth plan, call Dana.", "Birch Labs was on the Growth plan.",
    "Birch Labs asked to move to the Growth plan.", "```\nBirch Labs is on the Growth plan.\n```"])
def test_a_question_denial_plan_or_past_state_gives_no_value(text):
    assert not facts(text)


def test_counts_and_lists_over_sentences(world):
    server = world()
    answer = server.memory_ask("How many wineries in the Douro valley?")
    assert "2 of 3 records match" in answer and "Marlow Vale.md:3" in answer and "Quarry Hill.md" not in answer
    answer = server.memory_ask("List all Reserve wineries in the Douro valley.")
    assert "1 of 3 records match" in answer and "Marlow Vale" in answer


def test_deals_in_sentences_are_records_with_amounts_and_dates(world):
    server = world()
    assert "1 of 2 records match: amount > $40,000" in server.memory_ask("How many supply contracts over $40,000?")
    answer = server.memory_ask("List supply contracts between 2025-05-01 and 2025-12-31")
    assert "1 of 2 records match" in answer and "$9,500" in answer and "$70,000" not in answer


COMPOUND = {
    "crm/alder.md": "# CRM record: Alder Works\n\nAlder Works (AW-12): region North, buyer Ines Duarte, support level Basic, 40 desks, as of 2025-01-10.\n",
    "crm/foods.md": "# CRM record: Alder Foods\n\nAlder Foods (AF-77): region North, buyer Tom Okafor, support level Plus, 12 desks, as of 2025-01-10.\n",
    "crm/birch.md": "# CRM record: Birch Labs\n\nBirch Labs (BL-30): region South, buyer Ines Duarte, support level Basic, 9 desks, as of 2025-01-10.\n",
    "setup/alder.md": "# Setup sheet: Alder Works\n\nInstall date: 2025-03-01.\n",
    "setup/foods.md": "# Setup sheet: Alder Foods\n\nInstall date: 2025-06-20.\n",
    "calls/1.md": "# Alder Works: call notes, 2025-07-02\n\nGood call overall. Support level for this client is Plus from 2025-07-01.\n",
    "calls/2.md": "# Birch Labs: call notes, 2025-08-02\n\nNoah Feld takes over this client from 2025-08-01.\n",
}


def test_compound_titles_and_one_line_records_describe_one_thing(world):
    for rel, text in COMPOUND.items():
        world.write(rel, text)
    server = world()
    answer = server.memory_ask("How many clients in the North region are on Plus support?", max_words=400)
    assert "2 of 3 records match: region = north; support level = plus" in answer
    assert "region North" in answer and "Support level for this client is Plus from 2025-07-01." in answer
    assert "0 of 3 records match" in server.memory_ask("How many clients in the North region are on Basic support?")
    code = server.memory_ask("When was the install date for AW-12?")
    assert "2025-03-01" in code and "2025-06-20" not in code
    assert "Basic" in server.memory_ask("What support level was Alder Works on as of 2025-05-01?", max_words=60).split("\n- ")[1]


def test_a_longer_look_alike_name_is_never_taken_for_the_one_asked(world):
    world.write("Visits/Marlow Vale Estate tasting.md", "# Marlow Vale Estate tasting visit\n\n- Host: Omar Haddad\n- Dress code: casual\n")
    world.write("Wineries/Marlow Vale Estate.md", "# Marlow Vale Estate\n\nMarlow Vale Estate is a Classic winery in the Rioja valley.\n")
    server = world()
    assert "Clara Voss" in server.memory_ask("Who is the tasting host for Marlow Vale?").split("\n- ")[1]
    assert "casual" not in server.memory_ask("What is the tasting dress code for WN-311?").partition("Verified")[0]


def test_hearsay_and_rival_sources_are_left_to_the_search(world):
    world.write("Calls/a.md", "# Quarry Hill call\n\nSomeone thought the corkage fee was 20 euros.\n")
    server = world()
    engines = server._in(server._tiers()[0])
    records.refresh(engines)
    assert records.answer(engines, "What is the corkage fee at Quarry Hill?", 180)[0] == ""
    world.write("Calls/b.md", "# Quarry Hill terms\n\nThe corkage fee is 25 euros.\n")
    world.write("Calls/c.md", "# Quarry Hill older terms\n\nThe corkage fee is 15 euros.\n")
    engines = server._in(server._tiers()[0])
    records.refresh(engines)
    assert "current" not in records.answer(engines, "What is the corkage fee at Quarry Hill?", 180)[0] or "disagree" in records.answer(
        engines, "What is the corkage fee at Quarry Hill?", 180)[0]


def test_a_value_moved_by_us_and_a_correction_in_a_note(world):
    for rel, text in COMPOUND.items():
        world.write(rel, text)
    world.write("calls/3.md", "# Birch Labs: call notes, 2025-09-05\n\nWe moved this client to Plus support on 2025-09-01.\n")
    world.write("calls/4.md", "# Alder Foods: call notes, 2025-05-09\n\nStarting 2025-05-01, Noah Feld is the buyer for Alder Foods.\n")
    world.write("calls/5.md", "# Alder Foods: call notes, 2025-05-20\n\nCorrection: from 2025-05-01 the buyer for this client was Ines Duarte, not Noah Feld.\n")
    server = world()
    assert "3 of 3 records match: support level = plus" in server.memory_ask("How many clients are on Plus support?", max_words=400)
    then = server.memory_ask("Who was the buyer for Alder Foods on 2025-05-12?", max_words=60)
    assert "Ines Duarte, not Noah Feld" in then.split("\n- ")[1]


def test_a_total_says_how_many_records_do_not_state_the_field(world):
    world.write("Wineries/Umber Creek.md", "# Umber Creek\n\nUmber Creek hosts weddings.\n")
    answer = world().memory_ask("How many wineries in the Douro valley?")
    assert "2 of 4 records match" in answer and "1 of the 4 do not state valley" in answer


def test_a_denied_value_is_named_beside_the_total(world):
    world.write("Memo.md", "---\ndate: 2025-11-01\n---\n# Memo\n\nMarlow Ridge is no longer in the Douro valley.\n")
    assert "not applied: Marlow Ridge" in world().memory_ask("How many wineries in the Douro valley?")


@pytest.mark.parametrize("name, host, other", [("WN-311", "Clara Voss", "Noah Feld"), ("WN-312", "Noah Feld", "Clara Voss"),
                                               ("Marlow Ridge", "Noah Feld", "Clara Voss")])
def test_a_code_reaches_the_note_that_only_has_the_full_name(world, name, host, other):
    answer = world().memory_ask(f"Who is {name}'s tasting host?")
    assert host in answer and other not in answer


def test_a_nickname_reaches_a_sentence_in_another_note(world):
    answer = world().memory_ask("Where is the shuttle parking for Pelican?")
    assert '"pelican" is another name for Quarry Hill' in answer and "behind the old mill" in answer.split("\n- ")[1]


def test_a_line_the_record_answer_quotes_is_not_quoted_again(world):
    world.write("Directory.md", "# Directory\n\n| Code | Winery name |\n|---|---|\n| WN-313 | Quarry Hill |\n\n"
                                "WN-313, nicknamed Pelican, came in by referral.\n")
    answer = world().memory_ask("Where is the shuttle parking for Pelican?", max_words=80)
    assert "behind the old mill" in answer and answer.count("Spring.md:3") == 1


def test_a_record_lists_each_supporting_line_once(world):
    world.write("Wineries/Alto.md", "# Alto\n\nAlto is a Reserve winery in the Rioja valley.\n")
    answer = world().memory_resolve("Alto")
    cited = [line.split(" [")[0] for line in answer.split("\n") if line.startswith("- ")]
    assert cited and len(cited) == len(set(cited))


@pytest.mark.parametrize("line, question", [
    ("The Duarte family own the mill beside Quarry Hill.", "Who is the mill owner for Pelican?"),
    ("The harvest truck went to Quarry Hill by ferry.", "How does the harvest truck go to Pelican?"),
])
def test_the_second_lookup_reads_other_forms_of_the_asked_words(world, line, question):
    world.write("Visits/Mill.md", f"# Mill notes\n\n{line}\n")
    assert line in world().memory_ask(question).split("Verified")[0]


@pytest.mark.parametrize("question", ["What vat does Pelican use?", "Who is the vat keeper for Pelican?",
                                      "How many wineries are on the Estate tier?"])
def test_a_record_answer_warns_when_a_decision_its_note_depends_on_changed(world, question):
    world.write("Visits/Vats.md", "---\ndepends: [vat-supplier]\n---\n# Quarry Hill vats\n\nQuarry Hill uses a copper vat.\n\n"
                                  "Vat keeper: Lena Roth\n")
    world.write("Wineries/Alto.md", "---\ndepends: [vat-supplier]\n---\n# Alto\n\nAlto is an Estate winery in the Douro valley.\n")
    server = world()
    assert "[check:" not in server.memory_ask(question)
    ledger.decide(ledger.book(world.store), "vat-supplier", "Vats come from Ferro.", decided="2100-01-01T00:00:00+00:00")
    assert "[check: vat-supplier changed]" in server.memory_ask(question).split("Verified")[0]


def test_the_second_lookup_never_answers_with_part_of_the_question(world):
    server = world()
    engines = server._in(server._tiers()[0])
    records.refresh(engines)
    found = records.answer(engines, "Who is WN-311's tasting sommelier?", 180)
    assert not found[0] and "Marlow Vale" in found[1]


def test_a_dated_line_belongs_to_its_heading(world):
    world.write("Log.md", "# Log\n\n## Marlow Ridge\n\nOn 2025-04-01, this winery moved to the Bronze tier.\n\n## Marlow Vale\n\n"
                          "On 2025-04-02, this winery moved to the Silver tier.\n")
    server = world()
    after = server.memory_ask("What tier was Quarry Hill on as of 2025-10-15?", max_words=60)
    assert "Quarry Hill.md:8" in after and "upgraded to Reserve" in after
    assert "Bronze" in server.memory_ask("What tier was Marlow Ridge on as of 2025-05-01?", max_words=60).split("\n- ")[1]


@pytest.mark.parametrize("question, listing", [
    ("Which wineries are Reserve?", True), ("What are the open deals?", True), ("How many wineries?", True), ("What Reserve wineries exist?", True),
    ("What is the rent?", False), ("What tier was Quarry Hill on?", False), ("What plan does Birch Labs have?", False), ("What status is it?", False)])
def test_only_a_question_about_several_things_is_a_listing(question, listing):
    assert bool(records._LISTING.search(question)) is listing


def test_a_plain_lookup_never_reads_the_whole_vault(world, monkeypatch):
    for n in range(300):
        world.write(f"Filler/{n}.md", f"# Filler {n}\n\nThe winery newsletter number {n} went out.\n")
    world.write("Cellar.md", "# Cellar log\n\nAs of 2025-03-01, Marlow Vale has 40 barrels.\n")
    server = world()
    read = []
    real = records.rows_of
    monkeypatch.setattr(records, "rows_of", lambda note: read.append(note.key) or real(note))
    for question in ("Who is WN-311's tasting host?", "What tier was Quarry Hill on as of 2025-10-15?", "Who manages Marlow Vale?",
                     "What was the barrel count for Marlow Vale as of 2025-05-01?", "How many barrels does Marlow Vale have?"):
        answer = server.memory_ask(question).split("Verified")[0]
        assert "barrel" not in question or "40 barrels" in answer
    assert read and len(set(read)) < 30


def test_the_prompt_hook_and_server_start_without_the_sentence_rules():
    code = "import sys, coldmemory.mcp_server, coldmemory.hook_cmd; print('coldmemory.prose' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout == "False\n"


def reused_quotes(source):
    """Lines where a string inside an f-string uses that f-string's own quote, which Python 3.11 cannot read. Before 3.12
    an f-string is one STRING token, so nothing nests and the import above is the proof."""
    import io
    import tokenize

    start, end = getattr(tokenize, "FSTRING_START", -1), getattr(tokenize, "FSTRING_END", -1)
    found, open_quotes = [], []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == end:
            open_quotes.pop()
            continue
        if token.type in (tokenize.STRING, start):
            quote = token.string.lstrip("rRbBuUfF")[:3]
            quote = quote if quote in ('"""', "'''") else quote[:1]
            if quote in open_quotes:
                found.append(token.start[0])
            if token.type == start:
                open_quotes.append(quote)
    return found


def test_the_package_reads_on_python_3_11():
    from pathlib import Path

    assert sys.version_info < (3, 12) or reused_quotes('x = f"a {g("b")}"\n') == [1]
    assert reused_quotes("x = f\"a {g('b')}\"\n") == []
    package = Path(records.__file__).parent
    assert {p.name: lines for p in sorted(package.rglob("*.py")) if (lines := reused_quotes(p.read_text()))} == {}


def test_corrections_that_match_nothing_are_not_scrubbed(world, monkeypatch):
    server = world()
    for n in range(50):
        ledger.capture(ledger.book(world.store), f"Actually the printer in room {n} is wrong.", when="2026-06-01T09:00:00+00:00")
    seen = []
    real = records.scrub
    monkeypatch.setattr(records, "scrub", lambda text: seen.append(text) or real(text))
    server.memory_ask("Who is the cellar lead for Marlow Ridge?")
    assert not any("printer" in text for text in seen)
