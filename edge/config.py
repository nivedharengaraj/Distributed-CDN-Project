"""M1 owns cluster configuration and each edge's local runtime settings."""

from dataclasses import dataclass
from os import environ
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel


class NodeAddresses(BaseModel):
    """The addresses other edges use to reach a node."""

    http_url: str
    raft_address: str


class ClusterConfig(BaseModel):
    """Shape of infra/cluster.example.json and the local VM configuration."""

    nodes: dict[str, NodeAddresses]
    origin_base_url: str


@dataclass(frozen=True)
class EdgeConfig:
    """Settings selected for one edge process."""

    node_id: str
    cluster: ClusterConfig
    http_bind_host: str
    http_bind_port: int
    cache_dir: Path
    raft_dir: Path
    log_dir: Path
    raft_bind_address: str | None = None


def load_config() -> EdgeConfig:
    """Read cluster settings and select the local node using NODE_ID."""
    node_id = environ.get("NODE_ID")
    if node_id not in ("edge-a", "edge-b", "edge-c"):
        raise ValueError("Set NODE_ID to edge-a, edge-b, or edge-c.")

    config_path = Path(environ.get("CLUSTER_CONFIG_PATH", "infra/cluster.local.json"))
    cluster = ClusterConfig.model_validate_json(config_path.read_text(encoding="utf-8"))
    if set(cluster.nodes) != {"edge-a", "edge-b", "edge-c"}:
        raise ValueError("Cluster config must define exactly edge-a, edge-b, and edge-c.")

    http_url = urlsplit(cluster.nodes[node_id].http_url)
    if http_url.scheme != "http" or http_url.hostname is None:
        raise ValueError(f"{node_id} must have an HTTP URL with a hostname.")

    runtime_dir = Path("runtime") / node_id
    return EdgeConfig(
        node_id=node_id,
        cluster=cluster,
        http_bind_host=environ.get("HTTP_BIND_HOST", http_url.hostname),
        http_bind_port=int(environ.get("HTTP_BIND_PORT", str(http_url.port or 80))),
        cache_dir=runtime_dir / "cache",
        raft_dir=runtime_dir / "raft",
        log_dir=runtime_dir / "logs",
        raft_bind_address=environ.get("RAFT_BIND_ADDRESS"),
    )
