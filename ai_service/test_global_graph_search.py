"""Subtask 3: Global Graph Search (Map-Reduce over community summaries)."""

import unittest
from unittest.mock import patch

import global_graph_search as ggs


VECTOR = [0.01] * 384


class FakeCursor:
    def __init__(self):
        self.query = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params):
        self.query = query
        self.params = params

    @property
    def description(self):
        return [
            ("community_id",), ("level",), ("title",), ("summary_fa",),
            ("summary_en",), ("key_points",), ("source_documents",),
            ("similarity",),
        ]

    def fetchall(self):
        return [
            (
                "1:2:L1:C00", 1, "قراردادها", "خلاصه اول", "First summary",
                ["نکته یک", "نکته یک"], [90], 0.91,
            ),
            (
                "1:2:L1:C01", 1, "پروژه الف", "خلاصه دوم", "Second summary",
                ["نکته دو"], [91], 0.87,
            ),
        ]


class FakeConnection:
    def __init__(self):
        self.cursor_obj = FakeCursor()

    def cursor(self):
        return self.cursor_obj


class GlobalGraphSearchTests(unittest.TestCase):
    def test_search_is_pgvector_and_scope_filtered(self):
        connection = FakeConnection()

        with (
            patch.object(ggs, "get_db_connection", return_value=connection),
            patch.object(ggs, "release_db_connection") as release,
        ):
            rows = ggs.search_communities(VECTOR, 1, 2, limit=5)

        self.assertEqual(len(rows), 2)
        query = connection.cursor_obj.query
        params = connection.cursor_obj.params

        self.assertIn("summary_vector <=> %s::vector", query)
        self.assertIn("FROM documents_graphcommunitysummary", query)
        self.assertIn("WHERE tenant_id = %s AND department_id = %s", query)
        self.assertEqual(params[1], 1)
        self.assertEqual(params[2], 2)
        release.assert_called_once()

    def test_invalid_scope_or_vector_is_rejected(self):
        with self.assertRaises(ValueError):
            ggs.search_communities(VECTOR, 0, 2)
        with self.assertRaises(ValueError):
            ggs.search_communities([0.1], 1, 2)

    def test_map_deduplicates_points_and_keeps_provenance(self):
        card = ggs.map_community(
            {
                "community_id": "1:2:L1:C00",
                "level": 1,
                "title": "قراردادها",
                "summary_fa": "خلاصه معتبر",
                "key_points": ["نکته یک", "نکته یک"],
                "source_documents": [90, "90", 91],
                "similarity": 0.9,
            }
        )

        self.assertEqual(card["key_points"], ["نکته یک"])
        self.assertEqual(card["document_ids"], [90, 91])
        self.assertIn("اسناد مرتبط: 90, 91", card["text"])
        self.assertEqual(card["similarity"], 0.9)

    def test_map_falls_back_to_evidence_only_summary(self):
        card = ggs.map_community(
            {
                "community_id": "1:2:L1:C01",
                "summary_fa": "خلاصهای که از متن اسناد استخراج شد",
                "key_points": [],
                "source_documents": [91],
            }
        )
        self.assertEqual(len(card["key_points"]), 1)
        self.assertIn("استخراج شد", card["key_points"][0])

    def test_reduce_deduplicates_across_communities_and_unions_documents(self):
        mapped = [
            ggs.map_community(
                {
                    "community_id": "1:2:L1:C00", "similarity": 0.9,
                    "key_points": ["نکته مشترک", "نکته اول"],
                    "source_documents": [90],
                }
            ),
            ggs.map_community(
                {
                    "community_id": "1:2:L1:C01", "similarity": 0.8,
                    "key_points": ["نکته مشترک", "نکته دوم"],
                    "source_documents": [91],
                }
            ),
        ]

        reduced = ggs.reduce_communities(mapped)

        self.assertEqual(reduced["key_points"], ["نکته مشترک", "نکته اول", "نکته دوم"])
        self.assertEqual(reduced["document_ids"], [90, 91])
        self.assertEqual(
            [item["community_id"] for item in reduced["contexts"]],
            ["1:2:L1:C00", "1:2:L1:C01"],
        )


class GlobalGraphSearchAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_orchestrator_maps_in_parallel_and_reduces(self):
        rows = [
            {
                "community_id": "1:2:L1:C00", "similarity": 0.9,
                "key_points": ["نکته"], "source_documents": [90],
            },
            {
                "community_id": "1:2:L1:C01", "similarity": 0.8,
                "key_points": ["نکته دیگر"], "source_documents": [91],
            },
        ]

        with patch.object(ggs, "search_communities", return_value=rows) as search:
            result = await ggs.global_graph_search(
                "خلاصه تمام اسناد", VECTOR, 1, 2, limit=2
            )

        search.assert_called_once_with(VECTOR, 1, 2, 2)
        self.assertEqual(result["tenant_id"], 1)
        self.assertEqual(result["department_id"], 2)
        self.assertEqual(result["document_ids"], [90, 91])
        self.assertEqual(len(result["communities"]), 2)


if __name__ == "__main__":
    unittest.main()
