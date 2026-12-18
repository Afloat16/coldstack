import importlib.util
from collections import Counter
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "benchmarks/dolphinbench_eval.py"
SPEC = importlib.util.spec_from_file_location("dolphinbench_eval", PATH)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


def notes(root):
    return {p.name: p.read_text() for p in sorted(root.iterdir())}


def test_same_seed_writes_the_same_notes_and_tasks(tmp_path):
    first, second = bench.generate(tmp_path / "a"), bench.generate(tmp_path / "b")
    assert notes(tmp_path / "a") == notes(tmp_path / "b")
    assert bench.tasks(first) == bench.tasks(second)
    assert len(notes(tmp_path / "a")) == bench.SESSIONS


def test_tasks_cover_every_family_and_each_answer_is_in_the_newest_note(tmp_path):
    world = bench.generate(tmp_path)
    todo = bench.tasks(world)
    assert len(todo) >= 300
    assert set(Counter(t["family"] for t in todo)) == {"recall", "update", "stale", "multihop"}
    texts = notes(tmp_path)
    for task in todo:
        key = task.get("owner", task["entity"])
        holders = sorted(name for name, text in texts.items() if bench._has(text, key)
                         and bench._has(text, str(task["expect"])))
        assert holders, task
        if task["stale"]:
            olds = [name for name, text in texts.items() if bench._has(text, key)
                    and any(bench._has(text, str(old)) for old in task["stale"])]
            assert max(holders) > min(olds), task


def test_grade_scores_the_first_matching_quote_and_stale_bleed():
    task = dict(family="stale", attr="price", entity="Alden Payroll", expect=3550, stale=[5000],
                stale_days=["2026-01-29"], sibling="Alder Payroll")
    good = ('Verified Sources\n- notes/b.md:5 [current]\n  "- Alden Payroll renegotiated; the contract price is now '
            '3550 dollars per month."\n')
    bad = ('Verified Sources\n- notes/a.md:5 [current]\n  "- The Alden Payroll contract price is 5000 dollars per '
           'month."\n' + good.split("\n", 1)[1])
    assert bench.grade(task, good) == dict(correct=True, bleed=False, confused=False, flagged=False)
    assert bench.grade(task, bad) == dict(correct=False, bleed=True, confused=False, flagged=False)
    other = good + "Stale notes\n- notes/2026-02-03-session-030.md may be out of date.\n"
    exact = good + "Stale notes\n- notes/2026-01-29-session-025.md may be out of date.\n"
    assert not bench.grade(task, other)["flagged"]
    assert bench.grade(task, exact)["flagged"]


def test_summary_reports_the_seed_that_made_the_corpus(tmp_path):
    world = bench.generate(tmp_path, seed=11)
    row = dict(bench.tasks(world)[0], correct=True, bleed=False, confused=False, flagged=False, ms=1.0, tokens=10)
    assert bench.summarize([row], world, 1.0, 11)["seed"] == 11
