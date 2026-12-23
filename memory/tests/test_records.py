import shlex
import sys

import pytest

from coldmemory import ledger, rerank
from coldmemory.cartridge_spec import compile_bundle
from coldmemory.citations import parse_citations
from coldmemory.ingest import parse_source
from coldmemory.mcp_server import TOOLS, Server
from coldmemory.verifier import NO_MATCH, WEAK, Engine

NOTES = {
    "Studios/Amber Kiln.md": "---\ntype: studio\ncode_name: Otter\nglaze: Celadon\ntown: Leith\nkeeper: Ada Moss\nrent: 1,200\n"
                             "lease_end: 2027-03-31\n---\n# Amber Kiln\n\nAmber Kiln fires twice a week.\n",
    "Studios/Amber Wheel.md": "# Amber Wheel\n\nType: studio\nGlaze: Shino\nTown: Leith\nKeeper: Ben Cole\nRent: 900\n"
                              "Lease end: 2026-11-30\n\nAmber Wheel, also known as Heron, runs evening classes.\n",
    "Studios/Cold Clay.md": "# Cold Clay\n\n- **Type:** studio\n- **Glaze:** Celadon\n- **Town:** Crail\n- **Keeper:** Ada Moss\n"
                            "- **Rent:** 2100\n- **Lease end:** 2028-01-15\n",
    "Keepers/Ada Moss.md": "# Ada Moss\n\nType: keeper\nShift: Dawn\n",
    "Keepers/Ben Cole.md": "# Ben Cole\n\nType: keeper\nShift: Dusk\n",
    "Log/2026-05-02.md": "---\ndate: 2026-05-02\nglaze: Tenmoku\n---\n# Cold Clay update\n\nCold Clay switched glaze.\n",
}


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "notes"

    def write(rel, text):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)

    for rel, text in NOTES.items():
        write(rel, text)

    def serve(**options):
        if not (tmp_path / "store").exists():
            compile_bundle(tmp_path / "store", "notes", [parse_source(f"obsidian:{root}")])
        return Server(tmp_path / "store", local_unsigned=True, **options)

    serve.write, serve.root, serve.book = write, root, ledger.book(tmp_path / "store")
    return serve


def test_a_count_is_exact_and_each_item_is_cited(world):
    answer = world().memory_ask("Which studios in Leith are there? List all.")
    assert "2 of 3 records match: town = leith" in answer
    cited = parse_citations(answer)
    assert len(cited) == 2 and "Cold Clay" not in answer
    assert "Amber Kiln.md:5 [current, Amber Kiln]" in answer


def test_two_conditions_and_a_joined_field(world):
    server = world()
    assert "1 of 3 records match" in server.memory_ask("How many studios in Leith use Celadon?")
    joined = server.memory_ask("Which studios have a keeper on the Dawn shift?")
    assert "2 of 3 records match: keeper.shift = dawn" in joined and "Ada Moss.md:4" in joined


def test_date_and_amount_ranges(world):
    server = world()
    assert "1 of 3 records match" in server.memory_ask("Which studios have a lease end between 2026-10-01 and 2026-12-31?")
    assert "2 of 3 records match: rent > 1000" in server.memory_ask("How many studios pay rent over 1000?")


def test_a_filter_word_it_cannot_map_is_named_and_an_unmapped_question_uses_search(world):
    server = world()
    assert "Not applied to this filter: flooded" in server.memory_ask("How many studios in Leith flooded?")
    assert "records match" not in server.memory_ask("Which studios flooded last winter during the storm surge?")


def test_other_names_reach_the_record_in_one_call(world):
    server = world(tools=["memory_ask", "memory_resolve"])
    for name, title in (("Otter", "Amber Kiln"), ("heron", "Amber Wheel"), ("amber-kiln", "Amber Kiln")):
        assert title in server.memory_resolve(name)
        assert title in server.memory_ask(f"What glaze does {name} use?")
    assert "No record has that name" in server.memory_resolve("Pelican")


def test_a_shared_alias_is_reported_not_guessed(world):
    world.write("Studios/Cold Slip.md", "---\ntype: studio\nalias: Otter\nglaze: Ash\n---\n# Cold Slip\n\nSlip casting.\n")
    server = world(tools=["memory_resolve"])
    assert "2 records share this name" in server.memory_resolve("Otter")


