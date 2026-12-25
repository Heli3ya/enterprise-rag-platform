"""Unit tests for FaMTEB retrieval metrics and dataset helpers (DKH-13/2)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evaluation import famteb_benchmark as fb  # noqa: E402


class TestIrMetrics(unittest.TestCase):
    def test_ndcg_at_k_perfect_and_inverted_rankings(self):
        qrels = {"a": 1.0, "b": 1.0}
        self.assertAlmostEqual(fb.ndcg_at_k(qrels, ["a", "b"], k=2), 1.0)
        self.assertAlmostEqual(fb.ndcg_at_k(qrels, ["z", "a", "b"], k=2), 0.3869, places=4)
        self.assertEqual(fb.ndcg_at_k({}, ["a", "b"], k=10), 0.0)

    def test_mrr_first_relevant_position(self):
        qrels = {"doc2": 1.0}
        self.assertEqual(fb.mrr(qrels, ["doc1", "doc2", "doc3"]), 0.5)
        self.assertEqual(fb.mrr(qrels, ["doc1", "doc3"]), 0.0)

    def test_recall_at_k_counts_only_top_k(self):
        qrels = {"a": 1.0, "b": 1.0}
        self.assertAlmostEqual(fb.recall_at_k(qrels, ["b", "z", "a"], k=2), 0.5)
        self.assertAlmostEqual(fb.recall_at_k(qrels, ["b", "a"], k=2), 1.0)
        self.assertEqual(fb.recall_at_k({}, ["a"], k=10), 0.0)

    def test_evaluate_ranking_averages_over_judged_queries(self):
        qrels = {"q1": {"a": 1.0}, "q2": {"b": 1.0}}
        rankings = {"q1": ["a", "x"], "q2": ["x", "b"]}
        metrics = fb.evaluate_ranking(qrels, rankings, k=10)
        self.assertEqual(metrics["queries"], 2)
        self.assertAlmostEqual(metrics["mrr"], 0.75)
        self.assertAlmostEqual(metrics["recall_at_10"], 1.0)


class TestDatasetLoaders(unittest.TestCase):
    def test_load_famteb_subset_and_customer_benchmark(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = {
                "dataset": "test-famteb",
                "queries": [{"_id": "q1", "text": "پرسش"}],
                "corpus": [{"_id": "d1", "text": "سند"}, {"_id": "d2", "text": "سند"}],
                "qrels": [
                    {"query-id": "q1", "corpus-id": "d1", "score": 1},
                    {"query-id": "q1", "corpus-id": "d2", "score": 0},
                ],
            }
            fa_path = root / "subset.json"
            fa_path.write_text(json.dumps(fa), encoding="utf-8")
            loaded = fb.load_famteb_subset(fa_path)
            self.assertEqual(loaded["queries"], [("q1", "پرسش")])
            self.assertEqual(loaded["qrels_by_query"]["q1"]["d1"], 1.0)

            corpus_dir = root / "corpus"
            corpus_dir.mkdir()
            (corpus_dir / "doc-a.txt").write_text("محتوای سند الف", encoding="utf-8")
            questions = root / "questions.jsonl"
            questions.write_text(
                json.dumps(
                    {
                        "id": "mh-1",
                        "question": "پرسش ترکیبی؟",
                        "required_documents": ["doc-a.txt", "missing.txt"],
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            customer = fb.load_customer_benchmark(corpus_dir, questions)
            self.assertEqual(customer["qrels_by_query"]["mh-1"], {"doc-a": 1.0})


if __name__ == "__main__":
    unittest.main()
