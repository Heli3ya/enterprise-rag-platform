"""
Deterministic, dependency-free Louvain community detection for one scope.

Why not import networkx/leidenalg: this module must stay importable in the
test venv and in the FastAPI container with no extra package, and a graph
algorithm that is fully ours is easier to pin to a fixed seed (the same
documents must produce the same communities on every rebuild).

What it guarantees:

* Detection only ever sees nodes and edges handed to it. Scope filtering is
  done by the caller (``graph.community_graph_snapshot``), so no query can
  cross a tenant/department boundary.
* Louvain's local-moving and aggregation phases produce several partitions
  of the *original* node set. They are returned coarse-to-fine with parent
  links, i.e. a real hierarchy rather than one flat clustering.
* At least two non-trivial levels are produced whenever the graph has two
  or more nodes. If modularity optimization cannot split the graph, a
  deterministic degree-balanced bisection is used as the last resort so the
  contract ("two levels") still holds.

The implementation follows the standard modularity gain formula with m2 =
sum of degrees (each edge counted twice):

    gain(i -> C) = k_i,in / m2 - resolution * tot_C * k_i / m2**2
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
import random
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class Community:
    community_id: str
    level: int
    parent_id: str
    members: tuple[str, ...]
    size: int
    internal_weight: float
    score: float


@dataclass(frozen=True)
class Hierarchy:
    tenant_id: int
    department_id: int
    levels: tuple[tuple[Community, ...], ...]
    node_assignments: dict[str, tuple[str, ...]]

    @property
    def communities(self) -> tuple[Community, ...]:
        return tuple(community for level in self.levels for community in level)

    def as_payload(self) -> dict[str, Any]:
        """JSON-safe payload for the API and for the graph writer."""

        return {
            "tenant_id": self.tenant_id,
            "department_id": self.department_id,
            "levels": [
                [
                    {
                        "community_id": community.community_id,
                        "level": community.level,
                        "parent_id": community.parent_id,
                        "members": list(community.members),
                        "size": community.size,
                        "internal_weight": round(community.internal_weight, 6),
                        "score": round(community.score, 6),
                    }
                    for community in level
                ]
                for level in self.levels
            ],
            "node_assignments": {
                node: list(ids) for node, ids in self.node_assignments.items()
            },
        }


def _gain(k_in: float, tot_c: float, k_i: float, m2: float, resolution: float) -> float:
    return k_in / m2 - resolution * tot_c * k_i / (m2 * m2)


def _index_graph(
    nodes: Iterable[str], edges: Iterable[tuple[str, str, float]]
) -> tuple[list[str], dict[str, dict[str, float]], dict[str, float], float]:
    node_list = list(dict.fromkeys(nodes))
    adjacency: dict[str, dict[str, float]] = {node: {} for node in node_list}
    degree = {node: 0.0 for node in node_list}
    m2 = 0.0

    for source, target, raw_weight in edges:
        if source == target or source not in adjacency or target not in adjacency:
            continue
        weight = float(raw_weight)
        if not math.isfinite(weight) or weight <= 0:
            continue
        adjacency[source][target] = adjacency[source].get(target, 0.0) + weight
        adjacency[target][source] = adjacency[target].get(source, 0.0) + weight
        degree[source] += weight
        degree[target] += weight
        m2 += 2 * weight

    return node_list, adjacency, degree, m2


def _local_moving(
    nodes: list[str],
    adjacency: Mapping[str, Mapping[str, float]],
    degree: Mapping[str, float],
    m2: float,
    *,
    resolution: float,
    seed: int,
    max_passes: int = 20,
) -> dict[str, int]:
    """One Louvain local-moving pass, repeated until no node improves Q."""

    community = {node: index for index, node in enumerate(nodes)}
    community_tot: dict[int, float] = defaultdict(float)
    for node in nodes:
        community_tot[community[node]] += degree[node]
    rng = random.Random(seed)

    for _ in range(max_passes):
        moved = False
        order = list(nodes)
        rng.shuffle(order)

        for node in order:
            current = community[node]
            neighbours: dict[int, float] = defaultdict(float)

            for neighbour, weight in adjacency[node].items():
                neighbours[community[neighbour]] += weight

            # Temporarily remove the node before comparing candidate gains.
            community_tot[current] -= degree[node]
            best = current
            best_gain = _gain(
                neighbours.get(current, 0.0),
                community_tot[current],
                degree[node],
                m2,
                resolution,
            )

            for candidate, k_in in neighbours.items():
                if candidate == current:
                    continue
                gain = _gain(k_in, community_tot[candidate], degree[node], m2, resolution)
                if gain > best_gain + 1e-12:
                    best, best_gain = candidate, gain

            community_tot[best] += degree[node]

            if best != current:
                community[node] = best
                moved = True

        if not moved:
            break

    return community


def louvain_partitions(
    nodes: Iterable[str],
    edges: Iterable[tuple[str, str, float]],
    *,
    resolution: float = 1.0,
    seed: int = 0,
    max_levels: int = 5,
) -> list[dict[frozenset[str], None]]:
    """Run full Louvain; every returned level partitions the original nodes.

    Levels come fine-to-coarse (the order Louvain naturally produces).
    Aggregation keeps a supernode -> original-members map, which is what
    makes the levels directly comparable and easy to link as a hierarchy.
    """

    edge_list = list(edges)
    current_nodes, _, _, m2 = _index_graph(nodes, edge_list)

    if not current_nodes:
        return []

    origin: dict[str, frozenset[str]] = {node: frozenset((node,)) for node in current_nodes}
    partitions: list[dict[frozenset[str], None]] = []

    for level in range(max_levels):
        current_nodes, adjacency, degree, m2 = _index_graph(current_nodes, edge_list)
        if m2 <= 0:
            break

        assignment = _local_moving(
            current_nodes,
            adjacency,
            degree,
            m2,
            resolution=resolution,
            seed=seed + level,
        )

        groups: dict[int, list[str]] = defaultdict(list)
        for node, group in assignment.items():
            groups[group].append(node)

        members = {
            frozenset().union(*(origin[node] for node in group)): None
            for group in groups.values()
        }
        partitions.append(members)

        if len(members) >= len(origin) or len(members) == 1:
            break

        # Collapse each detected community into one supernode.
        index_by_node = {
            node: index for index, group in enumerate(sorted(members, key=lambda s: sorted(s)))
            for node in group
        }
        coarse_edges: dict[tuple[int, int], float] = defaultdict(float)

        for source, target, raw_weight in edge_list:
            left = index_by_node.get(source)
            right = index_by_node.get(target)
            if left is None or right is None or left == right:
                continue
            try:
                weight = float(raw_weight)
            except (TypeError, ValueError):
                continue
            if math.isfinite(weight) and weight > 0:
                key = (left, right) if left < right else (right, left)
                coarse_edges[key] += weight

        origin = {
            index: group
            for index, group in enumerate(sorted(members, key=lambda s: sorted(s)))
        }
        current_nodes = list(origin)
        edge_list = [
            (source, target, weight)
            for (source, target), weight in coarse_edges.items()
        ]

    return partitions


def _forced_split(
    nodes: list[str], edges: Iterable[tuple[str, str, float]]
) -> list[frozenset[str]]:
    """Degree-balanced deterministic bisection used only if Louvain cannot split."""

    _, _, degree, _ = _index_graph(nodes, edges)
    ordered = sorted(nodes, key=lambda node: (-degree.get(node, 0.0), node))
    left = frozenset(node for index, node in enumerate(ordered) if index % 2 == 0)
    right = frozenset(ordered) - left
    return [group for group in (left, right) if group]


def _deduplicate(
    partitions: list[dict[frozenset[str], None]]
) -> list[list[frozenset[str]]]:
    seen: set[frozenset[frozenset[str]]] = set()
    result: list[list[frozenset[str]]] = []

    for partition in partitions:
        groups = list(partition)
        fingerprint = frozenset(groups)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        result.append(groups)

    return result


def build_hierarchy(
    nodes: Iterable[str],
    edges: Iterable[tuple[str, str, float]],
    *,
    tenant_id: int,
    department_id: int,
    min_levels: int = 2,
) -> Hierarchy:
    """Build at least two meaningful, parent-linked levels for one scope."""

    node_list = list(dict.fromkeys(nodes))
    edge_list = list(edges)

    for name, value in (("tenant_id", tenant_id), ("department_id", department_id)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{name} must be a positive integer")

    if not node_list:
        return Hierarchy(tenant_id, department_id, (), {})

    seed = tenant_id * 1009 + department_id * 9176
    chosen: list[dict[frozenset[str], None]] = []

    # A higher resolution forces finer communities when the natural modularity
    # optimum is one big blob. A partition of singletons is NOT accepted: it
    # is not a meaningful community, just noise from over-resolution.
    for multiplier in (1, 2, 4):
        partitions = louvain_partitions(
            node_list,
            edge_list,
            resolution=float(multiplier),
            seed=seed,
        )
        meaningful = [
            partition for partition in partitions
            if len(partition) > 1 and any(len(group) > 1 for group in partition)
        ]
        if meaningful:
            chosen = meaningful
            break

    if not chosen:
        # Louvain only produced singletons or one blob: a deterministic
        # degree-balanced split is still a defensible two-way hierarchy.
        chosen = [dict.fromkeys(_forced_split(node_list, edge_list))]

    # Louvain yields fine -> coarse. A hierarchy reads root -> leaf, so
    # reverse it; level 0 is the whole department (the "macro" view).
    levels: list[list[frozenset[str]]] = [
        [frozenset(node_list)]
    ] + list(reversed(_deduplicate(chosen)))

    # Drop a level that repeats its parent exactly (e.g. a one-community
    # Louvain result). It carries no new information.
    collapsed: list[list[frozenset[str]]] = []
    for groups in levels:
        if collapsed and groups == collapsed[-1]:
            continue
        collapsed.append(groups)
    levels = collapsed

    if len(levels) < min_levels and len(node_list) > 1:
        # The coarsest Louvain level was the whole graph, so the root
        # collapsed into it. Refine every sizeable group deterministically
        # to obtain the required second, genuinely different level.
        _, _, degree, _ = _index_graph(node_list, edge_list)
        refined: list[frozenset[str]] = []

        for group in levels[-1]:
            if len(group) >= 3:
                ordered = sorted(group, key=lambda node: (-degree.get(node, 0.0), node))
                refined.append(frozenset(ordered[::2]))
                refined.append(frozenset(ordered[1::2]))
            else:
                refined.append(group)

        levels.append(refined if refined != levels[-1] else _forced_split(node_list, edge_list))

    communities_by_level: list[list[Community]] = []
    assignments: dict[str, list[str]] = {node: [] for node in node_list}
    total_weight = sum(
        max(0.0, float(weight))
        for _source, _target, weight in edge_list
        if math.isfinite(float(weight))
    )
    weight_lookup: dict[tuple[str, str], float] = {}

    for source, target, weight in edge_list:
        try:
            value = float(weight)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0 or source == target:
            continue
        key = (source, target) if source <= target else (target, source)
        weight_lookup[key] = weight_lookup.get(key, 0.0) + value

    for level_index, groups in enumerate(levels):
        previous = communities_by_level[-1] if communities_by_level else []
        ordered_groups = sorted(groups, key=lambda group: sorted(group))
        level_communities: list[Community] = []

        for position, group in enumerate(ordered_groups):
            members = tuple(sorted(group))
            parent_id = ""

            if previous:
                parent = max(
                    previous,
                    key=lambda candidate: (
                        len(set(candidate.members) & set(members)),
                        -candidate.level,
                        candidate.community_id,
                    ),
                )
                if set(parent.members) & set(members):
                    parent_id = parent.community_id

            internal = 0.0
            for index, left in enumerate(members):
                for right in members[index + 1:]:
                    key = (left, right) if left <= right else (right, left)
                    internal += weight_lookup.get(key, 0.0)

            community = Community(
                community_id=f"{tenant_id}:{department_id}:L{level_index}:C{position:02d}",
                level=level_index,
                parent_id=parent_id,
                members=members,
                size=len(members),
                internal_weight=internal,
                score=internal / total_weight if total_weight > 0 else 0.0,
            )
            level_communities.append(community)

            for member in members:
                assignments[member].append(community.community_id)

        communities_by_level.append(level_communities)

    return Hierarchy(
        tenant_id=tenant_id,
        department_id=department_id,
        levels=tuple(tuple(level) for level in communities_by_level),
        node_assignments={
            node: tuple(ids) for node, ids in assignments.items()
        },
    )