def test_the_value_on_a_past_date_and_now(world):
    server = world()
    before = server.memory_ask("What glaze did Cold Clay use on 2026-04-01?")
    assert "Celadon" in before and "Tenmoku" not in before
    now = server.memory_ask("What glaze does Cold Clay use?")
    assert "2026-05-02.md:3" in now and "replaces glaze: Celadon" in now


def test_an_edit_or_delete_changes_the_next_count(world):
    server = world()
    question = "How many studios in Leith?"
    assert "2 of 3" in server.memory_ask(question)
    world.write("Studios/Cold Clay.md", NOTES["Studios/Cold Clay.md"].replace("Crail", "Leith"))
    assert "3 of 3" in server.memory_ask(question)
    (world.root / "Studios/Amber Wheel.md").unlink()
    assert "2 of 2" in server.memory_ask(question)


def test_a_correction_sits_under_the_excerpt_and_changes_the_count(world):
    server = world()
    ledger.capture(world.book, "Correction: Amber Wheel is in Crail, not Leith.", when="2026-06-01T09:00:00+00:00")
    for n in range(5):
        ledger.capture(world.book, f"Ask Amber Wheel about town parking {n}.", when=f"2026-06-0{n + 2}T09:00:00+00:00")
    assert "1 of 3 records match" in server.memory_ask("How many studios in Leith?")
    assert "Correction: Amber Wheel is in Crail" in server.memory_ask("What town is Heron in?")


def test_an_unclear_correction_is_shown_and_changes_nothing(world):
    server = world()
    ledger.capture(world.book, "Actually the evening classes at Amber Wheel are wrong, ask Ben.", when="2026-06-01T09:00:00+00:00")
    answer = server.memory_ask("When are the evening classes at Amber Wheel?")
    lines = answer.splitlines()
    at = next(n for n, line in enumerate(lines) if line.startswith("  owner correction (2026-06-01, _ledger/private/turns.jsonl:1)"))
    assert "Amber Wheel.md" in lines[at - 2]
    assert "2 of 3" in server.memory_ask("How many studios in Leith?")


def test_a_correction_about_a_look_alike_is_not_attached(world):
    server = world()
    ledger.capture(world.book, "Correction: Amber Kiln fires three times a week.", when="2026-06-01T09:00:00+00:00")
    assert "three times" not in server.memory_ask("What glaze does Amber Wheel use?").partition("The owner said")[0]


def test_a_forgotten_key_leaves_the_corrections(world):
    server = world()
    ledger.decide(world.book, "clay-town", "Cold Clay is in Leith, not Crail.")
    assert "3 of 3" in server.memory_ask("How many studios in Leith?")
    ledger.forget(world.book, "clay-town")
    assert "2 of 3" in server.memory_ask("How many studios in Leith?")


def test_an_unknown_name_is_said_first(world):
    server = world()
    assert server.memory_ask("When does Violet Kiln run evening classes?").startswith((NO_MATCH, WEAK))
    assert not server.memory_ask("When does Amber Wheel run evening classes?").startswith((NO_MATCH, WEAK))


def test_sources_that_disagree_are_both_shown(world):
    world.write("Audit/Register.md", "# Register\n\n| Studio | Town |\n|---|---|\n| Amber Kiln | Crail |\n")
    answer = world().memory_ask("What town is Amber Kiln in?")
    assert "sources disagree" in answer and "Leith" in answer and "Crail" in answer


def test_structured_query_tool(world):
    server = world(tools=["memory_query"])
    call = lambda **a: server.call_tool({"name": "memory_query", "arguments": a})
    text = call(kind="studio", where=["keeper.shift = Dawn", "lease end >= 2027-01-01", "rent < 2000"])["content"][0]["text"]
    assert "1 of 3 records match" in text and "Amber Kiln" in text
    assert "2 of 3" in call(kind="studio", where=["glaze = Celadon"], as_of="2026-04-01")["content"][0]["text"]
    assert "2 of 3" in call(kind="studio", where=["town != Crail"])["content"][0]["text"]
    for bad in (dict(where=["colour = red"]), dict(kind="boat", where=[]), dict(where=["nonsense"]), dict(where=[], as_of="soon")):
        assert call(**bad)["isError"]


def test_record_tools_are_opt_in(world):
    assert world().tools == TOOLS


def test_answers_stay_inside_the_word_budget(world):
    for n in range(60):
        world.write(f"Studios/Unit {n}x.md", f"---\ntype: studio\ntown: Leith\n---\n# Unit {n}x\n\nA unit.\n")
    server = world()
    for words in (40, 60, 180):
        answer = server.memory_ask("List all studios in Leith", max_words=words)
        assert "62 of 63 records match" in answer and "more not shown" in answer and len(answer.split()) <= words


