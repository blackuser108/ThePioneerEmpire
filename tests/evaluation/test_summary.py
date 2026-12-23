"""Offline aggregation checks: missing data stays missing, never folded to zero."""
import unittest

from evaluation.summary import rollup


class SummaryTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(rollup([])["trials"], 0)
        self.assertIsNone(rollup([])["complete"])

    def test_all_pass(self):
        rows = [dict(tokens=10, seconds=5, verdict="PASS", score=1.0) for _ in range(3)]
        r = rollup(rows)
        self.assertTrue(r["complete"])
        self.assertEqual(r["tokens"], 30)
        self.assertEqual(r["seconds_median"], 5)

    def test_missing_score_not_pass(self):
        rows = [dict(tokens=10, seconds=5, verdict="PASS", score=1.0),
                dict(tokens=10, seconds=5, verdict="PASS", score=None)]
        r = rollup(rows)
        self.assertIsNone(r["complete"])
        self.assertEqual(r["scored"], 1)

    def test_repair_not_complete(self):
        rows = [dict(tokens=10, seconds=5, verdict="REPAIR", score=1.0),
                dict(tokens=10, seconds=5, verdict="PASS", score=1.0),
                dict(tokens=10, seconds=5, verdict="PASS", score=1.0)]
        self.assertFalse(rollup(rows)["complete"])

    def test_missing_tokens_stay_none(self):
        rows = [dict(tokens=None, seconds=5, verdict="PASS", score=1.0),
                dict(tokens=None, seconds=5, verdict="PASS", score=1.0)]
        r = rollup(rows)
        self.assertIsNone(r["tokens"])
        self.assertTrue(r["complete"])

    def test_zero_score_counted(self):
        rows = [dict(tokens=1, seconds=2, verdict="PASS", score=0.0),
                dict(tokens=1, seconds=2, verdict="PASS", score=1.0),
                dict(tokens=1, seconds=2, verdict="PASS", score=1.0)]
        self.assertEqual(rollup(rows)["zero_score"], 1)

    def test_p95(self):
        rows = [dict(tokens=1, seconds=s, verdict="PASS", score=1.0)
                for s in (10, 20, 30, 40, 50, 60, 70, 80, 90, 100)]
        self.assertEqual(rollup(rows)["seconds_p95"], 100)
        self.assertEqual(rollup(rows)["seconds_median"], 60)


if __name__ == "__main__":
    unittest.main()
