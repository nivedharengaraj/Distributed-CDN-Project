"""Per-process observations, plus the counters M2's cache reports about itself."""

from collections import Counter
from logging import getLogger
from threading import Lock
from time import perf_counter, time

logger = getLogger(__name__)
SOURCES = ("local", "peer", "origin")


class Metrics:
    def __init__(self):
        self._lock = Lock()
        self.started_at = time()
        self.requests = Counter()
        self.sources = Counter()
        self.timings = {}

    def observe(self, kind, status, elapsed_ms, source=None):
        with self._lock:
            self.requests[kind + "_requests"] += 1
            if kind == "image":
                success = 200 <= status < 300
                self.requests["image_successes" if success else "image_failures"] += 1
                if success and source in SOURCES:
                    self.sources[source] += 1
                    self._timing("image_" + source, elapsed_ms)
            self._timing(kind, elapsed_ms)

    def _timing(self, key, elapsed_ms):
        count, total, maximum = self.timings.get(key, (0, 0.0, 0.0))
        self.timings[key] = count + 1, total + elapsed_ms, max(maximum, elapsed_ms)

    def observe_resolution(self, source, elapsed_ms):
        with self._lock:
            self._timing("resolve_" + source, elapsed_ms)

    def snapshot(self, node_id, cache_integrated, cache_ready=None, cache_stats=None):
        """cache_ready and cache_stats come from M2's probes, or None when unavailable."""
        probed = cache_integrated and isinstance(cache_ready, bool)
        origin_requests = (cache_stats or {}).get("origin_requests") if cache_integrated else None
        peer_requests = (cache_stats or {}).get("peer_requests") if cache_integrated else None
        with self._lock:
            requests = {key: self.requests[key] for key in (
                "gallery_requests", "image_requests", "image_successes", "image_failures",
                "peer_image_requests",
            )}
            return {
                "node_id": node_id,
                "started_at_unix": self.started_at,
                "scope": "one process; counters reset on restart",
                "cache_integrated": cache_integrated,
                "cache_configured": cache_integrated,
                "cache_ready": cache_ready if probed else (None if cache_integrated else False),
                "cache_readiness": (
                    ("ready" if cache_ready else "not_ready") if probed
                    else "unverified" if cache_integrated else "not_configured"
                ),
                **requests,
                "cache_hits": self.sources["local"],
                "peer_fetches": self.sources["peer"],
                "origin_fetches": self.sources["origin"],
                "cache_hit_ratio": (
                    self.sources["local"] / requests["image_requests"]
                    if requests["image_requests"] else None
                ),
                # Every outbound attempt by the cache, including misses and failures.
                "origin_requests": origin_requests,
                "peer_requests": peer_requests,
                "unavailable": {
                    **({"origin_requests": "The cache did not report its request counters."} if origin_requests is None else {}),
                    **({"cache_readiness": "The cache did not answer its readiness probe."} if cache_integrated and not probed else {}),
                    **({"cache": "M2 cache factory has not been connected."} if not cache_integrated else {}),
                },
                "latency_ms": {
                    key: {"count": count, "total": total, "average": total / count, "max": maximum}
                    for key, (count, total, maximum) in self.timings.items()
                },
            }


class RequestMetricsMiddleware:
    """Time complete HTTP bodies, including FileResponse and failed responses."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        kind = (
            "image" if path.startswith("/media/") else
            "peer_image" if path.startswith("/internal/media/") else
            "gallery" if path == "/api/gallery" else "other"
        )
        started = perf_counter()
        status = 500
        source = None
        complete = False

        async def tracked_send(message):
            nonlocal status, source, complete
            if message["type"] == "http.response.start":
                status = message["status"]
                # Catalog and status reads must reach the selected process.
                if kind == "gallery" or path.startswith("/admin/") or path == "/internal/status":
                    message = {**message, "headers": [*message.get("headers", []), (b"cache-control", b"no-store")]}
                headers = dict(message.get("headers", []))
                source = headers.get(b"x-cache-source", b"").decode("ascii", errors="replace")
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                complete = True

        try:
            await self.app(scope, receive, tracked_send)
        finally:
            elapsed = (perf_counter() - started) * 1000
            if not complete:
                status = 500
            state = scope["app"].state
            state.metrics.observe(kind, status, elapsed, source)
            if kind != "other":
                logger.info(
                    "node=%s method=%s path=%s status=%s source=%s duration_ms=%.3f",
                    getattr(state, "node_id", "unstarted"), scope["method"], path,
                    status, source or "unavailable", elapsed,
                )
