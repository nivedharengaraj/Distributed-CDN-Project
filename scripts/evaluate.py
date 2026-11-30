"""Read-only, sequential HTTP evaluation against explicitly selected edges."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from math import isfinite
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

import httpx


def metrics_snapshot(client, base):
    try:
        response = client.get(base + "/admin/metrics")
        response.raise_for_status()
        value = response.json()
        return value if isinstance(value, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def safe_media_path(path):
    if not isinstance(path, str):
        raise ValueError("Media URL must be a string.")
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/media/") or parsed.fragment:
        raise ValueError("Use a relative /media/... URL from /api/gallery.")
    return path


def nonnegative_number(value):
    try:
        return type(value) in (int, float) and isfinite(value) and value >= 0
    except OverflowError:
        return False


def timing(value):
    if not isinstance(value, dict):
        return None
    if type(value.get("count")) is not int or value["count"] < 0 or not nonnegative_number(value.get("total")):
        return None
    return value


def telemetry_interval(before, after):
    """Optional telemetry must never discard completed HTTP observations."""
    unavailable = []
    if not before or not after:
        return None, [], ["Before/after metrics unavailable or malformed."]
    if (not isinstance(before.get("node_id"), str) or not before["node_id"] or
            before["node_id"] != after.get("node_id") or
            not nonnegative_number(before.get("started_at_unix")) or
            not nonnegative_number(after.get("started_at_unix")) or
            before["started_at_unix"] != after.get("started_at_unix")):
        return None, [], ["Process identity unavailable or changed; counter deltas unavailable."]
    keys = ("gallery_requests", "image_requests", "image_successes", "image_failures",
            "cache_hits", "peer_fetches", "origin_fetches", "origin_requests")
    deltas = {}
    for key in keys:
        old, new = before.get(key), after.get(key)
        deltas[key] = new - old if type(old) is int and type(new) is int and 0 <= old <= new else None
        if deltas[key] is None:
            unavailable.append(f"{key}: interval counter unavailable.")
    old_timings, new_timings = before.get("latency_ms"), after.get("latency_ms")
    if not isinstance(old_timings, dict) or not isinstance(new_timings, dict):
        return deltas, [], unavailable + ["Resolver timings unavailable: latency_ms is missing or malformed."]
    summary = []
    for source in ("local", "peer", "origin"):
        key = "resolve_" + source
        # An absent group on this implementation means no observation yet.
        old = timing(old_timings.get(key, {"count": 0, "total": 0}))
        new = timing(new_timings.get(key, {"count": 0, "total": 0}))
        if old is None or new is None or new["count"] < old["count"] or new["total"] < old["total"]:
            unavailable.append(f"{key}: malformed or reset timing.")
            continue
        count, elapsed = new["count"] - old["count"], new["total"] - old["total"]
        if count > 0:
            summary.append({"source": source, "resolutions": count, "average_ms": elapsed / count})
    return deltas, summary, unavailable


def evaluate(client, edges, *, requests=10, image_path=None):
    if requests < 1:
        raise ValueError("requests must be positive")
    if image_path:
        safe_media_path(image_path)
    report = {"recorded_at": datetime.now(timezone.utc).isoformat(), "edges": []}
    for raw_base in edges:
        base = raw_base.rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Each edge must be an HTTP(S) origin without a path, query or fragment.")
        before = metrics_snapshot(client, base)
        samples = []

        def measure(path, kind):
            started = perf_counter()
            response = None
            error = None
            try:
                response = client.get(base + path)
                # httpx loads the entire body before returning.
                response.raise_for_status()
                if kind.startswith("image:"):
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if (response.status_code != 200 or not content_type.startswith("image/") or
                            not content_type[6:] or not response.content or
                            not response.headers.get("x-node-id", "").strip()):
                        error = "Invalid image response: expected HTTP 200, non-empty image/* body and X-Node-ID."
            except httpx.HTTPError as failure:
                error = str(failure)
            source = response.headers.get("x-cache-source") if response is not None else None
            if error or not kind.startswith("image:"):
                source = None
            elif source not in ("local", "peer", "origin"):
                source = "unknown"
            samples.append({"kind": kind, "latency_ms": (perf_counter() - started) * 1000,
                            "status": response.status_code if response is not None else None,
                            "source": source, "error": error})
            return response if error is None else None

        selected = image_path
        for _ in range(requests):
            response = measure("/api/gallery", "gallery")
            if response is not None:
                try:
                    data = response.json()
                    if (not isinstance(data, dict) or not isinstance(data.get("images"), list) or
                            not isinstance(data.get("node_id"), str) or type(data.get("revision")) is not int):
                        raise ValueError("Expected node_id, revision and images list")
                    images = data["images"]
                    if selected is None and images:
                        selected = safe_media_path(images[0]["url"])
                except (KeyError, IndexError, TypeError, ValueError) as failure:
                    samples[-1]["error"] = f"Invalid gallery response: {failure}"
        if selected:
            measure(selected, "image:first")
            for _ in range(requests):
                measure(selected, "image:repeat")
        after = metrics_snapshot(client, base)
        deltas, resolver_summary, unavailable = telemetry_interval(before, after)
        groups = defaultdict(list)
        for sample in samples:
            groups[sample["kind"]].append(sample)
            if sample["kind"].startswith("image:") and sample["source"]:
                groups["image:" + sample["source"]].append(sample)
        summary = []
        for name, values in groups.items():
            summary.append({
                "request_type": name, "requests": len(values),
                "failures": sum(value["error"] is not None for value in values),
                "average_ms": sum(value["latency_ms"] for value in values) / len(values),
            })
        image_samples = [value for value in samples if value["kind"].startswith("image:")]
        sources = Counter(value["source"] for value in image_samples if value["source"])
        known_sources = sum(sources[source] for source in ("local", "peer", "origin"))
        report["edges"].append({
            "url": base, "image_path": selected, "samples": samples, "summary": summary,
            "observed_sources": dict(sources),
            "cache_hit_ratio": sources["local"] / known_sources if known_sources else None,
            "cache_hit_ratio_denominator": known_sources,
            "unclassified_image_successes": sources["unknown"],
            "metrics_unavailable": unavailable,
            "metrics_delta": deltas,
            "resolver_summary": resolver_summary,
            "note": "No cache was cleared. First request may already be warm. Source groups overlap first/repeat rows. Missing source groups were not observed.",
        })
    return report


def print_report(report):
    for edge in report["edges"]:
        print(f"\n{edge['url']}  {edge['image_path'] or '(no gallery image available)'}")
        print(f"{'Request type':<20} {'Requests':>8} {'Failures':>8} {'Avg ms':>12}")
        for row in edge["summary"]:
            print(f"{row['request_type']:<20} {row['requests']:>8} {row['failures']:>8} {row['average_ms']:>12.3f}")
        ratio = edge["cache_hit_ratio"]
        print("Observed local hit ratio:", f"{ratio:.1%}" if ratio is not None else "unavailable")
        print(f"Ratio denominator: {edge['cache_hit_ratio_denominator']} successful images with known source; {edge['unclassified_image_successes']} successful images unclassified.")
        for reason in edge["metrics_unavailable"]:
            print("Unavailable telemetry:", reason)
        print("Process counter deltas:", json.dumps(edge["metrics_delta"]))
        for row in edge["resolver_summary"]:
            print(f"Resolver {row['source']}: {row['resolutions']} resolutions, average {row['average_ms']:.3f} ms")
        print(edge["note"])
    print("\nOrigin HTTP attempt count is unavailable unless M2 exposes it. Successful origin resolutions are separate.")
    print("VMs sharing one physical computer show comparative behavior, not geographical CDN acceleration.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edge", action="append", required=True, help="Direct edge origin; repeat for each edge")
    parser.add_argument("--requests", type=int, default=10, help="Gallery requests and repeat image requests per edge")
    parser.add_argument("--image-path", help="Exact /media/... URL; otherwise select the first catalog image")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--output", type=Path, help="Optional JSON report")
    parser.add_argument("--label", default="Manual evaluation", help="Describe the actual test setup")
    args = parser.parse_args()
    if args.requests < 1 or args.timeout <= 0:
        parser.error("requests and timeout must be positive")
    try:
        with httpx.Client(timeout=args.timeout, trust_env=False) as client:
            report = evaluate(client, args.edge, requests=args.requests, image_path=args.image_path)
    except ValueError as error:
        parser.error(str(error))
    report["label"] = args.label
    print(args.label)
    print_report(report)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    failed = any(sample["error"] for edge in report["edges"] for sample in edge["samples"])
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
