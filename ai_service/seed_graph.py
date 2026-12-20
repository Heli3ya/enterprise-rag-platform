"""
CLI: create the GraphRAG schema and insert one tenant-scoped sample subgraph.

Run it inside the running stack::

    docker compose exec ai_service python seed_graph.py --tenant-id 1 --department-id 1

The command is idempotent: re-running it updates timestamps instead of
creating duplicate nodes or edges.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from graph import close_graph, graph_health, seed_sample_graph, start_graph


async def run(tenant_id: int, department_id: int) -> dict:
    await start_graph()
    try:
        result = await seed_sample_graph(tenant_id, department_id)
        result["health"] = await graph_health()
        return result
    finally:
        await close_graph()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant-id", type=int, required=True)
    parser.add_argument("--department-id", type=int, required=True)
    args = parser.parse_args()

    result = asyncio.run(run(args.tenant_id, args.department_id))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
