"""Explicit doubles: these do not implement or verify M2's retrieval algorithm."""

from hashlib import sha256
from pathlib import Path

from edge.cache import ImageCache, ResolvedImage
from edge.catalog import CatalogState, RaftStatus
from edge.config import ClusterConfig, EdgeConfig
from edge.main import create_app
from edge.models import ImageRecord


def config_for(directory: Path) -> EdgeConfig:
    return EdgeConfig(
        node_id="edge-a",
        cluster=ClusterConfig.model_validate({
            "nodes": {
                node: {"http_url": f"http://{node}.test:8000", "raft_address": f"{node}.test:4321"}
                for node in ("edge-a", "edge-b", "edge-c")
            },
            "origin_base_url": "http://origin.test:9000",
        }),
        http_bind_host="127.0.0.1", http_bind_port=8000,
        cache_dir=directory / "cache", raft_dir=directory / "raft", log_dir=directory / "logs",
    )


class FakeCatalog(CatalogState):
    def __init__(self):
        super().__init__()
        self.ready = True

    def get_raft_status(self):
        return RaftStatus(self.ready, "leader" if self.ready else "candidate", "edge-a" if self.ready else None)

    def publish(self, record, expected_version):
        return self.apply_publication(record, expected_version)


class FakeCache(ImageCache):
    def __init__(self, path, source="local"):
        self.path = path
        self.source = source
        self.resolved = []
        self.local_queries = []
        self.closed = False

    def close(self):
        self.closed = True

    def resolve(self, record):
        self.resolved.append(record)
        return ResolvedImage(self.path, self.source) if self.path is not None else None

    def get_local_only(self, image_id, version):
        self.local_queries.append((image_id, version))
        return self.path


class UnimplementedCache(ImageCache):
    """Explicit unfinished-component double, independent of M2's constructor."""

    def __init__(self):
        pass

    def resolve(self, record):
        raise NotImplementedError

    def get_local_only(self, image_id, version):
        raise NotImplementedError

    def close(self):
        pass


def image_record(data=b"verified fixture bytes", version=1):
    digest = sha256(data).hexdigest()
    return ImageRecord(id="forest", title="Forest", version=version, content_type="image/png",
                       size_bytes=len(data), sha256=digest, origin_key=f"forest/v{version}-{digest}.png")


def application(directory, *, cache=None, catalog=None):
    config = config_for(directory)
    catalog = catalog if catalog is not None else FakeCatalog()
    return create_app(config_loader=lambda: config, catalog_factory=lambda _: catalog,
                      cache_factory=(lambda _: cache) if cache is not None else None)
