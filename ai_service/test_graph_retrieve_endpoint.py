"""Subtask 1-4: the FastAPI graph retrieval endpoint contract."""

import unittest
from pathlib import Path


MAIN = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")


class GraphRetrieveEndpointTests(unittest.TestCase):
    def setUp(self):
        self.route = MAIN.split('@app.post("/api/graph/retrieve/")', 1)[1].split(
            "@app.post", 1
        )[0]

    def test_route_is_declared_and_internal(self):
        self.assertIn('@app.post("/api/graph/retrieve/")', MAIN)
        self.assertIn("Depends(require_internal_token)", self.route)
        self.assertIn("GraphRetrieveRequest", self.route)

    def test_request_model_requires_a_strict_scope(self):
        block = MAIN.split("class GraphRetrieveRequest(BaseModel):", 1)[1].split(
            "class ", 1
        )[0]
        self.assertIn("tenant_id: int = Field(gt=0)", block)
        self.assertIn("department_id: int = Field(gt=0)", block)
        self.assertIn("route: str | None", block)

    def test_route_uses_the_fast_router(self):
        self.assertIn("decision = route_query(request.query)", self.route)
        self.assertIn("selected = request.route or decision[\"route\"]", self.route)
        self.assertIn('if selected == "hybrid"', self.route)

    def test_local_branch_traverses_the_scoped_neighbourhood(self):
        self.assertIn("query_terms(request.query)", self.route)
        self.assertIn("await find_query_entities(", self.route)
        self.assertIn("await local_graph_search(", self.route)
        self.assertIn("hops=hops", self.route)
        self.assertIn("trace[\"entities\"] = subgraph[\"entities\"]", self.route)
        self.assertIn(
            "trace[\"relationships\"] = subgraph[\"relationships\"]",
            self.route,
        )

    def test_global_branch_is_map_reduce_over_communities(self):
        self.assertIn("await run_in_threadpool(encode_query_cached", self.route)
        self.assertIn("await global_graph_search(", self.route)
        self.assertIn("trace[\"communities\"]", self.route)
        self.assertIn("payload[\"contexts\"] = global_result[\"contexts\"]", self.route)

    def test_graph_failure_degrades_to_hybrid(self):
        self.assertIn("except Exception as exc:", self.route)
        self.assertIn('payload["fallback"] = True', self.route)
        self.assertIn('payload["error"] = message', self.route)


if __name__ == "__main__":
    unittest.main()
