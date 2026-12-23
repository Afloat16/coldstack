import json
import subprocess
import sys
from pathlib import Path

RUN = Path(__file__).resolve().parents[1] / "benchmarks/multihop_reasoning/run.py"


def test_the_200_question_multi_note_benchmark_keeps_its_score(tmp_path):
    out = tmp_path / "rows.json"
    subprocess.run([sys.executable, "-B", str(RUN), "--json", str(out)], check=True, capture_output=True)
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert len(rows) == 200
    assert sum(r["passed"] for r in rows) >= 166
    assert sum(r["old_shown"] for r in rows) <= 15
