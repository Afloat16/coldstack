from pathlib import Path
import sys
import unittest
from unittest.mock import patch


def scorer():
    path = Path(__file__).resolve().parents[2] / "benchmarks/memory-arena/local_recall"
    with patch.object(sys, "path", [str(path), *sys.path]):
        import arena
    return arena


class ScoreTests(unittest.TestCase):
    def test_rank_and_miss(self):
        arena = scorer()
        a, b, c = list(arena.DOCS)[:3]
        self.assertEqual(arena.score([[a], [a, b], []], arena.QUERIES[:3]), (1, 2, .5))
        self.assertEqual(arena.score([[b, c, a]], arena.QUERIES[:1]), (0, 1, .333))

    def test_incomplete_output_cannot_raise_score(self):
        arena = scorer()
        with self.assertRaises(ValueError):
            arena.score([], arena.QUERIES)

    def test_invalid_hits_are_rejected(self):
        arena = scorer()
        for hits in [["unindexed"], list(arena.DOCS)[:4], list(arena.DOCS)[:1] * 2]:
            with self.assertRaises(ValueError):
                arena.score([hits], arena.QUERIES[:1])

    def test_same_two_queries_per_record(self):
        arena = scorer()
        self.assertEqual(len(arena.DOCS), 12)
        self.assertEqual([key for _, key in arena.QUERIES], list(arena.DOCS) * 2)
        hits = [[key] for key in arena.DOCS] * 2
        self.assertEqual(arena.score(hits, arena.QUERIES), (24, 24, 1.0))
