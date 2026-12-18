import pytest

from coldmemory import ledger
from coldmemory.citations import parse_citations
from coldmemory.mcp_server import ledger_answer

COURIER = "Which courier does Tamsin Clinic use?"
CHOSEN = "The courier for Tamsin Clinic is Swiftline, chosen because the delivery zone is North."


def said(tmp_path, *turns, query=COURIER, words=180):
    folder = ledger.book(tmp_path, "private")
    for n, text in enumerate(turns):
        ledger.remember_turn(folder, text, source="s", when=f"2026-11-0{1 + n // 50}T09:{n % 50:02}:00+00:00")
    return ledger_answer(tmp_path, ["private"], query, "", max_words=words)


def current(answer, words):
    return [c.is_current for c in parse_citations(answer) if words in c.quote]


def test_a_message_whose_premise_changed_later_needs_a_recheck(tmp_path):
    answer = said(tmp_path, "Tamsin Clinic delivery zone: North.", CHOSEN, "Tamsin Clinic moved its delivery zone to East.")
    assert current(answer, "Swiftline") == [False] and "needs recheck: it depends on the delivery zone" in answer
    assert current(answer, "to East") == [True]


def test_a_conditional_rule_in_chat_shows_the_change_that_triggers_it(tmp_path):
    answer = said(tmp_path, "Oriel Books buys paper from Halcott Mills.",
                  "Kestrel Press prints for Oriel Books. Should the paper supplier for Oriel Books change, printing "
                  "moves to Wren Press.",
                  "Oriel Books switched its paper supplier to Millbrook.", query="Who prints for Oriel Books?")
    assert current(answer, "Millbrook") == [True] and "Wren Press" in answer
    assert current(answer, "Kestrel Press") == [False]


def test_a_chain_of_two_premises_in_chat_is_followed(tmp_path):
    answer = said(tmp_path, "The data residency for Quill Harbor is EU-West.",
                  "The storage provider for Quill Harbor is Wasabi because the data residency is EU-West.",
                  "The backup vendor for Quill Harbor is Rclone Cloud. That choice depends on the storage provider "
                  "being Wasabi.",
                  "Quill Harbor moved its data residency to US-East.", query="Who is the backup vendor for Quill Harbor?")
    assert current(answer, "Rclone Cloud") == [False] and "needs recheck" in answer
    assert current(answer, "US-East") == [True]


def test_the_premise_is_found_among_many_look_alike_messages(tmp_path):
    others = [f"The courier for {name} Clinic is {name}Post, chosen because the delivery zone is South."
              for name in ("Fernhill", "Ashgrove", "Pinecrest", "Redwater", "Larkspur")]
    answer = said(tmp_path, "Tamsin Clinic delivery zone: North.", CHOSEN, *others,
                  *(f"{name} Clinic delivery zone: West." for name in ("Fernhill", "Ashgrove")),
                  "Tamsin Clinic moved its delivery zone to East.")
    assert current(answer, "Swiftline") == [False] and current(answer, "to East") == [True]


@pytest.mark.parametrize("later", [
    ["The delivery zone for Tamsin Clinic is still North."],
    ["Tamsin Dental moved its delivery zone to East."],
    ["Tamsin Clinic hired two drivers."],
    [],
])
def test_a_message_whose_premise_held_stays_current(tmp_path, later):
    answer = said(tmp_path, "Tamsin Clinic delivery zone: North.", CHOSEN, *later)
    assert current(answer, "Swiftline") == [True] and "needs recheck" not in answer


def test_a_message_sent_after_its_premise_changed_stays_current(tmp_path):
    answer = said(tmp_path, "Tamsin Clinic delivery zone: North.", "Tamsin Clinic moved its delivery zone to East.",
                  "The courier for Tamsin Clinic is Swiftline, chosen because the delivery zone is East.")
    assert current(answer, "Swiftline") == [True] and "needs recheck" not in answer


def test_a_plain_message_without_a_premise_is_never_flagged(tmp_path):
    answer = said(tmp_path, "Tamsin Clinic uses Swiftline as its courier.", "Tamsin Clinic moved its delivery zone to East.")
    assert current(answer, "Swiftline") == [True] and "needs recheck" not in answer


def test_a_short_labelled_message_is_found_beside_similar_ones(tmp_path):
    query = "How many seats is the Kestrel Labs VPN quota?"
    answer = said(tmp_path, "Kestrel Labs VPN quota: 40 seats.", "The VPN quota for Marlow Foods is 25 seats.",
                  "The VPN quota for Orrin Media is 60 seats.", query=query)
    assert current(answer, "40 seats") == [True]


QUOTA = "How many seats is the Kestrel Labs VPN quota?"


@pytest.mark.parametrize("removal", ["We dropped the VPN quota for Kestrel Labs.",
                                     "We stopped using a 40 seat VPN quota for Kestrel Labs."])
def test_a_removal_after_an_acronym_question_replaces_the_old_message(tmp_path, removal):
    others = [f"The VPN quota for {name} Labs is {n} seats." for n, name in enumerate(("Garmere", "Solby", "Orrin"), 50)]
    answer = said(tmp_path, "Kestrel Labs VPN quota: 40 seats.", *others, removal, *others[:2], query=QUOTA)
    assert current(answer, "Kestrel Labs VPN quota: 40") == [False] and current(answer, removal) == [True]


def test_a_removal_for_a_look_alike_leaves_the_message_current(tmp_path):
    answer = said(tmp_path, "Kestrel Labs VPN quota: 40 seats.", "We dropped the VPN quota for Kestrel Foods.", query=QUOTA)
    assert current(answer, "40 seats") == [True]
