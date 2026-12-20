"""Subtask 1: the graph service, its persistence and its configuration."""

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
ENV_TEMPLATE = (ROOT / ".env.example").read_text(encoding="utf-8")
REQUIREMENTS = (ROOT / "ai_service" / "requirements.txt").read_text(encoding="utf-8")


class GraphComposeTests(unittest.TestCase):
    def test_graph_service_uses_neo4j_and_a_dedicated_volume(self):
        self.assertIn("  neo4j:\n", COMPOSE)
        self.assertIn("image: neo4j:", COMPOSE)
        self.assertIn("neo4j_data:/data", COMPOSE)
        self.assertIn("neo4j_logs:/logs", COMPOSE)
        self.assertIn("  neo4j_data:\n", COMPOSE)
        self.assertIn("  neo4j_logs:\n", COMPOSE)

    def test_graph_service_exposes_healthcheck_and_bounded_memory(self):
        neo4j_block = COMPOSE.split("  neo4j:\n", 1)[1].split("  ollama:\n", 1)[0]
        self.assertIn("healthcheck:", neo4j_block)
        self.assertIn("cypher-shell", neo4j_block)
        self.assertIn("NEO4J_server_memory_heap_max__size", neo4j_block)

    def test_ai_service_receives_connection_settings_and_waits_for_graph(self):
        ai_block = COMPOSE.split("  ai_service:\n", 1)[1].split("  django:\n", 1)[0]
        for variable in ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD", "NEO4J_MAX_POOL_SIZE"):
            self.assertIn(variable, ai_block)
        self.assertIn("neo4j:\n        condition: service_healthy", ai_block)

    def test_env_template_and_driver_are_documented_and_pinned(self):
        for variable in ("NEO4J_ENABLED", "NEO4J_URI", "NEO4J_PASSWORD", "NEO4J_HEAP_MAX"):
            self.assertIn(variable + "=", ENV_TEMPLATE)
        self.assertIn("neo4j==", REQUIREMENTS)


if __name__ == "__main__":
    unittest.main()