FIRING = "kiln firing schedule"


def grader_world(world):
    for day in ("Monday", "Tuesday", "Wednesday"):
        world.write(f"Firing/{day}.md", f"# {day} firing\n\nThe kiln firing schedule for {day} starts at noon.\n")
    world()
    from coldmemory.cartridge_spec import load

    return lambda **options: Engine(load(world.book.parent.parent, "notes"), **options)


def test_the_grader_sees_all_candidates_at_once_and_reorders(world):
    seen = []

    def grader(query, passages):
        seen.append(passages)
        return [3 if p.startswith("Wednesday firing") else 1 for p in passages]

    answer = grader_world(world)(grader=grader).ask(FIRING)
    assert len(seen) == 1 and len(seen[0]) >= 3
    assert "Wednesday.md" in parse_citations(answer)[0].ref


def test_all_irrelevant_is_no_match_and_a_bad_grader_changes_nothing(world):
    build, query = grader_world(world), FIRING
    assert build(grader=lambda q, p: [0] * len(p)).ask(query).startswith(NO_MATCH)
    plain = build().ask(query)

    def broken(q, p):
        raise OSError("offline")

    for grader in (broken, lambda q, p: [3], lambda q, p: [9] * len(p), lambda q, p: None):
        assert build(grader=grader).ask(query) == plain


def test_a_grader_command(world, tmp_path, monkeypatch):
    script = tmp_path / "grade.py"
    script.write_text("import json, sys\nasked = json.load(sys.stdin)\n"
                      "print(json.dumps({'grades': [3 if c['text'].startswith('Wednesday') else 0 for c in asked['candidates']]}))\n")
    monkeypatch.setenv("COLDMEMORY_RERANK_COMMAND", shlex.join([sys.executable, str(script)]))
    cited = parse_citations(grader_world(world)().ask(FIRING))
    assert cited and all("Wednesday" in c.ref for c in cited)
    assert rerank.grades(rerank.Command("false"), "q", ["p"]) is None


@pytest.mark.parametrize("text", [
    "Amber Wheel is in Crail now, not Leith", "Change Amber Wheel from Leith to Crail", "Amber Wheel moved from Leith to Crail.",
    "oops, I had Amber Wheel down as Leith, it was Crail all along", "Heron: Leith -> Crail", "The town for Amber Wheel is wrong, it is Crail."])
def test_owner_messages_that_change_a_value(world, text):
    server = world()
    ledger.capture(world.book, text, when="2026-06-01T09:00:00+00:00")
    assert "1 of 3 records match" in server.memory_ask("How many studios in Leith?")
    assert "2 of 3 records match" in server.memory_ask("How many studios in Crail?")


@pytest.mark.parametrize("text", [
    "Is Amber Wheel in Crail or Leith now?", "Ask Amber Wheel to send the Crail form now.",
    "Amber Wheel and Amber Kiln are not in Crail", "Remind Ben Cole to set up the Crail visit"])
def test_owner_messages_that_do_not(world, text):
    server = world()
    ledger.capture(world.book, text, when="2026-06-01T09:00:00+00:00")
    assert "2 of 3 records match" in server.memory_ask("How many studios in Leith?")


@pytest.mark.parametrize("span", ["from 2026-10-01 through 2026-12-31", "between 2026-10-01 and 2026-12-31", "2026-10-01 to 2026-12-31",
                                  "2026-10-01 - 2026-12-31", "from October 2026 to December 2026", "in November 2026"])
def test_date_range_wordings(world, span):
    assert "1 of 3 records match" in world().memory_ask(f"List studios with lease end {span}")


def test_a_date_that_is_not_part_of_the_filter_never_vanishes(world):
    answer = world().memory_ask("How many studios in Leith on 2026-04-01?")
    assert "records match" not in answer or "Not applied" in answer


def test_an_owner_message_too_unclear_to_apply_is_named_beside_the_total(world):
    server = world()
    ledger.capture(world.book, "Amber Wheel is in Crail now", when="2026-06-01T09:00:00+00:00")
    answer = server.memory_ask("How many studios in Leith?")
    assert "not applied: Amber Wheel (_ledger/private/turns.jsonl:1)" in answer
    assert "not applied" not in server.memory_ask("How many studios use Shino?")
