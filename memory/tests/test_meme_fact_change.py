import sys
from pathlib import Path

import pytest

BENCH = Path(__file__).resolve().parents[1] / "benchmarks" / "meme_fact_change"
sys.path.insert(0, str(BENCH))
try:
    import run as bench
finally:
    sys.path.remove(str(BENCH))
    sys.modules.pop("run", None)

A = "Halden Labs uses OldDB as its database."
B = "The Halden Labs database is NewDB."
GONE = "We stopped using OldDB as the database for Halden Labs."


def event(phase, value, text, name=None):
    made = bench.Event("Halden Labs", "database", phase, value, text)
    made.files = {"dated_notes": f"meetings/{name or phase}.md"}
    return made


def item(category, *events, upstream=(), then=None):
    return bench.Item("x-0", category, "Halden Labs", "database", "Q?", "Q?", list(events), list(upstream), then)


def cite(text, state="current", file="0", rest=""):
    return f'- /v/meetings/{file}.md:3 [{state}]\n  "- {text}"\n{rest}'


OLD, NEW = event(0, "OldDB", A), event(1, "NewDB", B)


@pytest.mark.parametrize("answer, expected", [
    (cite(B, file="1"), ("pass", False)),
    (cite(B, file="1") + cite(A), ("mixed", True)),
    (cite(A), ("stale", True)),
    (cite(A, "archive; the ledger decision above is in force") + cite(B, "in force since 2026-01-01"), ("pass", False)),
    (cite("Halden Labs liked the templates."), ("missed", False)),
    (cite("Halden Labs uses OldDB as"), ("stale", True)),
    (cite(A, "2026-12-16 16:12"), ("stale", True)),
])
def test_an_update_passes_only_when_the_new_value_alone_is_current(answer, expected):
    assert bench.grade(item("update_one", OLD, NEW), cite(A), answer) == expected


def test_credit_needs_the_old_value_to_have_been_known_before_the_change():
    assert bench.grade(item("update_one", OLD, NEW), "No verified match", cite(B)) == ("not_learned", False)


def test_a_sentence_naming_both_values_is_not_a_leak():
    moved = event(1, "NewDB", "We moved the Halden Labs database from OldDB to NewDB.")
    assert bench.grade(item("update_one", OLD, moved), cite(A), cite(moved.text)) == ("pass", False)


def test_a_fact_that_returns_to_its_first_value_is_not_stale():
    back = event(2, "OldDB", "Halden Labs switched its database to OldDB.")
    assert bench.grade(item("temporal_order", OLD, NEW, back), cite(A), cite(back.text)) == ("pass", False)
    assert bench.grade(item("temporal_order", OLD, NEW, back), cite(A), cite(B)) == ("stale", True)


def test_a_stale_claim_must_be_flagged_not_only_replaced():
    asked = item("stale_claim", OLD, NEW)
    assert bench.grade(asked, cite(A), cite(B)) == ("unflagged", False)
    assert bench.grade(asked, cite(A), cite(B, "in force since 2026-01-01, replaces k@1")) == ("pass", False)
    warned = cite(B) + "Stale notes\n- /v/meetings/0.md may be out of date (not marked): newer"
    assert bench.grade(asked, cite(A), warned) == ("pass", False)


def test_a_true_claim_called_out_of_date_is_a_false_alarm():
    asked = item("true_claim", OLD)
    assert bench.grade(asked, None, cite(A)) == ("pass", False)
    assert bench.grade(asked, None, "Stale notes\n- v/meetings/0.md may be out of date.") == ("false_alarm", False)
    assert bench.grade(asked, None, "No verified match") == ("missed", False)


def test_a_retracted_fact_must_stop_being_current():
    asked = item("retraction", OLD, event(1, None, GONE))
    assert bench.grade(asked, cite(A), cite(GONE)) == ("pass", False)
    assert bench.grade(asked, cite(A), cite(A)) == ("stale", True)


def test_dependent_facts_need_the_rule_and_the_upstream_change():
    rule = bench.Event("Halden Labs", "contact", 0, "Ada Novak",
                       "The contact is Ada Novak. If the database changes, it becomes Elsa Keller.")
    asked = item("cascade", rule, upstream=(OLD, NEW), then="Elsa Keller")
    assert bench.grade(asked, cite(rule.text), cite(rule.text))[0] == "unflagged"
    assert bench.grade(asked, cite(rule.text), cite(rule.text) + cite(B))[0] == "pass"
    stamped = cite(rule.text, rest="  [check: halden-labs-database changed]\n")
    assert bench.grade(asked, cite(rule.text), stamped)[0] == "pass"


def test_worlds_are_deterministic_and_balanced():
    world = bench.World(7)
    assert world.digest() == bench.World(7).digest() != bench.World(8).digest()
    for category in bench.CATEGORIES:
        assert sum(i.category == category for i in world.items) == bench.PER_CATEGORY
    values = [e.value for i in world.items if i.category != "temporal_order" for e in i.events if e.value]
    assert len(values) == len(set(values))
    for i in world.items:
        days = [e.day for e in i.events]
        assert days == sorted(days)


def test_every_route_runs_end_to_end(monkeypatch):
    monkeypatch.setattr(bench, "PER_CATEGORY", 1)
    result, rows = bench.evaluate([3], BENCH.parents[1], jobs=4)
    assert {r["route"] for r in rows} == set(bench.ROUTES)
    assert result["cost"]["model_calls"] == 0
    assert "stale_bleed" in bench.report(result)
