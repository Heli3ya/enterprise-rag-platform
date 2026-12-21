"""Subtask 1/3 support: scoped snapshot and hierarchy write-back in Neo4j."""

import unittest

import graph
from community_detection import build_hierarchy


class RecordingDriver:
    def __init__(self):
        self.statements = []

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))

        if "AS key" in query:
            return [
                {
                    "key": f"n{index}",
                    "name": f"موجودیت {index}",
                    "kind": "Organization",
                    "description": "توضیح",
                    "document_ids": [90],
                }
                for index in range(2)
            ], None, ()
        if "AS source" in query:
            return [
                {
                    "source": "n0", "target": "n1", "kind": "RELATED_TO",
                    "weight": 0.8, "document_id": 90,
                },
                {
                    "source": "n0", "target": "n1", "kind": "MENTIONS",
                    "weight": 0.4, "document_id": 91,
                },
            ], None, ()
        return [], None, ()


def hierarchy_payload():
    nodes = ["n0", "n1", "n2", "n3"]
    edges = [
        ("n0", "n1", 1.0), ("n0", "n2", 1.0), ("n1", "n2", 1.0),
        ("n2", "n3", 0.1),
    ]
    return build_hierarchy(nodes, edges, tenant_id=7, department_id=2).as_payload()


class CommunityGraphWriteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = RecordingDriver()
        graph._driver = self.driver
        graph._schema_ready = True

    async def asyncTearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def test_snapshot_is_scoped_and_averages_edge_weights(self):
        result = await graph.community_graph_snapshot(7, 2)

        self.assertEqual(len(result["nodes"]), 2)
        self.assertEqual(len(result["edges"]), 1)
        self.assertAlmostEqual(result["edges"][0]["weight"], 0.6)
        self.assertEqual(result["edges"][0]["document_ids"], [90, 91])

        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 7)
            self.assertEqual(params["department_id"], 2)
            self.assertIn("tenant_id", query)
            self.assertIn("department_id", query)

        node_query = next(query for query, _ in self.driver.statements if "AS key" in query)
        self.assertIn("n.entity_type IS NOT NULL", node_query)

        edge_query = next(query for query, _ in self.driver.statements if "AS source" in query)
        self.assertIn("b.tenant_id = $tenant_id", edge_query)
        self.assertIn("b.department_id = $department_id", edge_query)

    async def test_hierarchy_write_is_scoped_and_uses_valid_cypher(self):
        result = await graph.write_community_hierarchy(7, 2, hierarchy_payload())

        self.assertEqual(result["levels"], 2)
        self.assertGreater(result["communities_written"], 1)
        self.assertEqual(
            result["memberships_written"],
            sum(
                len(community["members"])
                for level in hierarchy_payload()["levels"]
                for community in level
            ),
        )

        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 7)
            self.assertEqual(params["department_id"], 2)
            self.assertNotIn("}}", query)

            if "MERGE" in query and "[r:" in query:
                self.assertIn("}]->(", query)

        stale = [
            params for query, params in self.driver.statements
            if "DETACH DELETE m" in query
        ]
        self.assertEqual(len(stale), 1)
        self.assertTrue(stale[0]["community_ids"])

        contains = [
            query for query, _ in self.driver.statements
            if "CONTAINS" in query and "MERGE" in query
        ]
        self.assertTrue(contains)
        self.assertTrue(all("community_id: $community_id" in query for query in contains))

        assignments = [
            query for query, _ in self.driver.statements
            if "e.community_level" in query
        ]
        self.assertTrue(assignments)
        self.assertTrue(
            all("e.community_ids" in query for query in assignments)
        )

    async def test_foreign_community_id_is_rejected(self):
        payload = hierarchy_payload()
        payload["levels"][0][0]["community_id"] = "8:2:L0:C00"

        with self.assertRaises(graph.GraphScopeError):
            await graph.write_community_hierarchy(7, 2, payload)

    async def test_invalid_scope_is_rejected_before_writing(self):
        with self.assertRaises(graph.GraphScopeError):
            await graph.community_graph_snapshot(0, 2)
        with self.assertRaises(graph.GraphScopeError):
            await graph.write_community_hierarchy(7, -1, hierarchy_payload())

        self.assertEqual(self.driver.statements, [])


if __name__ == "__main__":
    unittest.main()
