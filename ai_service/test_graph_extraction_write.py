"""Subtask 4: graph writes and lifecycle cleanup for extracted entities."""

import unittest

import graph


class WriteDriver:
    def __init__(self):
        self.statements = []
        self.applied = 0

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))
        if "RETURN count" in query:
            return [{"total": 2}], None, ()
        return [], None, ()


class GraphWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        graph._driver = None
        graph._schema_ready = False

    def tearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def test_upsert_is_scoped_and_resolves_relationship_endpoints(self):
        driver = WriteDriver()
        graph._driver = driver

        result = await graph.upsert_extracted_graph(
            tenant_id=7,
            department_id=2,
            document_id=44,
            chunk_ids=[10, 11],
            entities=[
                {"name": "قرارداد الف", "type": "Contract", "node_key": "7:2:Contract:قرارداد الف",
                 "description": "بند", "aliases": ["قرارداد  الف"]},
                {"name": "دپارتمان منابع انسانی", "type": "Department",
                 "node_key": "7:2:Department:دپارتمان منابع انسانی", "aliases": []},
            ],
            relationships=[
                {"source": "قرارداد الف", "target": "دپارتمان منابع انسانی",
                 "type": "MENTIONS", "weight": 0.8},
                {"source": "قرارداد الف", "target": "unknown", "type": "MENTIONS", "weight": 0.5},
            ],
        )

        self.assertEqual(result["entities_written"], 2)
        self.assertEqual(result["relationships_written"], 1)
        self.assertTrue(graph._schema_ready)

        writes = [params for query, params in driver.statements if "MERGE" in query]
        self.assertEqual(len(writes), 3)
        for params in writes:
            self.assertEqual(params["tenant_id"], 7)
            self.assertEqual(params["department_id"], 2)
            self.assertEqual(params["document_id"], 44)

        self.assertTrue(
            any("n.document_ids" in query for query, _ in driver.statements)
        )
        # Neo4j rejects the literal "}}" a naive f-string leaves behind.
        for query, _ in driver.statements:
            self.assertNotIn("}}", query)

    async def test_schema_is_applied_only_once_per_process(self):
        driver = WriteDriver()
        graph._driver = driver

        payload = dict(
            tenant_id=7,
            department_id=2,
            document_id=44,
            chunk_ids=[10],
            entities=[],
            relationships=[],
        )
        await graph.upsert_extracted_graph(**payload)
        first = len(driver.statements)

        await graph.upsert_extracted_graph(**payload)

        self.assertEqual(len(driver.statements), first)

    async def test_cleanup_removes_only_the_document_and_orphans(self):
        driver = WriteDriver()
        graph._driver = driver

        result = await graph.cleanup_document_graph(
            tenant_id=7,
            department_id=2,
            document_id=44,
            chunk_ids=[10, 11],
        )

        self.assertEqual(result["nodes_detached"], 2)
        self.assertEqual(result["relationships_deleted"], 2)
        self.assertEqual(result["orphans_deleted"], 2)
        self.assertEqual(result["chunks_deleted"], 2)
        self.assertEqual(result["documents_deleted"], 2)

        scoped = [
            (query, params) for query, params in driver.statements
            if "tenant_id" in params
        ]
        self.assertEqual(len(scoped), 5)

        for query, params in scoped:
            self.assertEqual(params["tenant_id"], 7)
            self.assertEqual(params["department_id"], 2)
            self.assertTrue(
                any(marker in query for marker in (
                    "n.tenant_id", "r.tenant_id", "c.tenant_id",
                    "d.tenant_id",
                ))
            )

        self.assertTrue(
            any("r.document_id = $document_id" in query for query, _ in scoped)
        )
        edge_delete = next(params for query, params in scoped if "DELETE r" in query)
        self.assertEqual(edge_delete["document_id"], 44)

        detach = next(query for query, _ in driver.statements if "SET n.document_ids" in query)
        self.assertIn("$chunk_ids", detach)
        # Cypher accepts `NOT id IN list`, not `id NOT IN list`.
        self.assertIn("NOT id IN $chunk_ids", detach)
        self.assertNotIn("id NOT IN", detach)

    async def test_scope_validation_rejects_invalid_cleanup(self):
        driver = WriteDriver()
        graph._driver = driver

        with self.assertRaises(graph.GraphScopeError):
            await graph.cleanup_document_graph(
                tenant_id=0, department_id=2, document_id=44,
            )


if __name__ == "__main__":
    unittest.main()
