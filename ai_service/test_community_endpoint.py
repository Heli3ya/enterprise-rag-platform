"""Subtask 2/3: the internal community rebuild endpoint contract."""

import unittest
from pathlib import Path


MAIN = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")


class CommunityEndpointTests(unittest.TestCase):
    def test_rebuild_route_is_declared_and_internal(self):
        self.assertIn('@app.post("/api/graph/communities/rebuild/")', MAIN)
        route = MAIN.split('@app.post("/api/graph/communities/rebuild/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("Depends(require_internal_token)", route)
        self.assertIn("GraphCommunityRequest", route)

    def test_route_builds_hierarchy_writes_it_and_summarises(self):
        route = MAIN.split('@app.post("/api/graph/communities/rebuild/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("community_graph_snapshot(", route)
        self.assertIn("build_hierarchy(", route)
        self.assertIn("write_community_hierarchy(", route)
        self.assertIn("build_community_contexts(", route)
        self.assertIn("summarize_communities(", route)

    def test_blocking_inference_runs_outside_the_event_loop(self):
        route = MAIN.split('@app.post("/api/graph/communities/rebuild/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("await run_in_threadpool(summarise_in_thread)", route)
        self.assertIn("inference_lock", route)
        self.assertIn("AI_GRAPH_SUMMARY_MAX_TOKENS", route)
        self.assertIn("AI_GRAPH_SUMMARY_MAX_COMMUNITIES", route)
        self.assertIn("AI_GRAPH_SUMMARY_TIMEOUT", route)

    def test_malformed_llm_answer_degrades_to_evidence_only_summary(self):
        route = MAIN.split('@app.post("/api/graph/communities/rebuild/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("except Exception as exc", route)
        self.assertIn("deterministic_summary(", route)
        self.assertIn("summaries_skipped", route)

    def test_request_model_carries_a_strict_scope(self):
        self.assertIn(
            "class GraphCommunityRequest(BaseModel):",
            MAIN,
        )
        block = MAIN.split("class GraphCommunityRequest(BaseModel):", 1)[1].split("class ", 1)[0]
        self.assertIn("tenant_id: int = Field(gt=0)", block)
        self.assertIn("department_id: int = Field(gt=0)", block)


if __name__ == "__main__":
    unittest.main()
