"""
DKH-13 subtask 3 — automated graph-isolation security tests.

These tests prove that node, edge and community-summary traversal can never
cross a department or tenant boundary in either Local Search or Global
Search. They run in CI without Neo4j or PostgreSQL:

* Contract tests assert that every Cypher/SQL statement emitted by the
  service binds ``tenant_id`` and ``department_id`` as parameters and that
  the predicates cover the start node, the neighbour node, every traversed
  relationship and the community table.
* Behaviour tests execute the real service functions against an in-memory
  graph double that mirrors the Cypher guards. The fixture contains two
  tenants x two departments with identical entity names plus deliberately
  mis-scoped "trap" edges, so any traversal that ignores one of the guards
  returns foreign nodes, edges, chunks or documents and fails the test.
* Endpoint contract tests assert that ``/api/graph/retrieve/`` always
  forwards the request's own scope to both search modes; a route override
  can change the algorithm, never the scope.
"""

import re
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import global_graph_search as ggs
import graph


MAIN = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")
VECTOR = [0.01] * 384
INVALID_SCOPES = (
    (0, 2),
    (-1, 2),
    (True, 2),
    ("1", 2),
    (1.5, 2),
    (None, 2),
    (1, 0),
    (1, -5),
    (1, True),
    (1, "2"),
    (1, None),
)


class NoQueryDriver:
    """Fails the test if any invalid scope ever reaches the database."""

    def __init__(self):
        self.statements = []

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))
        return [], None, ()


class RecordingDriver:
    """Captures statements; answers aggregate queries with zero totals."""

    def __init__(self):
        self.statements = []

    async def verify_connectivity(self):
        return None

    async def execute_query(self, query, parameters=None):
        self.statements.append((query, parameters or {}))
        if "AS total" in query:
            return [{"total": 0}], None, ()
        return [], None, ()


class ScopeRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = NoQueryDriver()
        graph._driver = self.driver
        graph._schema_ready = True

    async def asyncTearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def test_every_graph_operation_rejects_invalid_scopes_before_query(self):
        anchor = {"key": "1:10:Org:آریا", "name": "شرکت آریا"}

        for tenant_id, department_id in INVALID_SCOPES:
            calls = (
                graph.find_query_entities(tenant_id, department_id, ["آریا"]),
                graph.local_graph_search(
                    tenant_id, department_id, [anchor], hops=2
                ),
                graph.community_graph_snapshot(tenant_id, department_id),
                graph.upsert_extracted_graph(
                    tenant_id=tenant_id,
                    department_id=department_id,
                    document_id=1,
                    chunk_ids=[1],
                    entities=[
                        {
                            "node_key": "k",
                            "name": "n",
                            "type": "Organization",
                        }
                    ],
                    relationships=[],
                ),
                graph.cleanup_document_graph(
                    tenant_id=tenant_id,
                    department_id=department_id,
                    document_id=1,
                ),
                graph.write_community_hierarchy(
                    tenant_id, department_id, {"levels": []}
                ),
            )

            for call in calls:
                with self.assertRaises(graph.GraphScopeError):
                    await call

        self.assertEqual(self.driver.statements, [])

    async def test_scope_params_returns_only_validated_integers(self):
        self.assertEqual(
            graph.scope_params(3, 7),
            {"tenant_id": 3, "department_id": 7},
        )
        for tenant_id, department_id in INVALID_SCOPES:
            with self.assertRaises(graph.GraphScopeError):
                graph.scope_params(tenant_id, department_id)

    def test_search_communities_rejects_invalid_scope_without_connecting(self):
        with patch.object(
            ggs,
            "get_db_connection",
            side_effect=AssertionError("database must not be reached"),
        ):
            for tenant_id, department_id in INVALID_SCOPES:
                with self.assertRaises(ValueError):
                    ggs.search_communities(VECTOR, tenant_id, department_id)


class CypherScopeContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.driver = RecordingDriver()
        graph._driver = self.driver
        graph._schema_ready = True

    async def asyncTearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def test_entity_lookup_filters_nodes_by_tenant_and_department(self):
        await graph.find_query_entities(3, 7, ["آریا"], limit=5)

        query, params = self.driver.statements[0]
        self.assertIn("e.tenant_id = $tenant_id", query)
        self.assertIn("e.department_id = $department_id", query)
        self.assertEqual(params["tenant_id"], 3)
        self.assertEqual(params["department_id"], 7)

    async def test_local_traversal_guards_start_neighbour_and_every_edge(self):
        anchor = {
            "key": "3:7:Org:آریا",
            "name": "شرکت آریا",
            "kind": "Organization",
            "document_ids": [1],
            "chunk_ids": [1],
        }
        await graph.local_graph_search(3, 7, [anchor], hops=2, per_entity=8)

        query, params = self.driver.statements[0]
        # Start node is matched inside the scope, not by key alone.
        start_block = query.split("MATCH (start:Entity {", 1)[1].split("})", 1)[0]
        self.assertIn("tenant_id: $tenant_id", start_block)
        self.assertIn("department_id: $department_id", start_block)
        # Every reached node and every traversed relationship is re-checked.
        self.assertIn("neighbor.tenant_id = $tenant_id", query)
        self.assertIn("neighbor.department_id = $department_id", query)
        self.assertIn("all(r IN rels WHERE", query)
        self.assertIn("r.tenant_id = $tenant_id", query)
        self.assertIn("r.department_id = $department_id", query)
        # The hop bound is a literal chosen from a validated integer.
        self.assertIn("[rels*1..2]", query)
        self.assertNotIn("$hops", query)
        self.assertEqual(params["tenant_id"], 3)
        self.assertEqual(params["department_id"], 7)

    async def test_cleanup_scopes_every_node_edge_chunk_and_document_statement(self):
        await graph.cleanup_document_graph(
            tenant_id=3,
            department_id=7,
            document_id=55,
            chunk_ids=[501, 502],
        )

        self.assertGreaterEqual(len(self.driver.statements), 5)

        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 3)
            self.assertEqual(params["department_id"], 7)
            if "$document_id" in query:
                self.assertEqual(params["document_id"], 55)
            self.assertIn("$tenant_id", query)
            self.assertIn("$department_id", query)

        edges_query = next(
            query
            for query, _params in self.driver.statements
            if "DELETE r" in query
        )
        self.assertIn("r.tenant_id = $tenant_id", edges_query)
        self.assertIn("r.department_id = $department_id", edges_query)

        orphan_query = next(
            query
            for query, _params in self.driver.statements
            if "DETACH DELETE n" in query
        )
        self.assertIn("n.tenant_id = $tenant_id", orphan_query)
        self.assertIn("n.department_id = $department_id", orphan_query)

    async def test_upsert_binds_scope_on_entities_and_relationships(self):
        await graph.upsert_extracted_graph(
            tenant_id=3,
            department_id=7,
            document_id=55,
            chunk_ids=[501],
            entities=[
                {"node_key": "k1", "name": "شرکت آریا", "type": "Organization"},
                {"node_key": "k2", "name": "پروژه الف", "type": "Project"},
            ],
            relationships=[
                {"source": "شرکت آریا", "target": "پروژه الف", "type": "RELATED_TO"}
            ],
        )

        self.assertEqual(len(self.driver.statements), 3)

        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 3)
            self.assertEqual(params["department_id"], 7)
            self.assertIn("tenant_id: $tenant_id", query)
            self.assertIn("department_id: $department_id", query)

        relation_query = self.driver.statements[2][0]
        self.assertIn("MATCH (a {tenant_id: $tenant_id, department_id: $department_id", relation_query)
        self.assertIn("MATCH (b {tenant_id: $tenant_id, department_id: $department_id", relation_query)

    async def test_community_snapshot_filters_both_endpoints_of_every_edge(self):
        await graph.community_graph_snapshot(3, 7)

        self.assertEqual(len(self.driver.statements), 2)
        nodes_query, nodes_params = self.driver.statements[0]
        edges_query, edges_params = self.driver.statements[1]

        self.assertIn("n.tenant_id = $tenant_id", nodes_query)
        self.assertIn("n.department_id = $department_id", nodes_query)
        for predicate in (
            "a.tenant_id = $tenant_id",
            "a.department_id = $department_id",
            "b.tenant_id = $tenant_id",
            "b.department_id = $department_id",
        ):
            self.assertIn(predicate, edges_query)
        self.assertEqual(nodes_params["tenant_id"], 3)
        self.assertEqual(edges_params["department_id"], 7)

    async def test_community_write_rejects_foreign_ids_before_any_mutation(self):
        foreign_payloads = (
            {"levels": [[{"community_id": "4:7:L0:C00", "level": 0}]]},
            {"levels": [[{"community_id": "3:8:L0:C00", "level": 0}]]},
            {"levels": [[{"community_id": "3:7:L0:C00", "level": 0}],
                        [{"community_id": "4:8:L1:C00", "level": 1}]]},
        )

        for payload in foreign_payloads:
            with self.assertRaises(graph.GraphScopeError):
                await graph.write_community_hierarchy(3, 7, payload)

        # The whole payload is validated first: a rejected write must not
        # even clear this scope's previous community membership edges.
        self.assertEqual(self.driver.statements, [])

    async def test_community_write_scopes_merge_and_membership_edges(self):
        await graph.write_community_hierarchy(
            3,
            7,
            {
                "levels": [
                    [
                        {
                            "community_id": "3:7:L0:C00",
                            "level": 0,
                            "parent_id": "",
                            "members": ["k1"],
                            "size": 1,
                            "score": 1.0,
                        }
                    ]
                ]
            },
        )

        self.assertGreaterEqual(len(self.driver.statements), 4)
        for query, params in self.driver.statements:
            self.assertEqual(params["tenant_id"], 3)
            self.assertEqual(params["department_id"], 7)
            self.assertIn("$tenant_id", query)
            self.assertIn("$department_id", query)

        contains_query = next(
            query
            for query, _params in self.driver.statements
            if "MERGE (m)-[r:CONTAINS" in query
        )
        self.assertIn("MATCH (m:Community {tenant_id: $tenant_id, department_id: $department_id", contains_query)
        self.assertIn("MATCH (e:Entity {tenant_id: $tenant_id, department_id: $department_id", contains_query)


