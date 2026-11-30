# Scope 1 implementation agreements

**Member 4: Ebube Onuorah**, responsible for developing the application routes, gallery, dashboard, logging and metrics aggregation, automated application/integration tests and performance evaluation. This includes implementation, component-level technical decisions, integration and validation within the architecture and requirements agreed by the group. Other component ownership remains as listed below.

The prototype runs the same FastAPI edge application on three Linux VMs. Each edge holds a locally applied catalog replica, with PySyncObj/Raft ordering metadata updates. The planned image delivery path reads bytes from the edge's own cache, the other two edges or the origin. M1 coordinates origin and Nginx placement for the shared laptop test.

## Shared image and publication models

`ImageRecord` in `edge/models.py` is shared by the catalog, cache, and API. `PublishRequest` has the same fields plus the required, nullable `expected_version` field.

| Field | Contract |
| --- | --- |
| `id` | Stable image identifier used in public URLs |
| `title` | Display title |
| `version` | Positive integer identifying the image version |
| `content_type` | MIME type of the image bytes |
| `size_bytes` | Exact byte length |
| `sha256` | SHA-256 digest of the exact bytes, as a hexadecimal string |
| `origin_key` | Relative path to the immutable object under the origin's `objects/` directory |

To create an image, send `version=1` and `expected_version=null`. To replace an image, send its current version as `expected_version` and the next integer as `version`. The catalog checks the expectation when applying the replicated operation, after Raft has ordered it. If two replacement requests both expect version 1, at most one succeeds. Each successful application increments the catalog-wide `revision` once. A rejected operation leaves the revision unchanged. The revision tracks successful catalog changes across all images and is distinct from an individual image version or the Raft log index.

The publisher stages the complete object at the origin and ensures it is readable before it submits metadata to the leader's HTTP endpoint. The origin key includes both the proposed version and the digest, for example `forest/v2-<sha256>.jpg`. Two competing publishers can stage different bytes for version 2 without overwriting each other's object. The public URL stays `/media/forest/v2`, and the applied metadata selects the winning origin object.

### Example publication

The following example replaces version 1 of `forest`. In a real request, the publisher computes the size and digest from the staged bytes.

```json
{
  "id": "forest",
  "title": "Forest",
  "version": 2,
  "expected_version": 1,
  "content_type": "image/jpeg",
  "size_bytes": 245000,
  "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "origin_key": "forest/v2-0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef.jpg"
}
```

A successful response confirms application and includes the resulting revision.

```json
{"id": "forest", "version": 2, "revision": 3}
```

## Python component contracts

| Owner | Interface | Contract |
| --- | --- | --- |
| M3 · Catalog | `get_snapshot()` | Returns the locally applied revision and current image records together, so a gallery response describes one catalog state. |
| M3 · Catalog | `get_for_requested_version(image_id, version)` | Returns the record only if the requested version is current on this replica. |
| M3 · Catalog | `publish(record, expected_version)` | Reports applied success with the new revision, version conflict, temporary unavailability, or an unknown outcome. |
| M2 · Cache | `resolve(record)` | Resolves bytes from the local cache, then each peer's cache, then origin. Verifies received bytes against the record's length and SHA-256 before storing or serving them. Reports `local`, `peer`, or `origin` for a successful result. |
| M2 · Cache | `get_local_only(image_id, version)` | Returns a previously verified local copy for that exact version or a miss. Makes zero outbound requests. |
| M4 · API | Route handlers | Translate component results into HTTP responses. The public media handler looks up metadata for the exact requested version before resolving bytes. |

M2 can develop against example `ImageRecord` instances. M4 can use fake catalog and cache implementations to wire the routes. The catalog uses PySyncObj's synchronous apply confirmation with a bounded wait.

## M2 cache details

- `ImageCache.from_config(config)` builds the cache from `EdgeConfig`: the cache directory is `runtime/<node>/cache`, peers are the other two `http_url` entries in node-ID order, and the origin URL is `{origin_base_url}/objects/{origin_key}`. `close()` closes the HTTP client the cache created.
- Each peer or origin request uses a 1 s connect and 5 s read timeout. A peer `404`, connection error, timeout, non-`200` status, or bytes with the wrong size or SHA-256 move on to the next source. The download stops as soon as it exceeds `size_bytes`.
- Verified bytes are written to a temporary file and moved to `<cache_dir>/<id>/v<version>` atomically. A local hit re-checks size and SHA-256 and re-fetches a damaged entry. IDs and origin keys with path separators, `..`, or absolute paths are rejected before any disk or network access.
- `ready()` reports whether the cache directory exists and is writable. `stats_snapshot()` returns process-local counters: `local_hits`, `peer_fetches`, `origin_fetches` (successful sources), `peer_requests` and `origin_requests` (every attempt, including misses and failures), `verification_failures`, `source_errors`, and `misses`.

