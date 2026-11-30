"""M2 tests for fallback order, cache-only requests, and byte verification."""

import hashlib

import httpx
import pytest

from edge.cache import ImageCache, is_safe_image_id, is_safe_origin_key
from edge.config import ClusterConfig, EdgeConfig
from edge.models import ImageRecord

PEERS = {
    "edge-a": "http://edge-a:8000",
    "edge-b": "http://edge-b:8000",
    "edge-c": "http://edge-c:8000",
}
ORIGIN = "http://origin:9000"
IMAGE = b"\x89PNG fake forest bytes " * 100


def make_record(data: bytes = IMAGE, image_id: str = "forest", version: int = 2, **overrides) -> ImageRecord:
    digest = hashlib.sha256(data).hexdigest()
    fields = {
        "id": image_id,
        "title": "Forest",
        "version": version,
        "content_type": "image/png",
        "size_bytes": len(data),
        "sha256": digest,
        "origin_key": f"{image_id}/v{version}-{digest}.png",
    }
    fields.update(overrides)
    return ImageRecord(**fields)


class FakeNetwork:
    """Records requests and answers them from a host -> handler table."""

    def __init__(self, handlers=None):
        self.handlers = handlers or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.handlers.get(request.url.host)
        if handler is None:
            return httpx.Response(404)
        return handler(request)

    @property
    def hosts(self) -> list[str]:
        return [request.url.host for request in self.requests]


def make_cache(tmp_path, network: FakeNetwork, node_id: str = "edge-b") -> ImageCache:
    client = httpx.Client(transport=httpx.MockTransport(network))
    return ImageCache(node_id, tmp_path / node_id / "cache", PEERS, ORIGIN, client=client)


def serve(data: bytes):
    return lambda request: httpx.Response(200, content=data)


def refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


def test_peers_exclude_the_local_node_and_use_a_stable_order(tmp_path):
    cache = make_cache(tmp_path, FakeNetwork(), node_id="edge-b")
    assert list(cache.peer_urls) == ["edge-a", "edge-c"]


def test_local_hit_makes_no_outbound_requests(tmp_path):
    record = make_record()
    network = FakeNetwork({"edge-a": serve(IMAGE)})
    cache = make_cache(tmp_path, network)
    assert cache.resolve(record).source == "peer"
    network.requests.clear()

    resolved = cache.resolve(record)

    assert resolved.source == "local"
    assert resolved.path.read_bytes() == IMAGE
    assert network.requests == []
    assert cache.stats["local_hits"] == 1


