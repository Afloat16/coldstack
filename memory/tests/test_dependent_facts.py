import re

import pytest

from coldmemory import cartridge_spec as spec
from coldmemory.citations import parse_citations
from coldmemory.ingest import Source
from coldmemory.verifier import Engine, dependencies, upstream_changed

OTHERS = ["Fernhill Analytics", "Ashgrove Analytics", "Pinecrest Analytics", "Redwater Analytics"]


def ask(tmp_path, notes, question, words=180):
    root = tmp_path / "notes"
    root.mkdir()
    for title, lines in notes.items():
        (root / f"{title}.md").write_text(f"# {title}\n\n" + "".join(f"- {line}\n" for line in lines), encoding="utf-8")
    bundle = spec.compile_bundle(tmp_path / "store", "n", [Source("obsidian", "notes", str(root))])
    return Engine(bundle).ask(question, words)


def current(answer, words):
    return [c.is_current for c in parse_citations(answer) if words in c.quote]


@pytest.mark.parametrize("text, expected", [
    ("We picked Fargate for Brightwater Analytics because the compliance tier is SOC2.",
     [("compliance tier", "", "SOC2")]),
    ("Since the budget for Quill Harbor is 40k, we chose the small cluster.", [("budget", "Quill Harbor", "40k")]),
    ("Night shifts at Tamsin Clinic depend on the staffing ratio being 1:4.", [("staffing ratio", "", "1:4")]),
    ("Should the shipping carrier for Oriel Books change, rebook the March pallets.",
     [("shipping carrier", "Oriel Books", "")]),
    ("The discount is based on the seat count.", [("seat count", "", "")]),
    ("The kiosk requires the VPN, so keep it on.", [("VPN", "", "")]),
    ("Payroll uses Gusto for contractors.", [("Gusto", "", "Gusto")]),
    ("Brightwater Analytics uses Fargate as its compute platform.", []),
    ("The compliance tier for Brightwater Analytics is SOC2.", []),
    ("Ada asked why the build failed.", []),
])
def test_dependency_sentences_name_what_they_rest_on(text, expected):
    assert dependencies(text) == expected


@pytest.mark.parametrize("value, older, newest, expected", [
    ("SOC2", "", "Brightwater Analytics moved its compliance tier to HIPAA.", True),
    ("SOC2", "", "The compliance tier for Brightwater Analytics is still SOC2.", False),
    ("1:4", "", "The staffing ratio at Tamsin Clinic went from 1:4 to 1:6.", True),
    ("", "Oriel Books ships with Parcelway.", "Oriel Books ships with Northline now.", True),
    ("", "Oriel Books ships with Parcelway.", "Parcelway still handles shipping for Oriel Books.", False),
    ("", "", "Oriel Books dropped its shipping carrier.", True),
    ("", "", "Oriel Books ships with Parcelway.", False),
])
def test_an_upstream_counts_as_changed_only_when_its_value_moved(value, older, newest, expected):
    assert upstream_changed(value, older, newest, ["Brightwater Analytics", "Tamsin Clinic", "Oriel Books"]) is expected


DEPENDENT = "We picked Fargate as the compute platform for Brightwater Analytics because the compliance tier is SOC2."
PLATFORM = "Which compute platform does Brightwater Analytics use?"


def test_a_claim_whose_premise_changed_later_needs_a_recheck(tmp_path):
    answer = ask(tmp_path, {
        "Planning 2026-01-05": ["The compliance tier for Brightwater Analytics is SOC2."],
        "Planning 2026-01-20": [DEPENDENT],
        "Board call 2026-04-02": ["Brightwater Analytics moved its compliance tier to HIPAA."]}, PLATFORM)
    assert "needs recheck: it depends on the compliance tier" in answer and "2026-04-02" in answer
    assert current(answer, "Fargate") == [False] and current(answer, "HIPAA") == [True]


def test_a_conditional_rule_shows_the_change_that_triggers_it(tmp_path):
    answer = ask(tmp_path, {
        "Ops 2026-02-01": ["Oriel Books ships with Parcelway as its shipping carrier."],
        "Ops 2026-02-09": ["Returns for Oriel Books go to the Leeds depot. If the shipping carrier for Oriel Books "
                           "changes, returns go to the Hull depot instead."],
        "Ops 2026-05-17": ["Oriel Books switched its shipping carrier to Northline."]},
        "Where do returns for Oriel Books go?")
    assert current(answer, "Northline") == [True] and "Hull depot" in answer
    assert "needs recheck" in answer


def test_a_chain_of_two_dependencies_is_followed(tmp_path):
    answer = ask(tmp_path, {
        "Infra 2026-01-04": ["The data residency for Quill Harbor is EU-West."],
        "Infra 2026-01-11": ["The storage provider for Quill Harbor is Wasabi because the data residency is EU-West."],
        "Infra 2026-01-18": ["The backup vendor for Quill Harbor is Rclone Cloud. That choice depends on the storage "
                             "provider being Wasabi."],
        "Infra 2026-06-02": ["Quill Harbor moved its data residency to US-East."]},
        "Who is the backup vendor for Quill Harbor?")
    assert current(answer, "Rclone Cloud") == [False] and "needs recheck" in answer
    assert current(answer, "US-East") == [True]


