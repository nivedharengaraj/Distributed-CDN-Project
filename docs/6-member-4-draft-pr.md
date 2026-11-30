# Draft PR: Member 4 application and evaluation

**Member 4: Ebube Onuorah**

Suggested title: **Add gallery, media integration, dashboard and HTTP evaluation**

Branch: `member-4-application`. This is a prepared PR description; no PR has been opened.

## Changes

Member 4 covers development of the application routes, frontend, dashboard, logging and metrics aggregation, automated application/integration tests and performance evaluation. Responsibility includes implementation, component-level technical decisions, integration and validation within the group's agreed architecture and requirements.

The gallery reads the local catalog and displays its versioned image URLs. Public media checks the exact catalog version before asking M2's cache for the bytes, while peer media serves only locally cached bytes. The default application uses `ImageCache.from_config(config)` and closes cache and catalog resources on shutdown, including failure paths.

The dashboard is accessed directly on an edge and reports node status, process metrics and partial coverage. Missing observations and unverified cache readiness are shown as unavailable. The evaluation CLI measures real full-body HTTP requests and saves observed cache sources and results in JSON.

No M1/M2/M3 implementation or dependency pins changed. The application keeps the original seven routes and adds three admin routes. [The implementation guide](5-member-4-implementation.md) contains contracts, commands and limitations.

## Review corrections

1. Read cached bodies before successful headers so expected file failures produce complete public 503 or peer 404 responses.
2. Reject HTML, empty and other invalid successful-looking image HTTP responses during evaluation.
3. Report unknown cache sources and explicit ratio denominators.
4. Retain HTTP measurements when optional metrics are malformed or missing.
5. Separate cache configuration from unverified operational readiness.
6. Validate the frontend harness against actual HTML and test missing required IDs.

Additional integration regressions check M2's factory, cache/catalog cleanup and doubles for the unfinished-cache baseline. A separate real HTTP test checks byte delivery with the actual cache.

## Validation

| Environment | Recorded result |
| --- | --- |
| Windows Python 3.10.22, main `172099d` plus Member 4 | **100 passed, 1 warning in 18.51s** |
| Ubuntu 22.04.5 VirtualBox, Python 3.10.12, same implementation/test bytes | **100 passed, 1 warning in 14.40s** |
| Ubuntu Node 22.23.5 standalone frontend checks | **10 passed**, no failures or skips |
| Ubuntu dependency, compilation and OpenAPI checks | Passed; no broken requirements; 10 application paths |

The warning is the existing Starlette/httpx TestClient deprecation. The standalone frontend checks overlap coverage from the Python wrapper. The results refer to the recorded test run; later documentation edits were not part of the tested archive. See the guide and current manifest for exact source identities and earlier baseline results.

Adapter/error tests use explicit doubles. The real delivery test uses actual HTTP, three Uvicorn processes, Raft, M2's unchanged cache and a test-only origin. It verifies origin/peer/local delivery, exact bytes and versions, failures, actual evaluator requests and dashboard observations. Three processes do not establish a three-VM deployment. The test-only origin and direct admin publication do not verify M1's publisher or Nginx.

## Source and review status

HEAD and local main remain `384744c0df1c977119d6c11b48e43ae92c87e9b6`. The inspected upstream is `18594a5efde2cd0fe902e3c8fee0b00d81b3a474`, five commits ahead. Its only change after tested `172099d` is a team test report. The original implementation patch was checked against that upstream using an isolated source archive; this was not a Git merge.

The contribution is recorded on the Member 4 branch for review against the inspected upstream. Recheck upstream before integration if it advances. Documentation-only corrections have separate hashes from the tested archive. The original Ubuntu snapshot, logs and source archives are preserved.

The component is ready for team review. Full deployment acceptance remains pending in [the integration checklist](7-member-4-integration-checklist.md). Image buffering, eventual catalog visibility, process-local metrics, unavailable origin attempt counts/cache readiness and the trusted-network assumption remain limitations.

The separate [AI-use record](8-member-4-ai-use.md) describes how AI supported the development process. Member 4 remains responsible for understanding and evaluating the component, while shared architecture and integration decisions remain with the project team.