## FastAPI catalog integration

- Each app process starts one `RaftCatalog` in its lifespan and closes it on shutdown. Run one Uvicorn worker per edge. Importing the app or generating its OpenAPI schema does not start Raft.
- Start each process with `NODE_ID` set to its own ID and the same three-node JSON config. `CLUSTER_CONFIG_PATH` defaults to `infra/cluster.local.json`. `RAFT_BIND_ADDRESS` optionally overrides the local Raft listener while keeping the advertised address in the cluster config. Use the local interface address when these differ.
- The synchronous publication handler waits for application without blocking the FastAPI event loop. The publisher sends the request to the currently reported leader. A follower returns `publication_unavailable`. Timeout or loss of confirmation after attempting submission maps to `publication_outcome_unknown`.
- The gallery reads one local snapshot. Media does an exact-version catalog lookup, then calls M2's synchronous `resolve(record)` interface. The default app constructs M2's cache using its published `ImageCache.from_config` adapter. Explicit `cache_factory=None` disables it for metadata-only tests; with no cache a known version returns `503` and an absent version returns `404`. Current-main cache retrieval is covered by real HTTP tests, separately from adapter tests using doubles.
- This milestone keeps catalog and Raft state in memory. Restart recovery remains outside the verified behavior.

## HTTP contract

| Route | Response and behavior |
| --- | --- |
| `GET /` | Returns the gallery page. |
| `GET /api/gallery` | Returns `node_id`, `revision`, and `images` from the locally applied catalog. Each image has `id`, `title`, `version`, and `url`. |
| `GET /media/{id}/v{version}` | Returns the exact bytes with `Content-Type`, `X-Node-ID`, and `X-Cache-Source`. Returns `404` when the requested version is absent from the local catalog and `503` when the catalog knows the version but no source can supply valid bytes. |
| `GET /internal/media/{id}/v{version}` | Returns the exact local cached bytes or `404`. |
| `GET /internal/status` | Returns `node_id`, `ready`, and `revision` for peer checks. |
| `GET /admin/status` | Returns `node_id`, `revision`, and Raft role, plus the leader's node ID when known. The publisher uses this information to select the leader's HTTP endpoint. |
| `POST /admin/publish` | Returns `200` with `id`, `version`, and `revision` after confirmed application, `409` for a version conflict, and `422` for malformed input. Returns `503` with a machine-readable code for temporary unavailability or an unknown outcome. |
| `GET /admin` | M4 inspection page, intended for direct edge access. |
| `GET /admin/metrics` | M4 per-process request counters, source counts, latency summaries, cache integration flag and unavailable measurements. |
| `GET /admin/overview` | M4 inspection of the configured three nodes; reports independent status/metrics failures and partial totals. |

Use `publication_unavailable` when the edge knows it could not submit the request, for example when there is no known leader before submission. Use `publication_outcome_unknown` when the edge cannot confirm the outcome, for example after a timeout while awaiting application. The publisher checks the catalog before retrying. A lagging replica that has yet to show the change cannot establish that the operation failed.

The `503` body uses FastAPI's error shape, for example `{"detail":{"code":"publication_outcome_unknown","message":"Raft did not confirm the publication outcome."}}`. Clients use `detail.code` to decide how to handle the error, while the message explains it to the user.

### Example gallery response

```json
{
  "node_id": "edge-a",
  "revision": 3,
  "images": [
    {"id": "forest", "title": "Forest", "version": 2, "url": "/media/forest/v2"}
  ]
}
```

### Visibility across edges

The gallery reads the serving edge's local replica, so a publication can become visible on different edges at different times. A browser can get a gallery listing version 2 from Edge A and then receive a `404` for `/media/forest/v2` from Edge B while B is catching up. B never substitutes version 1. Once an edge applies version 2, the public URL for version 1 may also return `404`, even if its immutable bytes remain cached. During the demo, check that all three edges report the new revision before showing the updated gallery.

## Cluster configuration and VM checks

The cluster configuration has three entries named `edge-a`, `edge-b`, and `edge-c`. Each entry supplies a peer-reachable HTTP URL and a separate Raft address. The config also supplies the origin base URL, and `NODE_ID` selects the local entry. Each VM runs one edge worker and one Raft participant, with its own runtime directories. Nginx forwards browser requests for the page, gallery API, and public media. Peers call internal routes directly, and the publisher calls the selected leader directly.