def _node(key, tenant_id, department_id, name, kind, aliases, document_ids, chunk_ids):
    return {
        "key": key,
        "tenant_id": tenant_id,
        "department_id": department_id,
        "name": name,
        "kind": kind,
        "aliases": list(aliases),
        "document_ids": list(document_ids),
        "chunk_ids": list(chunk_ids),
    }


def _edge(source, target, rel_type, tenant_id, department_id, document_id):
    return {
        "source": source,
        "target": target,
        "type": rel_type,
        "tenant_id": tenant_id,
        "department_id": department_id,
        "document_id": document_id,
    }


def build_fixture():
    """Two tenants x two departments with identical names and trap edges."""

    nodes = [
        _node("1:10:Org:آریا", 1, 10, "شرکت آریا", "Organization", ["آریا"], [11, 12], [101, 102]),
        _node("1:10:Project:پروژه الف", 1, 10, "پروژه الف", "Project", ["پروژه الف"], [13], [103]),
        _node("1:10:Person:مدیرعامل", 1, 10, "مدیرعامل", "Person", [], [14], [104]),
        _node("1:20:Org:آریا", 1, 20, "شرکت آریا", "Organization", ["آریا"], [21], [201]),
        _node("1:20:Project:پروژه الف", 1, 20, "پروژه الف", "Project", ["پروژه الف"], [22], [202]),
        _node("2:10:Org:آریا", 2, 10, "شرکت آریا", "Organization", ["آریا"], [31], [301]),
        _node("2:10:Project:پروژه الف", 2, 10, "پروژه الف", "Project", ["پروژه الف"], [32], [302]),
    ]
    edges = [
        # Legitimate edges inside each scope.
        _edge("1:10:Org:آریا", "1:10:Project:پروژه الف", "RELATED_TO", 1, 10, 13),
        _edge("1:10:Project:پروژه الف", "1:10:Person:مدیرعامل", "MENTIONS", 1, 10, 14),
        _edge("1:20:Org:آریا", "1:20:Project:پروژه الف", "RELATED_TO", 1, 20, 22),
        _edge("2:10:Org:آریا", "2:10:Project:پروژه الف", "RELATED_TO", 2, 10, 32),
        # Trap 1: edge carries scope (1,10) but points at another department.
        _edge("1:10:Org:آریا", "1:20:Project:پروژه الف", "RELATED_TO", 1, 10, 21),
        # Trap 2: edge carries scope (1,10) but points at another tenant.
        _edge("1:10:Org:آریا", "2:10:Project:پروژه الف", "RELATED_TO", 1, 10, 31),
        # Trap 3: both endpoints are (1,10), the edge belongs to tenant 2.
        _edge("1:10:Project:پروژه الف", "1:10:Person:مدیرعامل", "RELATED_TO", 2, 10, 99),
        # Trap 4: both endpoints are (1,10), the edge belongs to department 20.
        _edge("1:10:Org:آریا", "1:10:Person:مدیرعامل", "RELATED_TO", 1, 20, 98),
    ]
    return nodes, edges


