"""Subtask 3: graph schema, composite keys, indexes and tenant isolation."""

import unittest

import graph


class RecordingDriver:
    def __init__(self):
        self.statements = []

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))

        if query.startswith("MATCH (n)"):
            tenant = parameters["tenant_id"]
            if tenant > 1_000_000:  # the deliberate foreign-tenant probe
                return [{"total": 0}], None, ()
            return [
                {"labels": ["Entity"], "total": 1},
                {"labels": ["Document"], "total": 1},
                {"labels": ["Chunk"], "total": 1},
                {"labels": ["Community"], "total": 1},
            ], None, ()

        return [], None, ()


class GraphSchemaTests(unittest.IsolatedAsyncioTestCase):
    def test_all_four_labels_have_composite_uniqueness(self):
        self.assertEqual(len(graph.CONSTRAINTS), 4)

        for label, key in graph.LABEL_KEYS.items():
            matching = [c for c in graph.CONSTRAINTS if f"(n:{label})" in c]

            self.assertEqual(len(matching), 1)
            self.assertIn("tenant_id", matching[0])
            self.assertIn("department_id", matching[0])
            self.assertIn(f"n.{key}", matching[0])
            self.assertIn("IS UNIQUE", matching[0])

    def test_indexes_cover_the_tenant_department_pair(self):
        self.assertEqual(len(graph.NODE_SCOPE_INDEXES), 4)
        self.assertEqual(len(graph.RELATIONSHIP_SCOPE_INDEXES), 3)

        for statement in graph.NODE_SCOPE_INDEXES:
            self.assertIn("n.tenant_id, n.department_id", statement)

        for statement in graph.RELATIONSHIP_SCOPE_INDEXES:
            self.assertIn("r.tenant_id, r.department_id", statement)

    def test_all_three_relationship_types_are_declared(self):
        self.assertEqual(
            set(graph.RELATIONSHIP_TYPES),
            {"MENTIONS", "RELATED_TO", "BELONGS_TO"},
        )
        for rel in graph.RELATIONSHIP_TYPES:
            self.assertTrue(any(f":{rel}]" in s for s in graph.RELATIONSHIP_SCOPE_INDEXES))

    def test_scope_validation_rejects_missing_or_false_scope(self):
        for bad in (None, 0, -1, "1", True, 1.5):
            with self.assertRaises(graph.GraphScopeError):
                graph.validate_scope(bad, 1)
            with self.assertRaises(graph.GraphScopeError):
                graph.validate_scope(1, bad)

        self.assertEqual(graph.validate_scope(7, 2), (7, 2))

    def test_generated_queries_parameterize_scope(self):
        query, params = graph.scoped_match_query("Document", "d", 7, 2)
        self.assertIn("d.tenant_id = $tenant_id", query)
        self.assertIn("d.department_id = $department_id", query)
        self.assertEqual(params, {"tenant_id": 7, "department_id": 2})

        with self.assertRaises(graph.GraphScopeError):
            graph.scoped_match_query("Secret", "s", 7, 2)
        with self.assertRaises(graph.GraphScopeError):
            graph.scoped_match_query("Document", "d; DROP", 7, 2)

    def test_node_merge_binds_the_local_key_as_a_parameter(self):
        query, params = graph.merge_node_query("Chunk", "c", 7, 2)
        self.assertIn("tenant_id: $tenant_id", query)
        self.assertIn("department_id: $department_id", query)
        self.assertIn("chunk_id: $key", query)
        self.assertIsNone(params["key"])

        bound = graph.bind_key(params, "INV-1402")
        self.assertEqual(bound["key"], "INV-1402")
        self.assertNotIn("INV-1402", query)

    def test_relationship_merge_stamps_both_scope_fields(self):
        query = graph.merge_relationship_query("MENTIONS", "d", "e")
        self.assertIn("[r:MENTIONS {", query)
        self.assertIn("tenant_id: $tenant_id", query)
        self.assertIn("department_id: $department_id", query)
        self.assertNotIn("}}", query)
        self.assertIn("}]->(", query)

        with self.assertRaises(graph.GraphScopeError):
            graph.merge_relationship_query("DROPS", "d", "e")

    async def test_schema_ddl_is_executed_idempotently(self):
        driver = RecordingDriver()
        graph._driver = driver

        applied = await graph.apply_schema()

        statements = [query for query, _params in driver.statements]
        self.assertEqual(
            statements,
            list(graph.CONSTRAINTS)
            + list(graph.NODE_SCOPE_INDEXES)
            + list(graph.RELATIONSHIP_SCOPE_INDEXES),
        )
        self.assertEqual(len(applied["constraints"]), 4)
        self.assertTrue(applied["indexes"])

        graph._driver = None

    async def test_seed_inserts_all_labels_and_edges_without_crossing_tenants(self):
        driver = RecordingDriver()
        graph._driver = driver

        result = await graph.seed_sample_graph(7, 2)

        self.assertTrue(result["isolated"])
        self.assertEqual(result["foreign_tenant_visible_nodes"], 0)
        self.assertEqual(set(result["nodes"]), set(graph.LABEL_KEYS))
        self.assertEqual(set(result["relationships"]), set(graph.RELATIONSHIP_TYPES))

        for query, params in driver.statements:
            if query.startswith("MERGE"):
                self.assertIn("tenant_id", params)
                self.assertIn("department_id", params)
                self.assertIn(params["tenant_id"], (7, 1_000_007))
                self.assertEqual(params["department_id"], 2)

        graph._driver = None


if __name__ == "__main__":
    unittest.main()
