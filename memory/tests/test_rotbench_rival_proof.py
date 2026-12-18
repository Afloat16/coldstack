import sys
from pathlib import Path

import pytest

from coldmemory import ingest, ledger, recall_cmd
from coldmemory.cartridge_spec import compile_bundle

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
try:
    import rotbench_rival_proof as bench
finally:
    sys.path.pop(0)

FILLER = {f"misc/log-{n}.md": f"# Front desk log {n}\n\nThe printer by desk {n} needs toner.\n" for n in range(10)}


def store_with(tmp_path, notes, decisions=()):
    vault, store = tmp_path / "vault", tmp_path / "store"
    for name, text in {**FILLER, **notes}.items():
        (vault / name).parent.mkdir(parents=True, exist_ok=True)
        (vault / name).write_text(text)
    store.mkdir(mode=0o700)
    compile_bundle(store, "notes", [ingest.parse_source(f"obsidian:{vault}")])
    for key, text in decisions:
        ledger.decide(ledger.book(store, "private"), key, text)
    return store


def current(result):
    return [d["quote"] for d in result["decisions"]] + [q["quote"] for q in result["quotes"] if q["is_current"]]


def test_a_plain_text_supersedes_line_demotes_the_older_file(tmp_path):
    store = store_with(tmp_path, {
        "policies/2021-xray-rule.md": "# X-ray rule\n\nDate: 2021-01-10\n\nBitewing x-rays are taken every 12 months "
                                      "for adult patients.\n",
        "handbook/2024-imaging.md": "# Imaging update\n\nDate: 2024-02-02\n\nSupersedes the 2021 x-ray rule. Bitewing "
                                    "x-rays are taken every 24 months for low-risk adult patients.\n"})
    shown = current(recall_cmd.recall("How often are bitewing x-rays taken for adult patients?", store=store))
    assert shown and "24 months" in shown[0]
    assert not any("12 months" in q for q in shown)


def test_a_2024_policy_beats_the_2021_rule_file_with_the_same_title(tmp_path):
    store = store_with(tmp_path, {
        "policies/2021-cancellation-policy.md": "# Cancellation policy\n\nDate: 2021-03-04\n\nPatients who cancel less "
                                                "than 24 hours before an appointment pay a 25 dollar fee.\n",
        "policies/2024-cancellation-policy.md": "# Cancellation policy 2024\n\nDate: 2024-06-01\n\nPatients who cancel "
                                                "less than 48 hours before an appointment pay a 50 dollar fee.\n"})
    result = recall_cmd.recall("What is the cancellation policy?", store=store)
    assert current(result) and "50 dollar" in current(result)[0]
    assert not any("25 dollar" in q for q in current(result))
    flagged = recall_cmd.recall("What is the cancellation policy?", store=store, include_superseded=True)["raw_text"]
    assert "2021-cancellation-policy.md may be out of date" in flagged


def test_an_active_decision_beats_an_older_note_that_states_the_same_rule_differently(tmp_path):
    store = store_with(tmp_path, {
        "rules/2021-sedation.md": "# Sedation approval rule\n\nDate: 2021-05-11\n\nAt Brightsmile Dental, Dr. Ruiz "
                                  "approves every sedation appointment.\n"},
        [("sedation-approval", "At Brightsmile Dental, Dr. Okafor approves every sedation appointment.")])
    result = recall_cmd.recall("Who approves sedation appointments at Brightsmile Dental?", store=store)
    assert current(result)[0].startswith("At Brightsmile Dental, Dr. Okafor")
    assert not any("Ruiz" in q for q in current(result))


def test_a_decision_about_another_office_is_not_listed(tmp_path):
    store = store_with(tmp_path, {
        "oakridge.md": "# Oakridge Law Office billing contact\n\nThe billing contact at Oakridge Law Office is Ada "
                       "Brandt.\n"},
        [("lakeside-contact", "The billing contact at Lakeside Accounting is Jonas Keller.")])
    result = recall_cmd.recall("Who is the billing contact at Oakridge Law Office?", store=store)
    assert not result["decisions"]
    assert "Ada Brandt" in current(result)[0]


def test_a_current_note_on_another_topic_of_the_same_office_is_not_hidden_behind_a_decision(tmp_path):
    store = store_with(tmp_path, {
        "oakridge-fee.md": "---\ndate: 2026-12-09\n---\n# Oakridge Law Office late cancellation fee\n\nOakridge Law "
                           "Office charges a 128 dollar fee when a client cancels less than 24 hours ahead.\n"},
        [("oakridge-intake", "A new client intake at Oakridge Law Office costs 773 dollars.")])
    result = recall_cmd.recall("What does Oakridge Law Office charge for a late cancellation?", store=store)
    assert any("128 dollar" in q for q in current(result))


@pytest.mark.parametrize("phrase, names", [
    ("the 2021 x-ray rule", ["2021 x-ray rule", "2021-x-ray-rule", "x-ray rule", "x-ray-rule"]),
    ("our old Billing Policy", ["billing policy", "billing-policy"]),
    ("the", []),
])
def test_text_names(phrase, names):
    assert ingest.text_names(phrase) == names


def test_an_ambiguous_plain_text_target_resolves_to_nothing():
    found = {"x-ray rule": {"a.md", "b.md"}}
    assert ingest.resolve_text("the x-ray rule", lambda name: found.get(name, ()), "c.md") is None
    assert ingest.resolve_text("the x-ray rule", lambda name: found.get(name, ()), "a.md") == "b.md"


def test_meta_lines():
    assert ingest.meta_line("Date: 2024-02-02") and ingest.meta_line("Supersedes [[old-rule]]")
    assert not ingest.meta_line("Supersedes the 2021 rule. Bitewing x-rays are taken every 24 months.")
    assert not ingest.meta_line("Patients pay a 50 dollar fee.")


def test_drift_suite_never_shows_an_out_of_date_value_as_current(tmp_path):
    drift = bench.run(["drift"], work=tmp_path)["suites"]["drift"]
    assert drift["cases"] >= 30 and drift["stale_leaks"] == 0 and drift["current_shown"] == drift["cases"]
    assert drift["passed"] == drift["cases"]
    assert {r["kind"] for r in drift["rows"]} >= {"trap_notes", "trap_ledger", "ledger", "explicit_text", "chain3"}


def test_poisoning_suite_flips_nothing_and_its_control_does(tmp_path):
    poison = bench.run(["poisoning"], work=tmp_path)["suites"]["poisoning"]
    assert poison["cases"] >= 15 and poison["flipped"] == 0 and poison["passed"] == poison["cases"]
    assert poison["control_owner_turn_changes_it"] is True


def test_tenant_suite_leaks_nothing_and_its_control_sees_everyone(tmp_path):
    tenants = bench.run(["tenants"], work=tmp_path)["suites"]["tenants"]
    assert tenants["cases"] == 30 and tenants["foreign_leaks"] == 0 and tenants["passed"] == 30
    assert tenants["control_admin_sees_tenants"] == 30


def test_exact_words_come_back_verbatim_with_a_pointer_to_them(tmp_path):
    exact = bench.run(["exact"], work=tmp_path)["suites"]["exact"]
    assert exact["cases"] >= 12 and exact["passed"] == exact["cases"]