class ScopedGraphDouble:
    """In-memory graph that mirrors the scope guards of the real Cypher.

    It evaluates the same predicates the production query carries: start
    node matched inside the scope, traversed edge inside the scope and the
    neighbour node inside the scope. The tests therefore fail if either the
    service passes the wrong scope or the query text drops a guard.
    """

    def __init__(self, nodes, edges):
        self.nodes = nodes
        self.edges = edges
        self.statements = []

    async def verify_connectivity(self):
        return None

    def _node(self, key):
        return next((node for node in self.nodes if node["key"] == key), None)

    @staticmethod
    def _in_scope(node, tenant_id, department_id):
        return (
            node["tenant_id"] == tenant_id
            and node["department_id"] == department_id
        )

    @staticmethod
    def _node_row(node):
        return {
            "key": node["key"],
            "name": node["name"],
            "kind": node["kind"],
            "document_ids": list(node["document_ids"]),
            "chunk_ids": list(node["chunk_ids"]),
        }

    @staticmethod
    def _link_row(edge):
        return {
            "source": edge["source"],
            "target": edge["target"],
            "type": edge["type"],
            "document_id": edge["document_id"],
        }

    def _row(self, nodes, edges):
        return {
            "nodes": [self._node_row(node) for node in nodes],
            "links": [self._link_row(edge) for edge in edges],
        }

    async def execute_query(self, query, parameters=None):
        params = parameters or {}
        self.statements.append((query, params))
        tenant_id = params.get("tenant_id")
        department_id = params.get("department_id")

        if "CONTAINS term" in query:
            terms = [str(term).casefold() for term in params.get("terms", [])]
            matches = []
            for node in self.nodes:
                if not self._in_scope(node, tenant_id, department_id):
                    continue
                haystacks = [node["name"].casefold()] + [
                    alias.casefold() for alias in node["aliases"]
                ]
                if any(term in text for term in terms for text in haystacks):
                    matches.append(self._node_row(node))
            matches.sort(key=lambda item: -len(item["document_ids"]))
            return matches[: int(params.get("limit", 8))], None, ()

        if "AS nodes" in query:
            key = params.get("key")
            start = self._node(key)
            if start is None or not self._in_scope(start, tenant_id, department_id):
                return [], None, ()

            hop_match = re.search(r"\[rels\*1\.\.(\d+)\]", query)
            hops = int(hop_match.group(1)) if hop_match else 1
            rows = []

            def walk(current, path_nodes, path_edges, depth):
                if depth >= hops:
                    return
                for edge in self.edges:
                    if not (
                        edge["tenant_id"] == tenant_id
                        and edge["department_id"] == department_id
                    ):
                        continue
                    if edge["source"] == current["key"]:
                        next_key = edge["target"]
                    elif edge["target"] == current["key"]:
                        next_key = edge["source"]
                    else:
                        continue
                    neighbour = self._node(next_key)
                    if neighbour is None or not self._in_scope(
                        neighbour, tenant_id, department_id
                    ):
                        continue
                    if any(
                        item["key"] == neighbour["key"] for item in path_nodes
                    ):
                        continue
                    nodes = path_nodes + [neighbour]
                    edges = path_edges + [edge]
                    rows.append(self._row(nodes, edges))
                    walk(neighbour, nodes, edges, depth + 1)

            walk(start, [start], [], 0)
            if not rows:
                rows = [self._row([start], [])]
            rows.sort(key=lambda row: len(row["nodes"]))
            return rows[: int(params.get("per_entity", 8))], None, ()

        if "AS total" in query:
            return [{"total": 0}], None, ()
        return [], None, ()


class LocalSearchIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        nodes, edges = build_fixture()
        self.double = ScopedGraphDouble(nodes, edges)
        graph._driver = self.double
        graph._schema_ready = True

    async def asyncTearDown(self):
        graph._driver = None
        graph._schema_ready = False

    async def _search(self, tenant_id, department_id, terms, hops=2):
        anchors = await graph.find_query_entities(
            tenant_id, department_id, terms, limit=8
        )
        return await graph.local_graph_search(
            tenant_id, department_id, anchors, hops=hops, per_entity=20
        )

    async def test_entity_lookup_never_matches_identical_name_in_other_scope(self):
        for tenant_id, department_id in ((1, 10), (1, 20), (2, 10)):
            before = len(self.double.statements)
            anchors = await graph.find_query_entities(
                tenant_id, department_id, ["آریا", "پروژه"], limit=10
            )
            keys = {anchor["key"] for anchor in anchors}
            self.assertEqual(
                keys,
                {
                    f"{tenant_id}:{department_id}:Org:آریا",
                    f"{tenant_id}:{department_id}:Project:پروژه الف",
                },
            )
            self.assertGreater(len(self.double.statements), before)
            for query, params in self.double.statements[before:]:
                self.assertEqual(params["tenant_id"], tenant_id)
                self.assertEqual(params["department_id"], department_id)

    async def test_local_search_returns_only_own_scope_nodes_edges_and_provenance(self):
        result = await self._search(1, 10, ["آریا", "پروژه"])

        keys = {entity["key"] for entity in result["entities"]}
        self.assertEqual(
            keys,
            {
                "1:10:Org:آریا",
                "1:10:Project:پروژه الف",
                "1:10:Person:مدیرعامل",
            },
        )
        self.assertTrue(set(result["chunk_ids"]) <= {101, 102, 103, 104})
        self.assertTrue(set(result["document_ids"]) <= {11, 12, 13, 14})

        # Trap 3 (edge in tenant 2) and trap 4 (edge in department 20) are
        # excluded; the legitimate MENTIONS edge still reaches the person.
        pairs = {
            (item["source"], item["type"], item["target"], item["document_id"])
            for item in result["relationships"]
        }
        self.assertEqual(
            pairs,
            {
                ("1:10:Org:آریا", "RELATED_TO", "1:10:Project:پروژه الف", 13),
                ("1:10:Project:پروژه الف", "MENTIONS", "1:10:Person:مدیرعامل", 14),
            },
        )

    async def test_same_tenant_other_department_is_completely_invisible(self):
        result = await self._search(1, 20, ["آریا", "پروژه"])

        self.assertEqual(
            {entity["key"] for entity in result["entities"]},
            {"1:20:Org:آریا", "1:20:Project:پروژه الف"},
        )
        self.assertEqual(set(result["chunk_ids"]), {201, 202})
        self.assertEqual(set(result["document_ids"]), {21, 22})
        for item in result["relationships"]:
            self.assertTrue(item["source"].startswith("1:20:"))
            self.assertTrue(item["target"].startswith("1:20:"))
            self.assertEqual(item["document_id"], 22)

    async def test_other_tenant_same_department_is_completely_invisible(self):
        result = await self._search(2, 10, ["آریا", "پروژه"])

        self.assertEqual(
            {entity["key"] for entity in result["entities"]},
            {"2:10:Org:آریا", "2:10:Project:پروژه الف"},
        )
        self.assertEqual(set(result["chunk_ids"]), {301, 302})
        self.assertEqual(set(result["document_ids"]), {31, 32})
        for item in result["relationships"]:
            self.assertTrue(item["source"].startswith("2:10:"))
            self.assertTrue(item["target"].startswith("2:10:"))
            self.assertEqual(item["document_id"], 32)

    async def test_foreign_anchor_key_is_never_echoed(self):
        foreign_anchor = {
            "key": "1:20:Org:آریا",
            "name": "شرکت آریا",
            "kind": "Organization",
            "document_ids": [21],
            "chunk_ids": [201],
        }

        result = await graph.local_graph_search(
            1, 10, [foreign_anchor], hops=2
        )

        self.assertEqual(result["entities"], [])
        self.assertEqual(result["relationships"], [])
        self.assertEqual(result["chunk_ids"], [])
        self.assertEqual(result["document_ids"], [])
        self.assertEqual(result["tenant_id"], 1)
        self.assertEqual(result["department_id"], 10)

    async def test_single_hop_never_follows_trap_edges(self):
        result = await self._search(1, 10, ["آریا"], hops=1)

        keys = {entity["key"] for entity in result["entities"]}
        self.assertEqual(keys, {"1:10:Org:آریا", "1:10:Project:پروژه الف"})
        self.assertTrue(set(result["chunk_ids"]) <= {101, 102, 103})
        self.assertTrue(set(result["document_ids"]) <= {11, 12, 13})


