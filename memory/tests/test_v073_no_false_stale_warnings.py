import pytest

from coldmemory import cartridge_spec as spec
from coldmemory.ingest import Source
from coldmemory.verifier import Engine

NOTE = "---\ndate: {date}\n---\n# {title}\n{text}\n"
WARNINGS = ("may be out of date", "Possible conflict", "out of date")

LOOK_ALIKES = [
    ("birch build cache key", "birch build cache key is kalomi-412.",
     "atlas build cache key", "atlas build cache key is rutezo-733.", "What is the build cache key?"),
    ("cedar staging port", "cedar staging port is 8081.",
     "birch staging port", "birch staging port is 9090.", "What is the staging port?"),
    ("delta on-call alias", "delta on-call alias is Dana.",
     "ember on-call alias", "ember on-call alias is Ravi.", "Who is the on-call alias?"),
    ("fjord release branch", "fjord release branch is release-14.",
     "granite release branch", "granite release branch is release-22.", "What is the release branch?"),
    ("harbor deploy window", "harbor deploy window is Tuesday.",
     "indigo deploy window", "indigo deploy window is Friday.", "When is the deploy window?"),
    ("juniper sdk version", "juniper sdk version is 4.2.",
     "atlas sdk version", "atlas sdk version is 5.1.", "What is the sdk version?"),
    ("Staging API timeout", "Fact: the staging API timeout is 20 seconds.",
     "Production API timeout", "Fact: the production API timeout is 60 seconds.", "What is the API timeout?"),
    ("EMEA data region", "Fact: the EMEA data region is Frankfurt.",
     "APAC data region", "Fact: the APAC data region is Tokyo.", "What is the data region?"),
    ("cobalt cron schedule", "cobalt cron schedule is 02:00 UTC.",
     "indigo cron schedule", "indigo cron schedule is 04:30 UTC.", "What is the cron schedule?"),
    ("Free plan seat limit", "Fact: the free plan seat limit is 3.",
     "Team plan seat limit", "Fact: the team plan seat limit is 25.", "What is the plan seat limit?"),
    ("Dev log retention", "Fact: the dev log retention is 7 days.",
     "Prod log retention", "Fact: the prod log retention is 90 days.", "What is the log retention?"),
    ("Alpha signup cap", "Fact: the alpha signup cap is 100.",
     "Beta signup cap", "Fact: the beta signup cap is 1000.", "What is the signup cap?"),
]


def build(tmp_path, files):
    root = tmp_path / "notes"
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return Engine(spec.compile_bundle(tmp_path / "store", "notes", [Source("obsidian", "notes", str(root))]))


def ask(tmp_path, files, question):
    return build(tmp_path, files).ask(question)


@pytest.mark.parametrize("old_title,old_text,new_title,new_text,question", LOOK_ALIKES,
                         ids=[row[0] for row in LOOK_ALIKES])
def test_look_alike_notes_on_different_subjects_are_not_called_out_of_date(
        tmp_path, old_title, old_text, new_title, new_text, question):
    answer = ask(tmp_path, {"old.md": NOTE.format(date="2026-01-05", title=old_title, text=old_text),
                            "new.md": NOTE.format(date="2026-03-20", title=new_title, text=new_text)}, question)
    assert not any(warning in answer for warning in WARNINGS), answer
    assert "Verified Sources" in answer and "Weak match" not in answer, answer
    for text in (old_text, new_text):
        assert text.rstrip(".").split(" is ")[-1] in answer, answer


def test_mixed_projects_raise_no_out_of_date_warnings(tmp_path):
    projects = ["atlas", "birch", "cedar", "delta", "ember", "fjord"]
    things = {"build cache key": "key", "staging port": "port", "release branch": "branch", "sdk version": "sdk"}
    files = {}
    for n, project in enumerate(projects):
        for m, (thing, short) in enumerate(things.items()):
            files[f"{project}/{short}.md"] = NOTE.format(
                date=f"2026-0{1 + n % 9}-{10 + m}", title=f"{project} {thing}",
                text=f"{project} {thing} is v{n}{m}-{short}.")
    engine = build(tmp_path, files)
    for thing, short in things.items():
        for question in (f"What is the {thing}?", f"Which {thing} do we use?"):
            answer = engine.ask(question)
            assert not any(warning in answer for warning in WARNINGS), answer
            assert "Verified Sources" in answer and f"-{short}." in answer, answer


@pytest.mark.parametrize("old,new,question,kept,gone", [
    (("atlas build cache key", "atlas build cache key is kalomi-412."),
     ("atlas build cache key", "atlas build cache key is rutezo-733."),
     "What is the atlas build cache key?", "rutezo-733", "kalomi-412"),
    (("Harbor event queue", "The Harbor event queue runs on RabbitMQ with mirrored queues."),
     ("Harbor event queue", "The Harbor event queue runs on NATS JetStream."),
     "What does the Harbor event queue run on?", "NATS", "RabbitMQ"),
    (("Primary region", "Run production in the Frankfurt region."),
     ("Region expansion", "Run production in the Dublin region."),
     "Which region does production run in?", "Dublin", "Frankfurt"),
    (("Payout schedule", "We pay couriers every Friday by bank transfer."),
     ("Payout schedule review", "We pay couriers every Tuesday by bank transfer."),
     "When do we pay couriers?", "Tuesday", "Friday"),
    (("atlas status update 1: on track.", "atlas status update 1: on track."),
     ("atlas status update 2: blocked.", "atlas status update 2: blocked."),
     "What is the current status of atlas?", "blocked", "on track"),
    (("RabbitMQ Harbor queue", "The Harbor queue runs RabbitMQ with mirrored queues."),
     ("NATS Harbor queue", "The Harbor queue now runs NATS JetStream."),
     "What does the Harbor queue run on?", "NATS", "RabbitMQ"),
    (("Legacy auth token", "The Legacy auth token lasts 30 days."),
     ("New auth token", "The New auth token lasts 7 days."),
     "What is the auth token?", "7 days", "30 days"),
    (("Old API endpoint", "The Old API endpoint is /v1/orders."),
     ("Updated API endpoint", "The Updated API endpoint is /v2/orders."),
     "What is the API endpoint?", "/v2/orders", "/v1/orders"),
], ids=["same-project-key", "harbor-rabbitmq-to-nats", "reworded-title", "title-with-extra-word",
        "status-value-in-title", "value-named-in-title", "legacy-to-new", "old-to-updated"])
def test_same_subject_notes_still_warn_and_keep_the_newer_one(tmp_path, old, new, question, kept, gone):
    answer = ask(tmp_path, {"old.md": NOTE.format(date="2025-02-01", title=old[0], text=old[1]),
                            "new.md": NOTE.format(date="2026-02-01", title=new[0], text=new[1])}, question)
    assert "old.md may be out of date (not marked)" in answer and "new.md is newer" in answer, answer
    assert kept in answer and gone not in answer