def test_miss_is_resolved_from_a_peer_without_contacting_origin(tmp_path):
    record = make_record()
    network = FakeNetwork({"edge-c": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    resolved = cache.resolve(record)

    assert resolved.source == "peer"
    assert resolved.peer_id == "edge-c"
    assert resolved.path.read_bytes() == IMAGE
    assert network.hosts == ["edge-a", "edge-c"]
    assert [request.url.path for request in network.requests] == ["/internal/media/forest/v2"] * 2
    assert cache.get_local_only("forest", 2) == resolved.path


def test_miss_on_all_peers_falls_back_to_origin(tmp_path):
    record = make_record()
    network = FakeNetwork({"origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    resolved = cache.resolve(record)

    assert resolved.source == "origin"
    assert resolved.path.read_bytes() == IMAGE
    assert network.hosts == ["edge-a", "edge-c", "origin"]
    assert network.requests[-1].url.path == f"/objects/{record.origin_key}"


@pytest.mark.parametrize("failure", [refuse_connection, time_out, lambda request: httpx.Response(500)])
def test_unreachable_or_failing_peer_is_skipped(tmp_path, failure):
    record = make_record()
    network = FakeNetwork({"edge-a": failure, "edge-c": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    resolved = cache.resolve(record)

    assert resolved.source == "peer"
    assert resolved.peer_id == "edge-c"
    assert cache.stats["source_errors"] == 1


@pytest.mark.parametrize(
    "bad_bytes",
    [
        IMAGE[:-1] + b"X",  # same length, wrong digest
        IMAGE[:-10],  # truncated
        IMAGE + b"extra",  # too long
        b"",  # empty
    ],
)
def test_invalid_peer_bytes_are_discarded_and_origin_is_used(tmp_path, bad_bytes):
    record = make_record()
    network = FakeNetwork({"edge-a": serve(bad_bytes), "origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    resolved = cache.resolve(record)

    assert resolved.source == "origin"
    assert resolved.path.read_bytes() == IMAGE
    assert cache.stats["verification_failures"] == 1


def test_no_valid_source_returns_a_miss_and_leaves_no_files(tmp_path):
    record = make_record()
    network = FakeNetwork({"edge-a": serve(b"corrupt"), "edge-c": refuse_connection, "origin": refuse_connection})
    cache = make_cache(tmp_path, network)

    assert cache.resolve(record) is None
    assert cache.get_local_only("forest", 2) is None
    assert [path for path in cache.cache_dir.rglob("*") if path.is_file()] == []
    assert cache.stats["misses"] == 1


def test_corrupted_local_entry_is_replaced_with_verified_bytes(tmp_path):
    record = make_record()
    network = FakeNetwork({"origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)
    entry = cache.resolve(record).path
    entry.write_bytes(b"bit rot")
    network.requests.clear()

    resolved = cache.resolve(record)

    assert resolved.source == "origin"
    assert resolved.path.read_bytes() == IMAGE


def test_get_local_only_is_exact_version_and_makes_no_requests(tmp_path):
    network = FakeNetwork({"origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)
    assert cache.get_local_only("forest", 2) is None

    cache.resolve(make_record(version=1))
    network.requests.clear()

    assert cache.get_local_only("forest", 1).read_bytes() == IMAGE
    assert cache.get_local_only("forest", 2) is None
    assert cache.get_local_only("mountain", 1) is None
    assert network.requests == []


def test_versions_are_cached_separately(tmp_path):
    new_bytes = b"version two bytes"
    network = FakeNetwork()
    cache = make_cache(tmp_path, network)
    network.handlers["origin"] = serve(IMAGE)
    cache.resolve(make_record(version=1))
    network.handlers["origin"] = serve(new_bytes)

    resolved = cache.resolve(make_record(new_bytes, version=2))

    assert resolved.path.read_bytes() == new_bytes
    assert cache.get_local_only("forest", 1).read_bytes() == IMAGE


def test_uppercase_digest_in_record_is_accepted(tmp_path):
    record = make_record(sha256=hashlib.sha256(IMAGE).hexdigest().upper())
    cache = make_cache(tmp_path, FakeNetwork({"origin": serve(IMAGE)}))
    assert cache.resolve(record).source == "origin"


@pytest.mark.parametrize("image_id", ["..", ".", "a/b", "a\\b", "", ".hidden", "x" * 200])
def test_unsafe_image_ids_are_rejected_without_requests(tmp_path, image_id):
    network = FakeNetwork({"origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    assert not is_safe_image_id(image_id)
    assert cache.resolve(make_record(image_id=image_id, origin_key="safe/key.png")) is None
    assert cache.get_local_only(image_id, 1) is None
    assert network.requests == []


@pytest.mark.parametrize("origin_key", ["../etc/passwd", "/abs/path.png", "a//b.png", "a/./b.png", "a\\b.png", ""])
def test_unsafe_origin_keys_are_rejected_without_requests(tmp_path, origin_key):
    network = FakeNetwork({"origin": serve(IMAGE)})
    cache = make_cache(tmp_path, network)

    assert not is_safe_origin_key(origin_key)
    assert cache.resolve(make_record(origin_key=origin_key)) is None
    assert network.requests == []


def test_from_config_uses_cluster_addresses(tmp_path):
    cluster = ClusterConfig.model_validate(
        {
            "nodes": {node_id: {"http_url": url, "raft_address": f"{node_id}:4321"} for node_id, url in PEERS.items()},
            "origin_base_url": ORIGIN + "/",
        }
    )
    config = EdgeConfig(
        node_id="edge-a",
        cluster=cluster,
        http_bind_host="127.0.0.1",
        http_bind_port=8000,
        cache_dir=tmp_path / "cache",
        raft_dir=tmp_path / "raft",
        log_dir=tmp_path / "logs",
    )

    cache = ImageCache.from_config(config)
    try:
        assert cache.node_id == "edge-a"
        assert cache.cache_dir == tmp_path / "cache"
        assert list(cache.peer_urls) == ["edge-b", "edge-c"]
        assert cache.origin_base_url == ORIGIN
    finally:
        cache.close()


def test_request_counters_include_misses_and_failures(tmp_path):
    record = make_record()
    network = FakeNetwork({"edge-a": refuse_connection, "origin": serve(b"corrupt")})
    cache = make_cache(tmp_path, network)

    assert cache.resolve(record) is None
    stats = cache.stats_snapshot()

    assert stats["peer_requests"] == 2
    assert stats["origin_requests"] == 1
    assert stats["origin_fetches"] == 0
    assert stats["verification_failures"] == 1


def test_local_hit_adds_no_request_counts(tmp_path):
    record = make_record()
    cache = make_cache(tmp_path, FakeNetwork({"origin": serve(IMAGE)}))
    cache.resolve(record)
    before = cache.stats_snapshot()

    cache.resolve(record)
    after = cache.stats_snapshot()

    assert after["local_hits"] == before["local_hits"] + 1
    assert after["peer_requests"] == before["peer_requests"]
    assert after["origin_requests"] == before["origin_requests"]


def test_stats_snapshot_is_a_copy(tmp_path):
    cache = make_cache(tmp_path, FakeNetwork())
    snapshot = cache.stats_snapshot()
    snapshot["local_hits"] = 99
    assert cache.stats["local_hits"] == 0


def test_ready_reports_whether_the_cache_directory_is_usable(tmp_path):
    cache = make_cache(tmp_path, FakeNetwork())
    assert cache.ready()

    cache.cache_dir.rmdir()
    assert not cache.ready()