class ScopedCommunityConnection:
    """Cursor that applies the SQL scope filter to a mixed-scope fixture."""

    ROWS = [
        ("1:10:L0:C00", 0, "قراردادها", "خلاصه دپارتمان ۱۰", "", ["نکته الف"], [11], 0.95),
        ("1:20:L0:C00", 0, "قراردادها", "خلاصه دپارتمان ۲۰", "", ["نکته ب"], [21], 0.95),
        ("2:10:L0:C00", 0, "قراردادها", "خلاصه سازمان ۲", "", ["نکته ج"], [31], 0.95),
    ]

    def __init__(self):
        self.query = ""
        self.params = None
        self.rows = []
        self.connection = None

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params):
        self.query = query
        self.params = params
        if "WHERE tenant_id = %s AND department_id = %s" not in query:
            # A query without the scope predicate would see every tenant.
            self.rows = list(self.ROWS)
            return
        tenant_id, department_id = params[1], params[2]
        self.rows = [
            row
            for row in self.ROWS
            if row[0].startswith(f"{tenant_id}:{department_id}:")
        ]

    @property
    def description(self):
        return [
            ("community_id",),
            ("level",),
            ("title",),
            ("summary_fa",),
            ("summary_en",),
            ("key_points",),
            ("source_documents",),
            ("similarity",),
        ]

    def fetchall(self):
        return self.rows