[`infra/cluster.example.json`](../infra/cluster.example.json) shows the schema with example IP addresses. Use `infra/cluster.local.json` for deployment addresses. `origin_base_url` points to the origin HTTP root, and clients append `/objects/` and the record's `origin_key` to build the object URL.

The development baseline is Python 3.10 with the pins in `requirements.txt`. The shared test and demonstration use local Linux VMs on separate laptops connected to the team hotspot. Follow the [team setup guide](1-team-setup-guide.md) for deployment checks.

The planned ports are `8000` for edge HTTP, `4321` for Raft, `9000` for the origin, and `8080` for Nginx. Use peer-reachable addresses agreed for the test. The browser reaches Nginx through its advertised HTTP endpoint.

The [three-VM rehearsal report](4-three-vm-catalog-rehearsal.md) records successful peer readiness checks, leader election, application of two catalog versions, and rejection of a stale publication on three VirtualBox guests.

## M4 application integration and observation

`create_app(cache_factory=...)` connects the application to M2's cache. The factory receives `EdgeConfig` and returns an object with the existing `ImageCache` methods. By default, it calls M2's `ImageCache.from_config(config)`; on the earlier stub baseline, where that adapter is absent, it returns no cache. Tests can pass `cache_factory=None` when checking metadata alone.

On shutdown, the application closes the owned cache client before the catalog, and still closes the catalog if cache creation or shutdown fails. This requires no catalog, schema or M2 implementation changes. Synchronous cache and publication routes run in FastAPI's worker thread pool.

The media handler reads the full verified file before creating a byte `Response` with successful headers. Expected file-access errors therefore return public `503` or peer `404`, even if a file disappears after the initial check. This buffers one response body per concurrent media request, so large files increase memory use. M4 leaves byte verification and network fetching to M2.

The public media route passes the exact matching `ImageRecord` to `resolve` and returns `X-Node-ID`, `X-Cache-Source` and its catalog content type. A cache miss, unimplemented cache or storage error maps to `503`. Peer media calls only `get_local_only(id, version)` and returns its verified path as `application/octet-stream`, or `404`. It can serve an exact historical cached version independently of the current catalog pointer, allowing a lagging peer to retrieve that version. Unexpected implementation bugs remain server errors rather than being treated as cache misses.

HTML includes its CSS and vanilla JavaScript, so M1's public proxy only needs the already agreed `/`, `/api/gallery`, and `/media/` routes. Admin and internal routes stay on direct edge endpoints. Responses use `Cache-Control: no-store` so browser/proxy caching does not bypass the catalog-version gate or distort the demonstration counters.

Metrics count completed response bodies. Public image `2xx` responses are successes; other responses, validation failures and incomplete/error responses are failures. Peer requests have a separate counter and never inflate public cache hits. Source counters increment only for successful responses with a known resolver source. `cache_hit_ratio` is local hits / all public image requests, including failures; it is null before the first request. `latency_ms` holds count, total, average and maximum server duration for gallery, public image, peer image and other requests, plus public image groups by source. `resolve_local`, `resolve_peer`, and `resolve_origin` time successful resolver calls including their file-existence check, excluding HTTP body delivery. No source timing is reported before observation.

`origin_fetches` counts successful public responses resolved from origin. It does not measure failed origin attempts or origin traffic on a peer. `origin_requests` is null, with a reason, because M2's interface exposes no attempt counters. `cache_configured` reports only object/configuration presence; `cache_integrated` remains a backward-compatible alias for that same fact. With an object configured, `cache_ready` is null and `cache_readiness` is `unverified`, because M2 supplies no operational readiness probe. With no object, these are false and `not_configured`. The dashboard never labels a configured object operationally ready. These are process-local counters, reset on startup; they are neither persisted nor replicated by Raft.

Overview reads the local state directly and requests `/internal/status`, `/admin/status`, and `/admin/metrics` from each configured peer concurrently with a two-second timeout per request. It validates node identities and status payloads. Missing metrics from older peers are shown as unavailable rather than zero. Totals include only nodes with valid counters and show the observed and expected node counts. Because status and metrics are independent snapshots, they are not a consensus read or a durable cluster total.

See [M4 implementation and demonstration](5-member-4-implementation.md) for commands, evaluation procedure, observed checks, and remaining dependencies.

The HTTP evaluator validates every gallery response and requires a full HTTP `200`, non-empty `image/*` body and `X-Node-ID` for image success. Missing or invalid source headers produce `unknown` attribution, not an assumed miss. Its local-hit ratio uses only successful images with known source and reports that denominator; it is null when none have known source. This differs from the server process ratio (local hits / all public image requests). Optional malformed metrics are reported as unavailable without discarding HTTP samples. The evaluator checks the HTTP response contract, not image decoding or SHA-256 integrity, which remain M2 responsibilities.
