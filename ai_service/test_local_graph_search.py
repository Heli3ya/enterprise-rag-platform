"""Subtask 2: bounded, tenant/department scoped local graph traversal."""

import unittest

import graph


ANCHOR = {
    "key": "1:2:Organization:شرکت آریا",
    "name": "شرکت آریا",
    "kind": "Organization",
    "document_ids": [90],
    "chunk_ids": [900],
}


class RecordingDriver:
    def __init__(self):
        self.statements = []

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))

        if "AS key" in query:
            return [
                dict(ANCHOR, document_ids=[90, 91], chunk_ids=[900, 901]),
                {
                    "key": "1:2:Project:پروژه الف",
                    "name": "پروژه الف",
                    "kind": "Project",
                    "document_ids": [91],
                    "chunk_ids": [901],
                },
            ], None, ()
        if "AS nodes" in query:
            return [
                {
                    "nodes": [
                        dict(ANCHOR),
                        {
                            "key": "1:2:Project:پروژه الف",
                            "name": "پروژه الف",
                            "kind": "Project",
                            "document_ids": [91],
                            "chunk_ids": [901],
                        },
                    ],
                    "links": [
                        {
                            "source": ANCHOR["key"],
                            "type": "RELATED_TO",
                            "target": "1:2:Project:پروژه الف",
                            "document_id": 91,
                        }
                    ],
                }
            ], None, ()
        return [], None, ()


class LocalGraphSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = RecordingDriver()
        graph._driver = self.driver
        graph._schema_ready = True

    async def asyncTearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def test_entity_lookup_is_scoped_and_matches_aliases(self):
        result = await graph.find_query_entities(
            1, 2, ["آریا", "پروژه"], limit=5
        )

        self.assertEqual(len(result), 2)
        query, params = self.driver.statements[0]

        self.assertEqual(params["tenant_id"], 1)
        self.assertEqual(params["department_id"], 2)
        self.assertEqual(params["terms"], ["آریا", "پروژه"])
        self.assertIn("e.tenant_id = $tenant_id", query)
        self.assertIn("e.department_id = $department_id", query)
        self.assertIn("coalesce(e.aliases, [])", query)

    async def test_empty_terms_never_query_the_graph(self):
        result = await graph.find_query_entities(1, 2, [], limit=5)
        self.assertEqual(result, [])
        self.assertEqual(self.driver.statements, [])

    async def test_traversal_collects_two_hop_provenance(self):
        result = await graph.local_graph_search(1, 2, [ANCHOR], hops=2)

        self.assertEqual(len(result["entities"]), 2)
        self.assertEqual(result["document_ids"], [90, 91])
        self.assertEqual(set(result["chunk_ids"]), {900, 901})
        self.assertEqual(len(result["relationships"]), 1)
        self.assertEqual(result["relationships"][0]["type"], "RELATED_TO")

        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 1)
            self.assertEqual(params["department_id"], 2)
            self.assertIn("$tenant_id", query)
            self.assertIn("$department_id", query)

        traversal_query = self.driver.statements[0][0]
        self.assertIn("[rels*1..2]", traversal_query)
        self.assertIn("neighbor.tenant_id = $tenant_id", traversal_query)
        self.assertIn("r.department_id = $department_id", traversal_query)
        self.assertNotIn("}}", traversal_query)

    async def test_one_hop_is_supported(self):
        await graph.local_graph_search(1, 2, [ANCHOR], hops=1)
        self.assertIn("[rels*1..1]", self.driver.statements[0][0])

    async def test_three_hops_are_supported_for_hop_tuning(self):
        # DKH-13 subtask 4 profiles MAX_HOPS; the traversal layer therefore
        # accepts the bounded 1..3 range while the service default stays 2.
        await graph.local_graph_search(1, 2, [ANCHOR], hops=3)
        self.assertIn("[rels*1..3]", self.driver.statements[0][0])

    async def test_invalid_hops_and_scope_are_rejected_before_query(self):
        with self.assertRaises(graph.GraphScopeError):
            await graph.local_graph_search(1, 2, [ANCHOR], hops=4)
        with self.assertRaises(graph.GraphScopeError):
            await graph.local_graph_search(0, 2, [ANCHOR])

        self.assertEqual(self.driver.statements, [])


if __name__ == "__main__":
    unittest.main()