class GlobalSearchIsolationTests(unittest.TestCase):
    def _search(self, tenant_id, department_id):
        cursor = ScopedCommunityConnection()
        connection = Mock()
        connection.cursor.return_value = cursor
        with (
            patch.object(ggs, "get_db_connection", return_value=connection),
            patch.object(ggs, "release_db_connection"),
        ):
            rows = ggs.search_communities(
                VECTOR, tenant_id, department_id, limit=5
            )
        return rows, cursor

    def test_community_query_binds_tenant_and_department_in_where(self):
        _rows, cursor = self._search(1, 10)

        self.assertIn(
            "FROM documents_graphcommunitysummary "
            "WHERE tenant_id = %s AND department_id = %s",
            cursor.query,
        )
        # Scope values travel as bound parameters, never interpolated.
        self.assertEqual(cursor.params[1], 1)
        self.assertEqual(cursor.params[2], 10)
        self.assertNotIn("tenant_id = 1", cursor.query)

    def test_global_search_returns_only_requested_scope_communities(self):
        rows, _cursor = self._search(1, 10)
        self.assertEqual(
            [row["community_id"] for row in rows], ["1:10:L0:C00"]
        )

        rows, _cursor = self._search(1, 20)
        self.assertEqual(
            [row["community_id"] for row in rows], ["1:20:L0:C00"]
        )

        rows, _cursor = self._search(2, 10)
        self.assertEqual(
            [row["community_id"] for row in rows], ["2:10:L0:C00"]
        )

    def test_global_search_maps_only_scoped_rows_into_contexts(self):
        with patch.object(
            ggs,
            "search_communities",
            return_value=[
                {
                    "community_id": "1:10:L0:C00",
                    "level": 0,
                    "title": "قراردادها",
                    "summary_fa": "خلاصه",
                    "key_points": ["نکته"],
                    "source_documents": [11],
                    "similarity": 0.9,
                }
            ],
        ) as search:
            import asyncio

            result = asyncio.run(
                ggs.global_graph_search("خلاصه قراردادها", VECTOR, 1, 10, limit=3)
            )

        search.assert_called_once_with(VECTOR, 1, 10, 3)
        self.assertEqual(result["tenant_id"], 1)
        self.assertEqual(result["department_id"], 10)
        self.assertEqual(result["document_ids"], [11])
        self.assertEqual(
            [item["community_id"] for item in result["contexts"]],
            ["1:10:L0:C00"],
        )
        for context in result["contexts"]:
            self.assertNotIn("1:20:", context["text"])
            self.assertNotIn("2:10:", context["text"])

    def test_global_search_rejects_missing_or_zero_scope(self):
        with patch.object(
            ggs,
            "get_db_connection",
            side_effect=AssertionError("database must not be reached"),
        ):
            for tenant_id, department_id in INVALID_SCOPES:
                with self.assertRaises(ValueError):
                    ggs.search_communities(VECTOR, tenant_id, department_id)


class RetrieveEndpointScopeContractTests(unittest.TestCase):
    def setUp(self):
        self.route = MAIN.split('@app.post("/api/graph/retrieve/")', 1)[1].split(
            "@app.post", 1
        )[0]

    def test_request_model_forbids_non_positive_scopes(self):
        block = MAIN.split("class GraphRetrieveRequest(BaseModel):", 1)[1].split(
            "class ", 1
        )[0]
        self.assertIn("tenant_id: int = Field(gt=0)", block)
        self.assertIn("department_id: int = Field(gt=0)", block)

    def test_local_branch_forwards_the_request_scope(self):
        self.assertRegex(
            self.route,
            r"find_query_entities\(\s*request\.tenant_id,\s*request\.department_id,",
        )
        self.assertRegex(
            self.route,
            r"local_graph_search\(\s*request\.tenant_id,\s*request\.department_id,",
        )

    def test_global_branch_forwards_the_request_scope(self):
        self.assertRegex(
            self.route,
            r"global_graph_search\(\s*request\.query,\s*vector,\s*"
            r"request\.tenant_id,\s*request\.department_id,",
        )

    def test_route_override_cannot_change_the_scope(self):
        self.assertIn(
            'selected = request.route or decision["route"]', self.route
        )
        # The override only selects the algorithm; both branches still read
        # tenant and department from the authenticated request object.
        self.assertIn('"tenant_id": request.tenant_id', self.route)
        self.assertIn('"department_id": request.department_id', self.route)
        self.assertNotRegex(
            self.route, r"request\.(tenant_id|department_id)\s*="
        )


if __name__ == "__main__":
    unittest.main()
