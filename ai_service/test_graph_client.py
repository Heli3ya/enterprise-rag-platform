"""Subtask 2: async driver lifecycle and connection health reporting."""

import asyncio
import unittest
from unittest import mock

import graph


class FakeDriver:
    def __init__(self, *, fail=False, delay=0.0):
        self.fail = fail
        self.delay = delay
        self.verify_calls = 0
        self.closed = False

    async def verify_connectivity(self):
        await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("secret=graph-change-me bolt refused")
        self.verify_calls += 1

    async def close(self):
        self.closed = True

    async def execute_query(self, _query, _parameters=None):
        return [], None, ()


class GraphClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        graph._driver = None
        self.config = {
            "uri": "bolt://neo4j:7687",
            "user": "neo4j",
            "password": "graph-change-me",
            "max_pool_size": 10,
            "acquisition_timeout": 5.0,
            "health_timeout": 0.2,
        }
        self.patches = [
            mock.patch.object(graph, "graph_enabled", return_value=True),
            mock.patch.object(graph, "graph_config", return_value=self.config),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        graph._driver = None

    async def test_start_reuses_one_driver_and_close_releases_it(self):
        fake = FakeDriver()

        async def factory():
            return fake

        with mock.patch.object(graph, "_new_driver", side_effect=factory):
            first = await graph.start_graph()
            second = await graph.start_graph()

        self.assertIs(first, fake)
        self.assertIs(second, fake)
        self.assertEqual(fake.verify_calls, 1)
        self.assertIs(graph.get_graph_driver(), fake)

        await graph.close_graph()
        self.assertTrue(fake.closed)
        self.assertIsNone(graph.get_graph_driver())

    async def test_failed_start_discards_the_candidate(self):
        fake = FakeDriver(fail=True)

        async def factory():
            return fake

        with mock.patch.object(graph, "_new_driver", side_effect=factory):
            with self.assertRaises(RuntimeError):
                await graph.start_graph()

        self.assertTrue(fake.closed)
        self.assertIsNone(graph.get_graph_driver())

    async def test_health_reports_connected_state(self):
        fake = FakeDriver()
        graph._driver = fake

        self.assertEqual(
            await graph.graph_health(),
            {"status": "connected", "connected": True},
        )

    async def test_health_hides_credentials_and_reports_outage(self):
        fake = FakeDriver(fail=True)
        graph._driver = fake

        result = await graph.graph_health()

        self.assertEqual(result["status"], "unavailable")
        self.assertFalse(result["connected"])
        self.assertNotIn("graph-change-me", result["error"])
        self.assertIn("***", result["error"])

    async def test_health_times_out_a_stalled_connection(self):
        fake = FakeDriver(delay=1.0)
        graph._driver = fake

        result = await graph.graph_health()

        self.assertFalse(result["connected"])
        self.assertIn("TimeoutError", result["error"])

    async def test_disabled_graph_is_reported_without_a_connection(self):
        with mock.patch.object(graph, "graph_enabled", return_value=False):
            self.assertEqual(
                await graph.graph_health(),
                {"status": "disabled", "connected": False},
            )


if __name__ == "__main__":
    unittest.main()
