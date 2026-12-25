"""Unit tests for GraphRAG latency profiling helpers (DKH-13/4)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from evaluation import profile_graph_latency as pl  # noqa: E402


class TestProfilingHelpers(unittest.TestCase):
    def test_percentile_interpolation(self):
        self.assertEqual(pl.percentile([], 95), 0.0)
        self.assertEqual(pl.percentile([10, 20, 30, 40], 50), 25.0)
        self.assertAlmostEqual(pl.percentile([10, 20, 30, 40], 95), 38.5)

    def test_stratified_sample_keeps_both_routes(self):
        rows = [
            {"id": f"l-{i}", "route": "local_graph"} for i in range(10)
        ] + [
            {"id": f"g-{i}", "route": "global_graph"} for i in range(10)
        ]
        sample = pl._select_sample(rows, per_route=4)
        self.assertEqual(len(sample), 8)
        self.assertEqual(sum(r["route"] == "local_graph" for r in sample), 4)
        self.assertEqual(sum(r["route"] == "global_graph" for r in sample), 4)

    def test_gold_document_helpers(self):
        row = {"required_documents": ["01-سیاست.txt", "02-ریسک.txt"]}
        self.assertEqual(pl._gold_documents(row), {"01-سیاست", "02-ریسک"})
        results = [
            {"document_title": "01-سیاست.txt"},
            {"document_title": "99-حاشیه.txt"},
        ]
        self.assertEqual(pl._retained_gold(results, pl._gold_documents(row)), 1)

    def test_markdown_contains_recommended_settings(self):
        report = {
            "generated_at": "2026-12-25T00:00:00+00:00",
            "scope": {"tenant_id": 10, "department_id": 14},
            "sample_questions": 12,
            "modes": {
                "local_hops_1": {
                    "route": "local_graph",
                    "hops": 1,
                    "limit": 5,
                    "p50_latency_ms": 280.0,
                    "p95_latency_ms": 950.0,
                    "mean_prompt_tokens_at_default": 1200.0,
                    "gold_doc_recall": 0.91,
                    "errors": 0,
                },
                "local_hops_2": {
                    "route": "local_graph",
                    "hops": 2,
                    "limit": 5,
                    "p50_latency_ms": 300.0,
                    "p95_latency_ms": 900.0,
                    "mean_prompt_tokens_at_default": 1200.0,
                    "gold_doc_recall": 0.95,
                    "errors": 0,
                }
            },
            "context_budgets": {
                "1400": {
                    "mean_prompt_tokens": 1200.0,
                    "p95_prompt_tokens": 1500.0,
                    "gold_retention": 0.98,
                    "token_reduction_vs_3200": 0.45,
                },
                "3200": {
                    "mean_prompt_tokens": 1900.0,
                    "p95_prompt_tokens": 2400.0,
                    "gold_retention": 0.98,
                    "token_reduction_vs_3200": 0.0,
                },
            },
            "recommended_settings": {
                "AI_GRAPH_MAX_HOPS": 2,
                "MAX_CONTEXT_TOKENS": 1400,
                "smallest_lossless_context_tokens": 1000,
                "baseline_gold_retention": 0.98,
            },
        }
        md = pl.render_markdown(report)
        self.assertIn("AI_GRAPH_MAX_HOPS=2", md)
        self.assertIn("MAX_CONTEXT_TOKENS=1400", md)


if __name__ == "__main__":
    unittest.main()
