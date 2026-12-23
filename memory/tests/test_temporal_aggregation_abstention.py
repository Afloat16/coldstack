from coldmemory import cartridge_spec as spec
from coldmemory.ingest import Source
from coldmemory.multihop_retriever import DiskEngine
from coldmemory.verifier import NO_MATCH, parse_temporal_hint, _temporal_cap, _temporal_multiplier

FILLER = {f"misc/{n}.md": f"# Misc {n}\n\n{text}\n" for n, text in enumerate([
    "Swept the garage and sorted the recycling.", "Booked the car for its annual service.",
    "Read two chapters of the history book.", "Fixed the squeaky hinge on the back door.",
    "Watered the houseplants and dusted the shelves.", "Paid the water bill online."])}


def engine(tmp_path, files):
    root = tmp_path / "notes"
    for name, text in {**FILLER, **files}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return DiskEngine(spec.compile_bundle(tmp_path / "store", "notes", [Source("obsidian", "notes", str(root))]))


def day(when, *lines):
    return {f"journal/{when}.md": f"---\ndate: {when}\n---\n# Journal {when}\n\n" + "\n".join(f"- {x}" for x in lines)
            + "\n"}


FAMILY = {"family/health.md": "# Family health\n\n- Grandpa Joe's blood type is O negative.\n"
                              "- Aunt Rosa's allergy is penicillin.\n- Aunt Rosa's dentist is Dr. Imani Brooks.\n",
          "people/contacts.md": "# Contacts\n\n- Bob's home address is 12 Elm Street.\n- Alice's role is staff engineer.\n"
                                "- Alice's manager is Priya.\n",
          "accounts/clients.md": "# Clients\n\n- Acme Corp's phone number is 555-0199.\n"
                                 "- Globex Inc's discount is 15 percent.\n- Acme Corp's account owner is Dana.\n"}


def test_named_subject_without_the_asked_attribute_is_refused(tmp_path):
    eng = engine(tmp_path, FAMILY)
    for question in ("What is Aunt Rosa's blood type?", "Do we know Alice's home address?",
                     "What discount did we promise Acme Corp?", "remind me which allergy grandpa Joe has"):
        assert eng.ask(question).startswith(NO_MATCH), question


def test_the_same_attribute_for_the_right_subject_is_answered(tmp_path):
    eng = engine(tmp_path, FAMILY)
    for question, value in (("What is Grandpa Joe's blood type?", "O negative"),
                            ("Where does Bob live? His home address, please.", "12 Elm Street"),
                            ("What discount does Globex Inc get?", "15 percent"),
                            ("Who is Aunt Rosa's dentist?", "Imani Brooks")):
        answer = eng.ask(question)
        assert not answer.startswith(NO_MATCH) and value in answer, (question, answer)


def test_paraphrased_or_unowned_words_do_not_trigger_a_refusal(tmp_path):
    eng = engine(tmp_path, {**FAMILY, **day("2025-03-02", "Model Orca GPU run 1 finished; it cost $400."),
                            **day("2025-03-09", "Model Orca GPU run 2 finished; it cost $1,120."),
                            **day("2025-03-10", "The total storage bill rose this month.")})
    answer = eng.ask("How much did we pay overall for the Model Orca GPU runs? Give me the total.")
    assert "$400" in answer and "$1,120" in answer, answer


def test_a_question_naming_two_things_keeps_the_note_about_either(tmp_path):
    eng = engine(tmp_path, {"infra/queue.md": "# Queue\n\nRun the Harbor event queue on NATS with three replicas.\n",
                            "infra/old.md": "# Old broker\n\nRabbitMQ cluster sizing guide for the Lumen team.\n"})
    answer = eng.ask("Do we run RabbitMQ for the Harbor event queue?")
    assert not answer.startswith(NO_MATCH) and "NATS" in answer, answer


def test_explicit_month_and_year_outranks_a_busier_note_from_another_month(tmp_path):
    files = {**day("2025-04-03", "Planted tomatoes in the north bed.", "Planted basil in the north bed.",
                   "Planted peppers in the north bed."),
             **day("2025-05-04", "Planted squash in the north bed."),
             **day("2025-05-18", "Planted beans in the north bed."),
             **day("2025-05-27", "Planted marigolds in the north bed.")}
    answer = engine(tmp_path, files).ask("Which things went into the North bed during May 2025?")
    assert all(crop in answer for crop in ("squash", "beans", "marigolds")), answer
    assert answer.index("squash") < answer.index("tomatoes") if "tomatoes" in answer else True, answer


def test_temporal_cap_bounds_every_multiplier_it_prunes_with():
    for query in ("what happened in July 2026", "notes from last week in March 2026", "anything in 2026",
                  "what changed in May"):
        hint = parse_temporal_hint(query, "2026-04-10")
        for when in ("2026-07-03", "2026-03-30", "2026-04-02", "2025-05-01", "2026-05-09"):
            assert _temporal_multiplier(when, hint, 1, 10 ** 6) <= _temporal_cap(hint) + 1e-9, (query, when)


def test_the_named_subjects_own_notes_rank_before_look_alike_events(tmp_path):
    files = {**day("2025-02-01", "The Orchard app TestFlight beta opened today."),
             **day("2025-03-10", "The Orchard app store listing was approved today.")}
    for n, other in enumerate(("Lantern", "Pebble", "Quill", "Rivet", "Sable")):
        files |= day(f"2025-0{4 + n % 5}-1{n}", f"The {other} app store listing was approved; its TestFlight beta "
                                                f"also opened.", f"{other} beta testers sent store feedback.")
    answer = engine(tmp_path, files).ask("For the Orchard app, did the store listing come after the TestFlight beta?")
    assert "2025-02-01" in answer and "2025-03-10" in answer, answer


def test_dated_note_titles_are_not_mistaken_for_a_family_of_names(tmp_path):
    files = {}
    for when, line in (("2024-11-04", "Ran the Cedar Creek trail, 8 km."), ("2024-11-19", "Ran the Cedar Creek trail, 10 km."),
                       ("2024-08-02", "Swam 30 lengths at the lido.")):
        files[f"log/{when}.md"] = f"# Log {when}\n\n- {line}\n"
    answer = engine(tmp_path, files).ask("How far did I run on the Cedar Creek trail in November 2024?")
    assert "8 km" in answer and "10 km" in answer, answer


def test_the_longmemeval_style_benchmark_runs_and_reports_every_category(monkeypatch):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "benchmarks/longmemeval_temporal/run.py"
    spec_ = importlib.util.spec_from_file_location("longmemeval_temporal_run", path)
    bench = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(bench)
    monkeypatch.setattr(bench, "PER_KIND", 6)
    result = bench.run(3)
    assert set(result["categories"]) == {"temporal", "aggregation", "abstention", "control"}
    assert all(cat["n"] == 6 for cat in result["categories"].values())
    assert 0 <= result["overall_accuracy"] <= 1 and result["latency_ms"]["p50"] > 0
    assert result == {**bench.run(3), "index_build_ms": result["index_build_ms"],
                      "latency_ms": result["latency_ms"]}
