# Member 4 implementation

**Member 4: Ebube Onuorah**

Member 4 is responsible for developing the FastAPI application routes, gallery frontend, admin dashboard, logging and metrics aggregation, automated application and integration tests, and performance evaluation. This includes implementation, component-level technical decisions, integration and validation within the architecture and requirements agreed by the group. The catalog, cache, shared configuration and deployment components remain with their existing team owners.

## Application and cache integration

Each edge node runs the application, with `create_app` loading its configuration, starting the catalog and creating the cache through M2's `ImageCache.from_config(config)`. On shutdown, the application closes the cache's HTTP client before closing the catalog. The catalog is also closed if cache creation or shutdown fails. Tests can supply doubles or disable the cache when checking metadata alone.

The gallery API reads one local catalog snapshot and returns the node ID, catalog revision and image records with versioned media URLs. Because catalog replicas are eventually consistent, a follower can return 404 for a version it has not applied yet, but it never substitutes an older version.

### Public media

`GET /media/{id}/v{version}` first checks that exact version in the local catalog, then calls M2's `resolve(record)`. M2 tries local storage, peers and origin, and verifies fetched bytes against the recorded length and SHA-256 before storing them.

The route returns 404 if the requested image or version is absent from the local catalog, or 503 if the record exists but its bytes are unavailable. Successful responses include the recorded content type, `X-Node-ID`, `X-Cache-Source`, `Cache-Control: no-store` and `X-Content-Type-Options: nosniff`. The handler reads the complete cached file before sending successful headers, so expected file-access errors return a complete error response.

### Peer media

`GET /internal/media/{id}/v{version}` calls only `get_local_only(id, version)`, returning verified local bytes as `application/octet-stream` or 404 if they are unavailable. It never fetches from peers or origin, but it can serve an older verified cache entry after the public catalog advances to a new version.

The application keeps the seven original routes and adds `/admin`, `/admin/metrics` and `/admin/overview`. Full contracts are in [the implementation agreements](2-implementation.md).

## Gallery and dashboard

The gallery at `/` is self-contained HTML, CSS and JavaScript. It requests `/api/gallery`, displays returned titles and image URLs, identifies the serving node and revision, and handles loading, empty results, refresh, API errors and broken images. Titles are inserted as text, and serving the page requires neither a frontend build nor a Node.js runtime.

The dashboard at `/admin` collects status and process metrics from configured edges through a limited number of concurrent HTTP requests with timeouts. It shows unreachable nodes, missing metrics and totals based on partial coverage. A configured cache is not reported as healthy because the interface has no health probe to establish operational readiness. Admin and internal routes are intended for direct edge access within the existing trusted-network setup.

## Logging and metrics

Request logs use standard Python logging. Lock-protected process counters record completed requests, failures, public image sources and timings. Peer requests have separate counters, so they do not increase public cache-hit counts. Metrics are not replicated and reset when an edge process restarts.

The server's local cache-hit ratio is local hits divided by all public image requests, including failures, and is null before the first request. Successful origin resolutions are counted, but individual origin HTTP attempts are unavailable through the current interface. Latency values appear only after requests have been observed, while overview totals show how many nodes supplied metrics and whether coverage is partial.

## HTTP evaluation

`scripts/evaluate.py` sends actual full-body HTTP requests to the supplied edge URLs. Its JSON report includes raw samples, failures, first and repeated requests, observed cache sources and available metric deltas. An image success requires HTTP 200, a non-empty image response and `X-Node-ID`. Missing or invalid source headers are reported as unknown, and missing or malformed optional metrics do not discard the HTTP measurements.

Unlike the server's local-hit ratio, the evaluator's source-hit ratio uses only successful images with a known source as its denominator. The evaluator does not decode images or independently check each response against metadata hashes; the real delivery test separately compares downloaded bytes and hashes with the staged records.

Set the variables below to the actual direct edge URLs, an exact media path returned by the catalog and a chosen evidence directory:

```bash
mkdir -p "$RESULTS_DIR"
.venv/bin/python scripts/evaluate.py \
  --edge "$EDGE_A_URL" --edge "$EDGE_B_URL" --edge "$EDGE_C_URL" \
  --image-path "$MEDIA_PATH" --requests 20 \
  --label 'Record build, topology and cache preparation' \
  --output "$RESULTS_DIR/member4-evaluation.json"
```

The CLI exits with code 1 when measured requests or responses fail. First/repeated and source groups overlap, so do not add them as separate traffic totals. Since the script does not prepare cold caches, record cache preparation and other traffic when interpreting the results. Do not report fixture timings as CDN performance or claim geographic acceleration from VMs on one computer.

## Setup and tests

