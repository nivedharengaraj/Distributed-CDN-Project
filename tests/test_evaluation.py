import httpx
import pytest

from scripts.evaluate import evaluate

IMAGE_HEADERS = {"Content-Type": "image/png", "X-Node-ID": "edge-a"}


def gallery(images):
    return {"node_id": "edge-a", "revision": 1, "images": images}


def test_evaluation_groups_actual_sources_and_failures():
    calls = 0
    def handler(request):
        nonlocal calls
        if request.url.path == "/admin/metrics":
            return httpx.Response(404)
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/forest/v1"}]))
        calls += 1
        if calls == 1:
            return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, "X-Cache-Source": "origin"})
        if calls == 2:
            return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, "X-Cache-Source": "local"})
        return httpx.Response(503)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=2)["edges"][0]
    assert result["observed_sources"] == {"origin": 1, "local": 1}
    assert result["cache_hit_ratio"] == 1 / 2
    assert result["cache_hit_ratio_denominator"] == 2
    assert result["metrics_delta"] is None
    rows = {row["request_type"]: row for row in result["summary"]}
    assert rows["image:repeat"]["failures"] == 1
    assert "image:peer" not in rows
    assert rows["image:first"]["requests"] == 1
    assert rows["gallery"]["requests"] == 2


def test_evaluation_reports_empty_gallery_and_unreachable_edge():
    def handler(request):
        if request.url.host == "offline.test":
            raise httpx.ConnectError("offline", request=request)
        return httpx.Response(200, json=gallery([]))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://empty.test", "http://offline.test"], requests=1)
    assert result["edges"][0]["image_path"] is None
    assert result["edges"][0]["cache_hit_ratio"] is None
    assert result["edges"][1]["summary"][0]["failures"] == 1


@pytest.mark.parametrize("path", ["https://other.test/media/f/v1", "//other.test/media/f/v1", "/admin/publish"])
def test_evaluation_accepts_only_relative_public_media_paths(path):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        with pytest.raises(ValueError):
            evaluate(client, ["http://edge.test"], image_path=path)


@pytest.mark.parametrize("restarted", [False, True])
def test_evaluation_uses_interval_counters_and_detects_restart(restarted):
    snapshots = 0
    def handler(request):
        nonlocal snapshots
        if request.url.path == "/admin/metrics":
            snapshots += 1
            count = 0 if snapshots == 1 else 2
            return httpx.Response(200, json={
                "node_id": "edge-a", "started_at_unix": snapshots if restarted else 1,
                "image_requests": count, "cache_hits": count, "origin_requests": None,
                "latency_ms": {"resolve_local": {"count": count, "total": count * 2.0}},
            })
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/f/v1"}]))
        return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, "X-Cache-Source": "local"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=1)["edges"][0]
    if restarted:
        assert result["metrics_delta"] is None
        assert result["resolver_summary"] == []
    else:
        assert result["metrics_delta"]["image_requests"] == 2
        assert result["metrics_delta"]["origin_requests"] is None
        assert result["resolver_summary"] == [{"source": "local", "resolutions": 2, "average_ms": 2.0}]


@pytest.mark.parametrize("status,headers,body", [
    (200, {"Content-Type": "text/html", "X-Node-ID": "edge-a"}, b"<html>wrong upstream</html>"),
    (200, {"X-Node-ID": "edge-a"}, b"image"),
    (200, {"Content-Type": "image/png"}, b"image"),
    (204, IMAGE_HEADERS, b""),
    (206, IMAGE_HEADERS, b"partial image"),
    (200, IMAGE_HEADERS, b""),
    (503, IMAGE_HEADERS, b"unavailable"),
])
def test_evaluation_rejects_invalid_image_responses(status, headers, body):
    def handler(request):
        if request.url.path == "/admin/metrics": return httpx.Response(404)
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/f/v1"}]))
        return httpx.Response(status, headers=headers, content=body)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=1)["edges"][0]
    assert all(sample["error"] for sample in result["samples"] if sample["kind"].startswith("image:"))
    assert result["observed_sources"] == {}
    assert result["cache_hit_ratio"] is None
    assert result["cache_hit_ratio_denominator"] == 0


@pytest.mark.parametrize("header", [None, "not-a-source"])
def test_evaluation_reports_unknown_sources_without_assuming_zero_hits(header):
    def handler(request):
        if request.url.path == "/admin/metrics": return httpx.Response(404)
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/f/v1"}]))
        return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, **({"X-Cache-Source": header} if header else {})})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=1)["edges"][0]
    assert result["observed_sources"] == {"unknown": 2}
    assert result["unclassified_image_successes"] == 2
    assert result["cache_hit_ratio_denominator"] == 0
    assert result["cache_hit_ratio"] is None
    assert all(sample["error"] is None for sample in result["samples"])


def test_evaluation_ratio_excludes_unknown_and_failed_requests():
    sources = iter(["local", None, "peer"])
    def handler(request):
        if request.url.path == "/admin/metrics": return httpx.Response(404)
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/f/v1"}]))
        source = next(sources)
        return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, **({"X-Cache-Source": source} if source else {})})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=2)["edges"][0]
    assert result["cache_hit_ratio"] == 0.5
    assert result["cache_hit_ratio_denominator"] == 2
    assert result["unclassified_image_successes"] == 1


@pytest.mark.parametrize("telemetry", [None, [], "bad", {}, {"resolve_local": None},
    {"resolve_local": []}, {"resolve_local": {}}, {"resolve_local": {"count": "one", "total": 2}},
    {"resolve_local": {"count": 1, "total": float("nan")}},
])
def test_malformed_optional_timings_preserve_http_measurements(telemetry):
    def handler(request):
        if request.url.path == "/admin/metrics":
            # json.dumps permits NaN; use a raw payload to exercise malformed telemetry.
            import json
            return httpx.Response(200, content=json.dumps({"node_id": "edge-a", "started_at_unix": 1, "latency_ms": telemetry}))
        if request.url.path == "/api/gallery":
            return httpx.Response(200, json=gallery([{"url": "/media/f/v1"}]))
        return httpx.Response(200, content=b"image", headers={**IMAGE_HEADERS, "X-Cache-Source": "local"})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = evaluate(client, ["http://edge.test"], requests=1)["edges"][0]
    assert len(result["samples"]) == 3
    assert all(sample["error"] is None for sample in result["samples"])
    assert result["cache_hit_ratio"] == 1
    assert result["resolver_summary"] == []
    assert result["metrics_unavailable"]
