import importlib.util
from collections import Counter
from pathlib import Path

from coldmemory.verifier import NO_MATCH

RUN = Path(__file__).resolve().parents[1] / "benchmarks/vs_naive_rag/run.py"
_spec = importlib.util.spec_from_file_location("vs_naive_rag_run", RUN)
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)


def test_generated_vaults_have_the_promised_shape(tmp_path):
    for domain in bench.DOMAINS:
        questions = bench.generate(tmp_path / domain, domain, bench.SEED)
        assert len(list((tmp_path / domain).rglob("*.md"))) >= 300
        assert Counter(q["slice"] for q in questions) == {s: bench.PER_SLICE for s in bench.SLICES}
        assert len({q["query"] for q in questions}) == len(questions)
        text = "\n".join(p.read_text() for p in (tmp_path / domain).rglob("*.md"))
        for q in questions:
            for key in ("evidence", "current", "stale"):
                if key in q:
                    assert q[key] in text, q
    again = bench.generate(tmp_path / "again", "homelab", bench.SEED)
    assert again == bench.generate(tmp_path / "twice", "homelab", bench.SEED)


def test_judge_counts_only_unmarked_stale_lines_as_bleed():
    q = {"slice": "updated", "current": "The release day for X Y is Friday.", "stale": "The release day for X Y is Monday."}
    plain = "The release day for X Y is Monday.\nThe release day for X Y is Friday."
    assert bench.judge(q, plain) == (False, True)
    marked = ("Verified Sources\n- a.md:3 [current]\n  \"The release day for X Y is Friday.\"\n"
              "- b.md:4 [STALE, no current replacement found]\n  \"The release day for X Y is Monday.\"")
    assert bench.judge(q, marked) == (True, False)
    conflict = ("Verified Sources\n- a.md:3 [current]\n  \"The release day for X Y is Friday.\"\n"
                "- b.md:4 [current]\n  \"The release day for X Y is Monday.\"\nStale notes\n"
                "- Possible conflict: a.md and b.md disagree, and nothing marks or dates either one as newer")
    assert bench.judge(q, conflict) == (False, False)
    abstain = {"slice": "abstain", "distractors": ["The staging port for X Y is 8000."]}
    assert bench.judge(abstain, NO_MATCH) == (True, False)
    assert bench.judge(abstain, "The staging port for X Y is 8000.") == (False, False)


def test_chunk_bm25_returns_top_k_windows_with_the_needle(tmp_path):
    root = tmp_path / "v"
    questions = bench.generate(root, "sales-pipeline", bench.SEED)
    rag = bench.ChunkBm25(root, bench._documents(root))
    needle = next(q for q in questions if q["slice"] == "exact")
    text = rag.ask(needle["query"])
    assert text.count("\n[") + 1 == bench.TOP_K
    assert needle["evidence"] in text
