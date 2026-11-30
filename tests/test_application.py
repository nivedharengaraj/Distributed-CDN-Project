"""M4 contracts with doubles; the existing tests exercise real Raft separately."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from edge.cache import ImageCache
from edge.monitoring import collect_overview
from tests.support import FakeCache, FakeCatalog, UnimplementedCache, application, config_for, image_record


@pytest.fixture
def populated(tmp_path):
    path = tmp_path / "forest.png"
    path.write_bytes(b"verified fixture bytes")
    catalog = FakeCatalog()
    catalog.publish(image_record(), None)
    return path, catalog


def test_gallery_html_and_empty_api(tmp_path):
    with TestClient(application(tmp_path)) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "fetch('/api/gallery'" in response.text
        assert 'id="gallery"' in response.text
        assert client.get("/api/gallery").json() == {"node_id": "edge-a", "revision": 0, "images": []}
        assert client.get("/api/gallery").headers["cache-control"] == "no-store"
        assert client.get("/admin").status_code == 200
        assert "fetch('/admin/overview'" in client.get("/admin").text


def test_local_status_and_metrics_missing_cache(tmp_path):
    catalog = FakeCatalog()
    catalog.ready = False
    with TestClient(application(tmp_path, catalog=catalog)) as client:
        assert client.get("/internal/status").json() == {"node_id": "edge-a", "ready": False, "revision": 0}
        assert client.get("/admin/status").json() == {
            "node_id": "edge-a", "revision": 0, "role": "candidate", "leader_node_id": None,
        }
        metrics = client.get("/admin/metrics").json()
        assert metrics["cache_integrated"] is False
        assert metrics["origin_requests"] is None
        assert metrics["cache_hit_ratio"] is None
        assert "cache" in metrics["unavailable"]


@pytest.mark.parametrize("source", ["local", "peer", "origin"])
def test_exact_media_and_source_metrics(tmp_path, populated, source, caplog):
    path, catalog = populated
    cache = FakeCache(path, source)
    with caplog.at_level(logging.INFO), TestClient(application(tmp_path, cache=cache, catalog=catalog)) as client:
        gallery = client.get("/api/gallery").json()
        assert gallery == {"node_id": "edge-a", "revision": 1, "images": [
            {"id": "forest", "title": "Forest", "version": 1, "url": "/media/forest/v1"},
        ]}
        response = client.get(gallery["images"][0]["url"])
        assert response.status_code == 200
        assert response.content == path.read_bytes()
        assert response.headers["content-type"] == "image/png"
        assert response.headers["x-node-id"] == "edge-a"
        assert response.headers["x-cache-source"] == source
        assert response.headers["cache-control"] == "no-store"
        assert cache.resolved == [image_record()]
        metrics = client.get("/admin/metrics").json()
        assert metrics["gallery_requests"] == 1
        assert metrics["image_successes"] == 1
        assert metrics["image_failures"] == 0
        for key, label in (("cache_hits", "local"), ("peer_fetches", "peer"), ("origin_fetches", "origin")):
            assert metrics[key] == int(label == source)
        assert metrics["latency_ms"]["image"]["count"] == 1
        assert metrics["latency_ms"]["image"]["average"] > 0
        assert metrics["latency_ms"]["resolve_" + source]["count"] == 1
        assert metrics["cache_hit_ratio"] == int(source == "local")
    assert f"status=200 source={source}" in caplog.text
    assert "node=edge-a" in caplog.text
    assert "/media/forest/v1" in caplog.text


def test_never_substitutes_old_version(tmp_path, populated):
    path, catalog = populated
    cache = FakeCache(path)
    catalog.publish(image_record(version=2), 1)
    with TestClient(application(tmp_path, cache=cache, catalog=catalog)) as client:
        assert client.get("/media/forest/v1").status_code == 404
        assert client.get("/media/forest/v3").status_code == 404
        assert client.get("/media/missing/v2").status_code == 404
        assert cache.resolved == []
        metrics = client.get("/admin/metrics").json()
        assert metrics["image_failures"] == 3
        assert metrics["cache_hits"] == metrics["peer_fetches"] == metrics["origin_fetches"] == 0


@pytest.mark.parametrize("mode", ["absent", "miss", "deleted", "stub", "oserror", "invalid_source"])
def test_unavailable_bytes_fail_without_source_counts(tmp_path, populated, mode):
    path, catalog = populated
    cache = None if mode == "absent" else FakeCache(path)
    if mode == "miss":
        cache.path = None
    if mode == "deleted":
        path.unlink()
    if mode == "stub":
        cache = UnimplementedCache()
    if mode == "invalid_source":
        cache.source = "invented"
    if mode == "oserror":
        def unavailable(record):
            raise OSError("storage unavailable")
        cache.resolve = unavailable
    with TestClient(application(tmp_path, cache=cache, catalog=catalog)) as client:
        assert client.get("/media/forest/v1").status_code == 503
        metrics = client.get("/admin/metrics").json()
        assert metrics["image_requests"] == metrics["image_failures"] == 1
        assert metrics["image_successes"] == 0
        assert metrics["cache_hits"] == metrics["peer_fetches"] == metrics["origin_fetches"] == 0


def test_peer_route_is_cache_only_even_for_historical_version(tmp_path, populated):
    path, catalog = populated
    catalog.publish(image_record(version=2), 1)
    cache = FakeCache(path)
    with TestClient(application(tmp_path, cache=cache, catalog=catalog)) as client:
        response = client.get("/internal/media/forest/v1")
        assert response.content == path.read_bytes()
        assert response.headers["x-cache-source"] == "local"
        assert cache.local_queries == [("forest", 1)]
        assert cache.resolved == []
        metrics = client.get("/admin/metrics").json()
        assert metrics["peer_image_requests"] == 1
        assert metrics["image_successes"] == metrics["cache_hits"] == 0
        cache.path = None
        assert client.get("/internal/media/forest/v1").status_code == 404


@pytest.mark.parametrize("cache", [None, UnimplementedCache()])
def test_peer_miss_without_implementation(tmp_path, cache):
    with TestClient(application(tmp_path, cache=cache)) as client:
        assert client.get("/internal/media/forest/v1").status_code == 404


def test_validation_and_unexpected_failure_are_counted(tmp_path, populated):
    path, catalog = populated
    cache = FakeCache(path)
    def broken(record):
        raise RuntimeError("unexpected bug")
    cache.resolve = broken
    with TestClient(application(tmp_path, cache=cache, catalog=catalog), raise_server_exceptions=False) as client:
        assert client.get("/media/forest/v0").status_code == 422
        assert client.get("/media/forest/v1").status_code == 500
        metrics = client.get("/admin/metrics").json()
        assert metrics["image_failures"] == 2
        assert metrics["cache_hits"] == 0


def test_counters_remain_consistent_with_concurrent_requests(tmp_path):
    with TestClient(application(tmp_path)) as client:
        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(lambda _: client.get("/api/gallery").status_code, range(30)))
        assert statuses == [200] * 30
        assert client.get("/admin/metrics").json()["gallery_requests"] == 30


def test_overview_has_real_values_partial_metrics_and_unavailable_node(tmp_path):
    config = config_for(tmp_path)
    with TestClient(application(tmp_path)) as client:
        metrics = client.get("/admin/metrics").json()
    local = {"node_id": "edge-a", "available": True, "metrics": metrics, "internal": {}, "admin": {}, "error": None}
    requested = []
    def handler(request):
        requested.append(str(request.url))
        if request.url.host == "edge-c.test":
            raise httpx.ConnectError("offline", request=request)
        if request.url.path == "/admin/metrics":
            return httpx.Response(404)
        if request.url.path == "/internal/status":
            return httpx.Response(200, json={"node_id": "edge-b", "ready": False, "revision": 7})
        return httpx.Response(200, json={"node_id": "edge-b", "revision": 7, "role": "follower", "leader_node_id": "edge-a"})
    result = asyncio.run(collect_overview(config, local, transport=httpx.MockTransport(handler)))
    assert result["metrics_nodes_observed"] == 1
    assert result["partial"] is True
    assert result["nodes"][1]["available"] is True
    assert result["nodes"][1]["internal"]["ready"] is False
    assert result["nodes"][1]["internal"]["revision"] == 7
    assert result["nodes"][1]["metrics"] is None
    assert result["nodes"][2]["available"] is False
    assert result["nodes"][2]["admin"] is None
    assert len(requested) == 6
    assert all("edge-a.test" not in url for url in requested)


def test_overview_rejects_wrong_identity_and_malformed_metrics(tmp_path):
    config = config_for(tmp_path)
    local = {"node_id": "edge-a", "metrics": None}
    def handler(request):
        node = request.url.host.split(".")[0]
        if node == "edge-b":
            return httpx.Response(200, json={"node_id": "edge-c"})
        return httpx.Response(200, json={"node_id": node, "gallery_requests": "not a count"})
    result = asyncio.run(collect_overview(config, local, transport=httpx.MockTransport(handler)))
    assert result["metrics_nodes_observed"] == 0
    assert all(node.get("metrics") is None for node in result["nodes"])
    assert result["totals"]["image_requests"] == 0


def test_overview_route_calls_collector(tmp_path, monkeypatch):
    async def collect(config, local):
        assert config.node_id == "edge-a"
        assert local["internal"]["ready"] is True
        assert local["admin"]["role"] == "leader"
        return {"nodes": [local]}
    monkeypatch.setattr("edge.main.collect_overview", collect)
    with TestClient(application(tmp_path)) as client:
        response = client.get("/admin/overview")
        assert response.status_code == 200
        assert response.json()["nodes"][0]["metrics"]["node_id"] == "edge-a"


@pytest.mark.parametrize("peer", [False, True])
@pytest.mark.parametrize("failure", ["missing", "unreadable", "disappears"])
def test_cached_file_access_errors_return_complete_error_before_success_headers(tmp_path, populated, monkeypatch, peer, failure):
    from pathlib import Path
    path, catalog = populated
    cache = FakeCache(path)
    original_read = Path.read_bytes
    if failure == "missing":
        path.unlink()
    else:
        def fail_read(target):
            if target == path:
                if failure == "unreadable":
                    raise PermissionError("fixture: unreadable cache entry")
                target.unlink()  # Disappeared after is_file(), before reading.
            return original_read(target)
        monkeypatch.setattr(Path, "read_bytes", fail_read)
    with TestClient(application(tmp_path, catalog=catalog, cache=cache)) as client:
        response = client.get(("/internal" if peer else "") + "/media/forest/v1")
        assert response.status_code == (404 if peer else 503)
        assert response.json()["detail"] == ("Image not cached" if peer else "Image bytes unavailable")
        assert "x-cache-source" not in response.headers
        metrics = client.get("/admin/metrics").json()
        assert metrics["image_successes"] == 0
        assert metrics["cache_hits"] == metrics["peer_fetches"] == metrics["origin_fetches"] == 0
        assert metrics["image_failures"] == int(not peer)
        if peer:
            assert cache.resolved == []
            assert cache.local_queries == [("forest", 1)]


@pytest.mark.parametrize("kind", ["absent", "stub", "double"])
def test_cache_configuration_does_not_claim_operational_readiness(tmp_path, kind):
    cache = None if kind == "absent" else UnimplementedCache() if kind == "stub" else FakeCache(None)
    with TestClient(application(tmp_path, cache=cache)) as client:
        metrics = client.get("/admin/metrics").json()
    configured = kind != "absent"
    assert metrics["cache_configured"] is configured
    assert metrics["cache_integrated"] is configured  # Backward-compatible configuration alias.
    assert metrics["cache_ready"] is (None if configured else False)
    assert metrics["cache_readiness"] == ("unverified" if configured else "not_configured")
    if configured:
        assert "cache_readiness" in metrics["unavailable"]
    if kind == "double":
        assert cache.resolved == cache.local_queries == []  # No invented probe/fetch.


def test_default_cache_uses_published_m2_factory_and_closes_it(tmp_path, monkeypatch):
    from edge.main import create_app
    config = config_for(tmp_path)
    cache = FakeCache(None)
    received = []
    def from_config(actual):
        received.append(actual)
        return cache
    monkeypatch.setattr(ImageCache, "from_config", from_config, raising=False)
    with TestClient(create_app(config_loader=lambda: config, catalog_factory=lambda _: FakeCatalog())) as client:
        assert client.get("/admin/metrics").json()["cache_configured"] is True
        assert cache.closed is False
    assert received == [config]
    assert cache.closed is True


def test_cache_startup_failure_closes_catalog(tmp_path):
    from edge.main import create_app
    catalog = FakeCatalog()
    closed = []
    catalog.close = lambda: closed.append(True)
    def fail(config):
        raise OSError("cache initialization failed")
    with pytest.raises(OSError, match="cache initialization failed"):
        with TestClient(create_app(config_loader=lambda: config_for(tmp_path), catalog_factory=lambda _: catalog, cache_factory=fail)):
            pass
    assert closed == [True]


def test_cache_shutdown_failure_still_closes_catalog(tmp_path):
    cache, catalog = FakeCache(None), FakeCatalog()
    closed = []
    catalog.close = lambda: closed.append(True)
    def fail():
        raise OSError("cache close failed")
    cache.close = fail
    with pytest.raises(OSError, match="cache close failed"):
        with TestClient(application(tmp_path, cache=cache, catalog=catalog)):
            pass
    assert closed == [True]


class ProbedCache(FakeCache):
    """Double that answers M2's readiness and counter probes."""

    def __init__(self, ready):
        super().__init__(None)
        self.is_ready = ready

    def ready(self):
        return self.is_ready

    def stats_snapshot(self):
        return {"origin_requests": 4, "peer_requests": 7}


@pytest.mark.parametrize("ready", [True, False])
def test_metrics_report_cache_probes(tmp_path, ready):
    with TestClient(application(tmp_path, cache=ProbedCache(ready))) as client:
        metrics = client.get("/admin/metrics").json()
    assert metrics["cache_ready"] is ready
    assert metrics["cache_readiness"] == ("ready" if ready else "not_ready")
    assert metrics["origin_requests"] == 4
    assert metrics["peer_requests"] == 7
    assert "cache_readiness" not in metrics["unavailable"]
    assert "origin_requests" not in metrics["unavailable"]
