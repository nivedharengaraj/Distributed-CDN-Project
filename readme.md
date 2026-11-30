# Distributed CDN for an Image Gallery

A Distributed Systems course project that uses image delivery to demonstrate peer communication, shared state, and consensus. The Scope 1 prototype is designed to run the same FastAPI application on three edge nodes. Each edge holds a local image cache and a replica of the image catalog.

**Current status.** Catalog and Raft behavior have been verified separately on three VMs. Member 4 is responsible for developing the application routes, gallery, admin dashboard, logging and metrics aggregation, application/integration tests and evaluation, including component integration and validation within the group's agreed architecture. The recorded combined suite passed 100 tests on both Windows and Ubuntu. The real delivery test uses three processes and a test-only origin; full application delivery through the team publisher and Nginx across three VMs remains pending. See [the implementation guide](docs/5-member-4-implementation.md) for exact results and limitations.

## Architecture

- **Browser and proxy.** Nginx is the planned browser entry point. It distributes requests for the gallery page (`/`), catalog (`/api/gallery`), and versioned images (`/media/{id}/v{version}`) across the three edges.
- **Image delivery.** An edge looks for the exact requested version in its local cache, then checks the other two edges before falling back to the origin. Peer lookups are cache-only. Fetched bytes are checked against the catalog's size and SHA-256 digest before they are stored or served.
- **Catalog and publication.** PySyncObj/Raft orders metadata changes across the three edges. Image bytes stay at the origin and in edge caches. Publication stages the immutable object at the origin first, then submits its metadata to the Raft leader. A replacement must match the catalog's current version when applied. An applied change increments the catalog revision.

Each gallery response reflects the serving edge's locally applied catalog, so visibility is eventually consistent. For example, a browser can see version 2 in the gallery from Edge A and receive a temporary `404` for that exact version from Edge B while B catches up. Edge B never substitutes an older version.

## Local development

The project targets **Python 3.10**. From the repository root, create a virtual environment, install the pinned dependencies, and run the test suite.

**Windows PowerShell**

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest
```

**Linux**

```bash
python3.10 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest
```

The suite checks route registration, catalog rules, and HTTP publication backed by three local Raft peers.

The gallery is served at `/` and the inspection UI at `/admin` on a direct edge URL, with no frontend build required. See the [Member 4 guide](docs/5-member-4-implementation.md) for exact startup commands, the labelled development preview, evaluation, verification results and integration limits. Optional frontend behavior tests use Node.js 18+ built-ins and otherwise report a skip; the application itself needs no Node.js runtime.

## Repository guide

| Area | Files | Lead |
| --- | --- | --- |
| Configuration, origin, and startup | `edge/config.py`, `infra/`, `scripts/`, `origin/objects/` | M1 |
| Cache and image retrieval | `edge/cache.py`, `tests/test_cache.py` | M2 |
| Shared schemas and replicated catalog | `edge/models.py`, `edge/catalog.py`, `tests/test_catalog.py` | M3 |
| Application, frontend, dashboard, metrics, tests and evaluation | `edge/main.py`, `frontend/`, `edge/metrics.py`, `edge/monitoring.py`, application/integration tests, `scripts/evaluate.py` | Member 4: Ebube Onuorah |

See the [Scope 1 scenarios](scope1_scenarios.md#6-minimal-acceptance-checklist) for the demo acceptance checks. [Video support](scope2_video_extension%20%281%29.md) is an optional extension. The [large-scale architecture](scope3_global_architecture.md) is a design exercise.

## Documentation

1. [Team setup guide](docs/1-team-setup-guide.md) for development and the shared laptop VM test.
2. [Implementation agreements](docs/2-implementation.md) for data models, component interfaces, and HTTP behavior.
3. [University VM verification](docs/3-vm-setup-verification.md) for the November 25 scaffold, peer TCP, and origin checks on the earlier testbed.
4. [Three-VM catalog rehearsal](docs/4-three-vm-catalog-rehearsal.md) for the November 29 setup commands and results. All six peer HTTP checks passed, the three guests elected a leader, and all replicas converged at version 2 and revision 2 after rejecting a stale publication.
5. [Member 4 implementation](docs/5-member-4-implementation.md) for application behavior, tests, evaluation and limitations.
6. [Member 4 AI-use record](docs/8-member-4-ai-use.md) for the development-assistance record and the distinction between tool assistance, Member 4 responsibility and team decisions.
