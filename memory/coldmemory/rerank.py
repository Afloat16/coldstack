"""Optional graded reranking: every candidate is judged in one call, on one scale, beside the others.

Off unless COLDMEMORY_RERANK_COMMAND names a program or an Engine is given a `grader`. The program gets the query and
the candidate excerpts as JSON on stdin, so a hosted one sends those excerpts wherever it runs. Any failure keeps the
local order."""

import json
import os
import shlex
import subprocess

SCALE = {"3": "answers the question", "2": "holds part of the answer", "1": "same topic only", "0": "irrelevant"}


class Command:
    """Run one program per question. It prints {"grades": [...]}, one whole number from 0 to 3 per candidate."""

    def __init__(self, command, timeout=10.0):
        self.argv, self.timeout = shlex.split(command), timeout

    def __call__(self, query, passages):
        asked = {"query": query, "scale": SCALE, "candidates": [{"id": n, "text": t} for n, t in enumerate(passages)]}
        done = subprocess.run(self.argv, input=json.dumps(asked), capture_output=True, text=True, timeout=self.timeout,
                              check=True)
        return json.loads(done.stdout)["grades"]


def from_env():
    command = os.environ.get("COLDMEMORY_RERANK_COMMAND", "").strip()
    return Command(command) if command else None


def grades(grader, query, passages):
    """The grades, or None when the grader fails or does not return one whole number from 0 to 3 per passage."""
    try:
        found = grader(query, passages)
        if len(found) == len(passages) and all(type(g) is int and 0 <= g <= 3 for g in found):
            return list(found)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return None
