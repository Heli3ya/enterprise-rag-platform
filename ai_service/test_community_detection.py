"""Subtask 1: deterministic, isolated, hierarchical community detection."""

import json
import unittest

from community_detection import build_hierarchy, louvain_partitions


def two_clusters():
    nodes = [f"entity-{index}" for index in range(8)]
    edges = []

    for group in (range(4), range(4, 8)):
        members = list(group)
        for position, left in enumerate(members):
            for right in members[position + 1:]:
                edges.append((nodes[left], nodes[right], 1.0))

    edges.append((nodes[0], nodes[4], 0.1))
    return nodes, edges


class CommunityDetectionTests(unittest.TestCase):
    def test_two_clusters_produce_two_parent_linked_levels(self):
        nodes, edges = two_clusters()
        hierarchy = build_hierarchy(nodes, edges, tenant_id=1, department_id=2)

        self.assertGreaterEqual(len(hierarchy.levels), 2)
        self.assertEqual(len(hierarchy.levels[0]), 1)

        leaves = hierarchy.levels[-1]
        self.assertEqual(len(leaves), 2)
        for community in leaves:
            self.assertEqual(community.parent_id, hierarchy.levels[0][0].community_id)
            self.assertEqual(community.size, 4)
            self.assertGreater(community.score, 0)

        for node in nodes:
            self.assertEqual(len(hierarchy.node_assignments[node]), len(hierarchy.levels))

    def test_scope_is_part_of_every_community_id_and_isolated(self):
        nodes, edges = two_clusters()
        first = build_hierarchy(nodes, edges, tenant_id=1, department_id=2)
        second = build_hierarchy(nodes, edges, tenant_id=1, department_id=3)

        for community in first.communities:
            self.assertTrue(community.community_id.startswith("1:2:L"))

        self.assertNotEqual(
            {community.community_id for community in first.communities},
            {community.community_id for community in second.communities},
        )

    def test_same_scope_and_graph_are_deterministic(self):
        nodes, edges = two_clusters()
        first = build_hierarchy(nodes, edges, tenant_id=7, department_id=3)
        second = build_hierarchy(list(reversed(nodes)), list(reversed(edges)), tenant_id=7, department_id=3)

        self.assertEqual(first.as_payload(), second.as_payload())

    def test_invalid_scope_is_rejected(self):
        nodes, edges = two_clusters()

        for bad in (0, -1, "1", True, None):
            with self.assertRaises(ValueError):
                build_hierarchy(nodes, edges, tenant_id=bad, department_id=2)
            with self.assertRaises(ValueError):
                build_hierarchy(nodes, edges, tenant_id=1, department_id=bad)

    def test_one_dense_community_still_gets_a_second_level(self):
        nodes = [f"n{index}" for index in range(6)]
        edges = [
            (left, right, 1.0)
            for position, left in enumerate(nodes)
            for right in nodes[position + 1:]
        ]

        hierarchy = build_hierarchy(nodes, edges, tenant_id=4, department_id=1)
        self.assertGreaterEqual(len(hierarchy.levels), 2)
        self.assertNotEqual(hierarchy.levels[0], hierarchy.levels[1])
        self.assertEqual(
            set.union(*(set(community.members) for community in hierarchy.levels[-1])),
            set(nodes),
        )

    def test_louvain_levels_are_partitions_of_the_original_nodes(self):
        nodes, edges = two_clusters()
        partitions = louvain_partitions(nodes, edges, seed=42)

        for partition in partitions:
            union = set().union(*partition)
            self.assertEqual(union, set(nodes))

    def test_payload_is_json_safe(self):
        nodes, edges = two_clusters()
        payload = build_hierarchy(nodes, edges, tenant_id=1, department_id=2).as_payload()

        self.assertIsInstance(payload["levels"], list)
        self.assertIsInstance(payload["node_assignments"], dict)
        self.assertIsInstance(payload["levels"][0][0]["members"], list)
        self.assertTrue(json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
