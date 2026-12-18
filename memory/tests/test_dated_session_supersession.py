from coldmemory import cartridge_spec as spec
from coldmemory.ingest import Source
from coldmemory.verifier import Engine

NOTE = "# {title}\n\nDate: {date}\n\n{body}\n"
CHATTER = ("We spent ten minutes on the office coffee machine again.", "The dashboard was slow this morning.",
           "Reminder to update the shared calendar before Friday.", "The demo recording is in the drive folder.")
FILLER = [(f"2025-12-{day:02d}", f"Session {day + 100}: standup", [CHATTER[day % 4], CHATTER[(day + 1) % 4]])
          for day in range(1, 29)]


def ask(tmp_path, notes, question):
    root = tmp_path / "notes"
    root.mkdir()
    for date, title, lines in [*FILLER, *notes]:
        body = "\n".join(f"- {line}" for line in lines)
        (root / f"{date}-{title.split(':')[0].lower().replace(' ', '-')}.md").write_text(
            NOTE.format(title=title, date=date, body=body))
    engine = Engine(spec.compile_bundle(tmp_path / "store", "notes", [Source("obsidian", "notes", str(root))]))
    return engine.ask(question)


def first_source(answer):
    return next(line for line in answer.split("\n") if line.startswith('  "'))


def test_newer_meeting_note_replaces_an_older_value_even_when_titles_differ(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-29", "Session 25: account check-in", ["The Alden Payroll contract price is 5000 dollars per month.",
                                                         "Reminder to update the shared calendar before Friday."]),
        ("2026-07-21", "Session 198: vendor review",
         ["Alden Payroll renegotiated; the contract price is now 3550 dollars per month.",
          "The demo recording is in the usual drive folder."]),
    ], "Is the Alden Payroll contract still 5000 dollars per month?")
    assert "3550" in first_source(answer), answer
    assert "5000 dollars" not in answer.split("Stale notes")[0], answer
    assert "session-25" in answer.split("Stale notes")[1] and "may be out of date" in answer, answer


def test_meeting_notes_about_different_vendors_do_not_replace_each_other(tmp_path):
    answer = ask(tmp_path, [
        ("2026-02-10", "Session 37: retro", ["Alden Payroll must finish its migration by January 15."]),
        ("2026-02-21", "Session 48: retro", ["Saffron Hosting must finish its migration by February 15."]),
    ], "By what date must Alden Payroll finish its migration?")
    assert "January 15" in first_source(answer), answer
    assert "out of date" not in answer, answer


def test_near_duplicate_vendor_names_are_not_versions_of_one_fact(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Session 8: planning", ["The Alden Payroll migration deadline is January 29."]),
        ("2026-04-02", "Session 88: planning", ["The Alder Payroll migration deadline is March 3."]),
    ], "When is the Alden Payroll migration deadline?")
    assert "January 29" in first_source(answer), answer
    assert "out of date" not in answer, answer


def test_a_named_vendor_outranks_notes_that_only_share_generic_words(tmp_path):
    others = ("Amber", "Basalt", "Cinder", "Delta", "Ember", "Fable", "Harbor", "Indigo", "Juniper", "Lumen",
              "Marlin", "Nimbus", "Onyx", "Pylon", "Quarry", "Rook")
    notes = [(f"2026-02-{i + 1:02d}", f"Session {i + 1}: sync", [f"The {v} Logistics migration deadline is May {i + 1}."])
             for i, v in enumerate(others)]
    notes += [("2026-03-01", "Session 30: sync", ["Saffron Logistics must finish its migration by March 2."]),
              ("2026-03-02", "Session 31: sync", ["Kessel Logistics must finish its migration by March 9."]),
              ("2026-03-03", "Session 32: sync", ["The Gannet Logistics migration deadline is October 4."])]
    answer = ask(tmp_path, notes, "By what date must Gannet Logistics finish its migration?")
    assert "Gannet Logistics" in first_source(answer), answer


def test_two_plans_of_one_company_are_not_versions_of_one_price(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Session 8: planning", ["The Acme Labs standard plan costs 500 dollars per month."]),
        ("2026-04-02", "Session 88: pricing review", ["The Acme Labs premium plan costs 900 dollars per month."]),
    ], "How much do Acme Labs plans cost per month?")
    assert "500 dollars" in answer and "900 dollars" in answer, answer
    assert "out of date" not in answer, answer


def test_a_new_owner_named_only_as_the_value_still_replaces_the_old_one(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Weekly sync", ["Alice Smith owns the deployment account."]),
        ("2026-04-02", "Weekly sync", ["Bob Jones owns the deployment account."]),
    ], "Who owns the deployment account?")
    assert "Bob Jones" in first_source(answer), answer
    assert "Alice Smith" not in answer.split("Stale notes")[0] and "may be out of date" in answer, answer


def test_a_plan_named_only_in_titles_keeps_its_own_price(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Acme Labs standard plan", ["Acme Labs charges 500 dollars per month."]),
        ("2026-04-02", "Acme Labs premium plan", ["Acme Labs charges 900 dollars per month."]),
    ], "What does the Acme Labs standard plan cost?")
    assert "500 dollars" in answer and "out of date" not in answer, answer


def test_asking_about_the_former_owner_still_shows_the_new_one(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Weekly sync", ["Alice Smith is responsible for the production deployment account."]),
        ("2026-04-02", "Weekly sync", ["Bob Jones is responsible for the production deployment account."]),
    ], "Is Alice Smith still responsible for the production deployment account?")
    assert "Bob Jones" in first_source(answer), answer
    assert "Alice Smith is" not in answer.split("Stale notes")[0] and "may be out of date" in answer, answer


def test_differently_titled_plans_keep_both_prices_for_a_generic_question(tmp_path):
    answer = ask(tmp_path, [
        ("2026-01-12", "Standard", ["Acme Labs charges 500 dollars per month."]),
        ("2026-04-02", "Premium", ["Acme Labs charges 900 dollars per month."]),
    ], "How much does Acme Labs charge per month?")
    assert "500 dollars" in answer and "900 dollars" in answer and "out of date" not in answer, answer