@pytest.mark.parametrize("later", [
    {"Board call 2026-04-02": ["The compliance tier for Brightwater Analytics is still SOC2."]},
    {"Board call 2026-04-02": ["Redwater Analytics moved its compliance tier to HIPAA."]},
    {},
])
def test_a_claim_whose_premise_held_stays_current(tmp_path, later):
    answer = ask(tmp_path, {"Planning 2026-01-05": ["The compliance tier for Brightwater Analytics is SOC2."],
                            "Planning 2026-01-20": [DEPENDENT], **later}, PLATFORM)
    assert current(answer, "Fargate") == [True] and "needs recheck" not in answer


def test_a_claim_made_after_its_premise_changed_stays_current(tmp_path):
    answer = ask(tmp_path, {
        "Planning 2026-01-05": ["The compliance tier for Brightwater Analytics is SOC2."],
        "Board call 2026-02-02": ["Brightwater Analytics moved its compliance tier to HIPAA."],
        "Planning 2026-03-20": ["We picked Fargate as the compute platform for Brightwater Analytics because the "
                                "compliance tier is HIPAA."]}, PLATFORM)
    assert current(answer, "Fargate") == [True] and "needs recheck" not in answer


def test_a_plain_fact_without_a_dependency_is_never_flagged(tmp_path):
    answer = ask(tmp_path, {
        "Planning 2026-01-05": ["Brightwater Analytics uses Fargate as its compute platform."],
        "Board call 2026-04-02": ["Brightwater Analytics moved its compliance tier to HIPAA."]}, PLATFORM)
    assert current(answer, "Fargate") == [True] and "needs recheck" not in answer


def test_a_differently_worded_replacement_is_found_among_look_alikes(tmp_path):
    notes = {f"Weekly sync 2026-02-{day:02}": [f"{name} ships from the Tacoma warehouse.",
                                                f"{name} asked about the Tacoma warehouse hours."]
             for day, name in enumerate(OTHERS, 2)}
    notes["Weekly sync 2026-01-12"] = ["Marlow Freight ships from the Tacoma warehouse."]
    notes["Ops review 2026-05-04"] = ["Marlow Freight relocated warehouse operations to Boise."]
    answer = ask(tmp_path, notes, "Does Marlow Freight still ship from the Tacoma warehouse?")
    assert current(answer, "Boise") == [True]
    assert current(answer, "Marlow Freight ships from the Tacoma") == [False]


def test_a_look_alike_client_is_not_pulled_in_as_a_replacement(tmp_path):
    answer = ask(tmp_path, {
        "Weekly sync 2026-01-12": ["Marlow Freight ships from the Tacoma warehouse."],
        "Ops review 2026-05-04": ["Marlow Textiles relocated warehouse operations to Boise."]},
        "Which warehouse does Marlow Freight ship from?")
    assert current(answer, "Tacoma") == [True] and not re.search(r"\bolder\b", answer)


CAP = "How many hours per week is the Brightwater Analytics overtime cap?"


def test_a_removal_in_other_words_makes_the_old_value_not_current(tmp_path):
    notes = {f"Weekly sync 2026-02-{day:02}": [f"The overtime cap for {name} is {day + 20} hours per week."]
             for day, name in enumerate(OTHERS, 2)}
    notes["Weekly sync 2026-01-12"] = ["The overtime cap for Brightwater Analytics is 12 hours per week."]
    notes["Ops review 2026-05-04"] = ["We dropped the overtime cap for Brightwater Analytics."]
    answer = ask(tmp_path, notes, CAP)
    assert current(answer, "12 hours") == [False] and current(answer, "dropped") == [True]


@pytest.mark.parametrize("later", ["We dropped the Friday standup for Brightwater Analytics.",
                                   "We dropped the overtime cap for Fernhill Analytics."])
def test_a_removal_of_something_else_leaves_the_value_current(tmp_path, later):
    answer = ask(tmp_path, {"Weekly sync 2026-01-12": ["The overtime cap for Brightwater Analytics is 12 hours per week."],
                            "Ops review 2026-05-04": [later]}, CAP)
    assert current(answer, "12 hours") == [True] and not re.search(r"\bolder\b", answer)


def test_a_rule_naming_its_client_later_in_the_sentence_is_checked(tmp_path):
    notes = {f"Weekly sync 2026-02-{day:02}": [f"The payroll vendor for {name} is Gusto."]
             for day, name in enumerate(OTHERS, 2)}
    notes["Weekly sync 2026-01-12"] = ["The payroll vendor for Brightwater Analytics is Gusto."]
    notes["Planning 2026-01-20"] = ["When the payroll vendor changes, Mona Keller becomes the finance contact for "
                                    "Brightwater Analytics."]
    notes["Ops review 2026-05-04"] = ["Brightwater Analytics switched its payroll vendor to Deel."]
    answer = ask(tmp_path, notes, "Who is the finance contact for Brightwater Analytics?")
    assert "needs recheck" in answer and current(answer, "Deel") == [True]