Use Python 3.10 and the existing requirements, with Node.js 18+ for frontend tests. The application itself does not need Node.js. Reuse a suitable environment if one already exists, or run the following from the repository root to create a new one:

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
node --test tests/test_frontend.cjs
```

On Linux, use `python3.10 -m venv .venv` and `.venv/bin/python` for the same pip and pytest commands. The Node wrapper skips if Node is absent; record that skip rather than claiming complete frontend verification.

For the labelled development preview on Windows:

```powershell
.\.venv\Scripts\python.exe -m tests.preview --scenario populated --port 8010
```

Open `http://127.0.0.1:8010/` and `/admin`. Other scenarios are `empty`, `broken` and `error`. This preview demonstrates UI behavior using a fake catalog and cache; it does not verify distributed delivery.

For real edge startup, copy `infra/cluster.example.json` to the ignored `infra/cluster.local.json` only if no local configuration exists. Configure actual reachable HTTP/Raft/origin addresses. Each node uses the same cluster map and a different NODE_ID. Run one worker per edge:

```bash
NODE_ID=edge-a .venv/bin/python -c 'import logging, uvicorn; from edge.config import load_config; from edge.main import app; logging.basicConfig(level=logging.INFO); c=load_config(); uvicorn.run(app, host=c.http_bind_host, port=c.http_bind_port, workers=1)'
```

Use edge-b and edge-c on their respective nodes. Existing HTTP/Raft bind overrides and `CLUSTER_CONFIG_PATH` work as before. M1's publisher/startup scripts are still placeholders, and the sample Nginx configuration still needs deployment settings.

## Recorded verification

These results predate the documentation edits. Application and test files remain unchanged, and no tests were rerun for wording changes.

| Build and environment | Recorded result |
| --- | --- |
| Main implementation `172099d` plus Member 4, Windows Python 3.10.22 | **100 passed, 1 warning in 18.51s**, no skips |
| Same implementation/test bytes, Ubuntu 22.04.5 VirtualBox, Python 3.10.12 | **100 passed, 1 warning in 14.40s**, no skips |
| Standalone frontend checks, Ubuntu Node 22.23.5 | **10 passed**, no failures or skips |
| Ubuntu dependency, compilation and OpenAPI checks | No broken requirements; compilation passed; 10 application paths |
| Current implementation on the older stub-only base, Windows | **69 passed, 1 skipped, 1 warning in 9.01s**; real-cache test skips when M2's adapter is absent |
| Earlier reviewed Ubuntu snapshot | **66 passed, 1 warning in 4.64s**; a separate historical build |

The warning comes from the existing Starlette/httpx TestClient deprecation; dependency pins were preserved. The standalone Node checks overlap the Python wrapper's frontend coverage, so they are not ten additional distinct pytest tests.

Adapter, error and telemetry cases use explicit doubles. Frontend tests execute the actual page scripts against a test DOM, not a full browser. Existing catalog integration uses real Raft participants with in-process HTTP clients.

`tests/test_real_delivery.py` uses three independent Uvicorn processes, real Raft catalogs, M2's unchanged cache and a test-only HTTP origin serving staged PNGs. It verifies readiness and catalog convergence, origin-to-local and peer-to-local transitions, exact bytes and versions, no extra origin request for peer/local retrieval, stale publication 409, unknown versions 404, unavailable bytes 503, peer misses 404, actual evaluator requests and all-node dashboard observations. It uses no mock cache, catalog or HTTP transport. Direct admin publication and the test origin do not represent M1's deployed publisher.

The tested source archive is `member4-current-main-test-source.zip`, SHA-256 `0509747b75e8a3ff2b672ef645428667c5dcad99c64ec778f9814164f5f3a41e`. Main `18594a5efde2cd0fe902e3c8fee0b00d81b3a474` adds only a team test report after the tested implementation baseline `172099d0dc761be361a71cbf1ae165c1ea832459`. Later documentation edits change the full source hash but leave implementation and test bytes unchanged. The manifests distinguish these revisions, while the original archives, hashes and logs remain unchanged.

The original reviewed Ubuntu archive has SHA-256 `45d7b13aa612618c4dfd04b68bbfefa34dd449c523e23ceca0e5a5366dd891f1`. All 39 original guest files matched it before and after the separate 100-test verification. The original environment configuration was unchanged. The documentation edits did not access the VM source or environment.

## Limitations and deployment checks

Image bodies are buffered before success headers, so memory use grows with image size and concurrent requests. Catalog reads are eventually consistent. Metrics are process-local snapshots, reset on restart and may have partial coverage. Individual origin attempt counts and operational cache readiness remain unavailable. The prototype retains its trusted-network assumption; no authentication feature was added.

The Member 4 tests do not establish combined image delivery across three separate VMs, the actual M1 publisher, Nginx browser routing, separate-laptop networking or production performance. [The deployment checklist](7-member-4-integration-checklist.md) records those pending checks. M2's published cache interface has been tested; actual deployment still needs concrete origin/peer settings and cache directories.

The [Member 4 AI-use record](8-member-4-ai-use.md) describes assistance with explanations, implementation approaches, troubleshooting, debugging, code review, tests and documentation. Member 4 remains responsible for understanding and evaluating the solutions used, while decisions about shared functionality, component responsibilities and integration remain with the project team.
