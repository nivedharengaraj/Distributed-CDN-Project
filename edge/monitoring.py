"""Bounded inspection of configured edges. No peer discovery or write forwarding."""

import asyncio

import httpx

from edge.models import AdminStatusResponse, InternalStatusResponse


async def collect_overview(config, local, *, transport=None):
    async with httpx.AsyncClient(timeout=2.0, transport=transport, trust_env=False) as client:
        async def inspect(node_id, node):
            if node_id == config.node_id:
                return local

            async def read(path):
                try:
                    response = await client.get(node.http_url.rstrip("/") + path)
                    response.raise_for_status()
                    data = response.json()
                    if not isinstance(data, dict) or data.get("node_id") != node_id:
                        raise ValueError("Unexpected node identity")
                    return data
                except (httpx.HTTPError, ValueError):
                    return None

            internal, admin, metrics = await asyncio.gather(
                read("/internal/status"), read("/admin/status"), read("/admin/metrics")
            )
            try:
                internal = InternalStatusResponse.model_validate(internal).model_dump()
            except ValueError:
                internal = None
            try:
                admin = AdminStatusResponse.model_validate(admin).model_dump()
            except ValueError:
                admin = None
            return {
                "node_id": node_id,
                "available": internal is not None and admin is not None,
                "internal": internal, "admin": admin, "metrics": metrics,
                "error": None if internal is not None and admin is not None else "Status unavailable",
            }

        nodes = await asyncio.gather(*(inspect(key, node) for key, node in config.cluster.nodes.items()))

    keys = ("gallery_requests", "image_requests", "image_successes", "image_failures",
            "cache_hits", "peer_fetches", "origin_fetches")
    totals = {key: 0 for key in keys}
    observed = 0
    for node in nodes:
        values = node["metrics"]
        if values is None or not all(type(values.get(key)) is int and values[key] >= 0 for key in keys):
            node["metrics"] = None
            continue
        observed += 1
        for key in keys:
            totals[key] += values[key]
    return {
        "observer_node_id": config.node_id,
        "nodes": nodes,
        "totals": totals,
        "metrics_nodes_observed": observed,
        "metrics_nodes_expected": len(nodes),
        "partial": observed != len(nodes),
        "note": "Independent snapshots; totals cover responding processes only and reset on restart.",
    }
