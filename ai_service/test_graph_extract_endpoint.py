"""Subtask 2: the internal batch extraction endpoint contract."""

import unittest
from pathlib import Path


MAIN = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")


class GraphExtractEndpointTests(unittest.TestCase):
    def test_batched_internal_route_is_declared_and_guarded(self):
        self.assertIn('@app.post("/api/graph/extract/")', MAIN)
        route = MAIN.split('@app.post("/api/graph/extract/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("Depends(require_internal_token)", route)
        self.assertIn("extract_batch(", route)
        self.assertIn("chunk_ids", route)

    def test_batch_size_is_bounded_to_control_llm_cost(self):
        self.assertIn("chunks: list[GraphChunk] = Field(min_length=1, max_length=32)", MAIN)
        self.assertIn("text: str = Field(min_length=1, max_length=8000)", MAIN)

    def test_one_llm_call_uses_the_shared_timeout_and_resolves_entities(self):
        route = MAIN.split('@app.post("/api/graph/extract/")', 1)[1].split("@app.post", 1)[0]
        self.assertIn("timeout=LLM_TIMEOUT", route)
        self.assertIn("resolve_extraction(", route)
        self.assertIn("as_payload(", route)
        self.assertIn("malformed LLM answer", route)
        # Blocking inference must not run on the async event loop.
        self.assertIn("run_in_threadpool(", route)

    def test_graph_write_and_cleanup_routes_are_internal(self):
        for path in ("/api/graph/upsert/", "/api/graph/cleanup/"):
            self.assertIn(f'@app.post("{path}")', MAIN)
            block = MAIN.split(f'@app.post("{path}")', 1)[1].split("@app.post", 1)[0]
            self.assertIn("Depends(require_internal_token)", block)


if __name__ == "__main__":
    unittest.main()
