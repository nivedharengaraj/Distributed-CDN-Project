# Local three-VM test results

This run tested Distributed CDN commit `172099d0dc761be361a71cbf1ae832459` on 30 November 2026. This was the GitHub `main` commit that merged the image cache. The live catalog passed the three-node checks for shared state, synchronization and consistency, consensus, peer readiness, and event logging. The cache component passed a separate real-HTTP test. The browser-to-image path remained incomplete at this commit.

## Test environment

The three VirtualBox guests ran on one Windows laptop at home. Their peer traffic used a private VirtualBox host-only network on that laptop. Adapter 1 used NAT for outbound Internet access, including Git fetches. Adapter 2 was `enp0s8` on `192.168.56.0/24`. The Windows host-only address was `192.168.56.1`.

| VirtualBox guest | CDN node | Host-only IPv4 | Edge HTTP | Raft |
| --- | --- | --- | --- | --- |
| `cdn-dev` | `edge-a` | `192.168.56.102/24` | `192.168.56.102:8000` | `192.168.56.102:4321` |
| `cdn-edge-b` | `edge-b` | `192.168.56.101/24` | `192.168.56.101:8000` | `192.168.56.101:4321` |
| `cdn-edge-c` | `edge-c` | `192.168.56.103/24` | `192.168.56.103:8000` | `192.168.56.103:4321` |

Each guest used Ubuntu 22.04.5 Server, Python 3.10.12 in `~/distributed-cdn/.venv`, and one Uvicorn worker with one Raft participant. The shared local configuration used the listed host-only addresses and `http://192.168.56.102:9000` as the origin URL. Each process selected its node through `NODE_ID`. The temporary origin was started only for test 13. For guest cloning, networking, and the cluster JSON, see the [earlier three-VM rehearsal](4-three-vm-catalog-rehearsal.md).

The commands below reproduce the recorded checks. The PowerShell examples reuse variables and helpers in one Windows tab throughout. Keep the foreground server sessions open and use separate Ubuntu SSH sessions for commands that need a shell prompt. The reported image ID was `vm-check-32dc4d5d1cef`. A repeat run can use a fresh ID. Catalog revision expectations assume the run starts with an empty catalog.

## 1. VM and checkout preflight

**Purpose.** Confirm guest identity, checkout state, Python, and port availability before switching commits or starting services.

**Expected.** The three host-only addresses match the environment table. Each checkout is clean, has its virtual environment and cluster configuration, and has no existing edge process or listener on ports 8000, 4321, or 9000.

**Steps.** From three Windows PowerShell tabs, open one SSH session per VM using the corresponding command.

```powershell
ssh oleks@192.168.56.102
ssh oleks@192.168.56.101
ssh oleks@192.168.56.103
```

Run on each Ubuntu guest.

```bash
cd ~/distributed-cdn
ip -br -4 addr show dev enp0s8
pwd
git status --short --branch
git log -1 --format='%H %s'
.venv/bin/python --version
test -f infra/cluster.local.json && printf 'Local cluster config exists\n'
pgrep -af '[u]vicorn|[e]dge\.main|[r]un_edge\.sh' || true
ss -ltnp '( sport = :8000 or sport = :4321 or sport = :9000 )'
```

**Result — pass.** All three interfaces were up with their expected addresses. The guests had clean checkouts on `feature/raft-development` at `4c42278b7fcf0b7683d010301111f88fc9c7637c`, Python 3.10.12, and local cluster configuration files. No matching processes or listeners appeared.

## 2. Sync to the tested commit and run the Ubuntu suite

**Purpose.** Verify that all guests run identical code and that the automated suite passes on the project’s Ubuntu and Python baseline.

**Expected.** All guests check out the pinned SHA, satisfy the dependency pins, and pass all 40 tests.

**Steps.** Run on each Ubuntu guest.

```bash
(
  set -e
  cd ~/distributed-cdn
  test -z "$(git status --porcelain)"
  target=172099d0dc761be361a71cbf1ae165c1ea832459
  git fetch origin main
  test "$(git rev-parse FETCH_HEAD)" = "$target"
  git switch --detach "$target"
  git log -1 --format='%H %s'
  .venv/bin/python --version
  .venv/bin/python -m pip install --no-input -r requirements.txt
  .venv/bin/python -m pytest -q
)
```

**Result — pass.** All guests checked out the full SHA and already satisfied the project’s pins. The warning on each guest was the Starlette TestClient deprecation for using `httpx`.

| Node | Ubuntu pytest result |
| --- | --- |
| `edge-a` | `40 passed, 1 warning in 3.39s` |
| `edge-b` | `40 passed, 1 warning in 3.79s` |
| `edge-c` | `40 passed, 1 warning in 3.73s` |

## 3. Cluster startup and leader election

**Purpose.** Start one participant on each VM and verify agreement on a single Raft leader.

**Expected.** Each HTTP server starts on its own host-only IP. All three agree on one leader at revision 0, with two followers. The leader logs its Raft role changes.

**Steps.** Set the matching variables in each VM’s foreground server tab.

| Ubuntu session | Command |
| --- | --- |
| `edge-a` | `export NODE_ID=edge-a EDGE_IP=192.168.56.102` |
| `edge-b` | `export NODE_ID=edge-b EDGE_IP=192.168.56.101` |
| `edge-c` | `export NODE_ID=edge-c EDGE_IP=192.168.56.103` |

Run the following in each of those tabs. The same launch command is used to restart a node later, with a new log file.

```bash
(
  set -e
  set -o pipefail
  cd ~/distributed-cdn
  log_file=$(mktemp "/tmp/cdn-${NODE_ID}-172099d.XXXXXX")
  printf 'Log file: %s\n' "$log_file"
  .venv/bin/python -u -c '
import logging
import os
import uvicorn

logging.basicConfig(level=logging.INFO)
uvicorn.run("edge.main:app", host=os.environ["EDGE_IP"], port=8000, workers=1)
' 2>&1 | tee "$log_file"
)
```

Use a Windows PowerShell tab without SSH for status and publication commands.

```powershell
$edges = [ordered]@{
    'edge-a' = 'http://192.168.56.102:8000'
    'edge-b' = 'http://192.168.56.101:8000'
    'edge-c' = 'http://192.168.56.103:8000'
}
function Get-EdgeStatus($Nodes) {
    foreach ($node in $Nodes) {
        Invoke-RestMethod "$($edges[$node])/admin/status" -TimeoutSec 5 -ErrorAction Stop
    }
}
Get-EdgeStatus $edges.Keys | ForEach-Object { $_ | ConvertTo-Json -Compress }
```

**Result — pass.** All three servers started. `edge-a` logged follower → candidate → leader. Both followers reported `edge-a` as leader, and all three reported revision 0.

## 4. Directed peer HTTP and readiness

**Purpose.** Show that each guest can send IP-based application messages to both other guests and that each edge exposes its readiness to its peers.

**Expected.** Six directed HTTP requests return `200`, the target’s node ID, `ready: true`, and revision 0. Each receiving server logs both peer IPs.

**Steps.** Run in a second Ubuntu SSH session to each guest.

```bash
local_ip=$(ip -4 -o addr show dev enp0s8 | awk '{split($4,a,"/"); print a[1]}')
for peer in 192.168.56.102 192.168.56.101 192.168.56.103; do
  [ "$peer" = "$local_ip" ] && continue
  printf '%s -> %s\n' "$local_ip" "$peer"
  curl -sS --noproxy '*' --interface enp0s8 --max-time 5 \
    -w '\nHTTP %{http_code}\n' "http://$peer:8000/internal/status"
done
```

**Result — pass.** A → B/C, B → A/C, and C → A/B each returned `200` with the correct node ID, readiness, and revision. Uvicorn logged both incoming peer addresses on each node.

## 5. Publish a new catalog entry

**Purpose.** Verify that Raft replicates new shared state from the leader to all three local catalogs.

**Expected.** Publishing version 1 with `expected_version: null` returns HTTP `200` and revision 1. All three galleries eventually show that image and its versioned URL.

**Steps.** In Windows PowerShell, discover the leader and prepare the metadata. The test used placeholder checksums and origin keys because image bytes were outside this catalog test.

```powershell
$leader = Get-EdgeStatus $edges.Keys | Where-Object { $_.role -eq 'leader' }
$publishUrl = "$($edges[$leader.node_id])/admin/publish"
$imageId = 'vm-check-32dc4d5d1cef'
function New-Publication($Version, $ExpectedVersion, $Title, $Digest) {
    @{
        id               = $imageId
        title            = $Title
        version          = $Version
        expected_version = $ExpectedVersion
        content_type     = 'image/jpeg'
        size_bytes       = 100
        sha256           = $Digest
        origin_key       = "$imageId/v$Version-$Digest.jpg"
    } | ConvertTo-Json -Compress
}
function Show-Catalogs($Nodes) {
    foreach ($node in $Nodes) {
        Invoke-RestMethod "$($edges[$node])/api/gallery" -TimeoutSec 5 -ErrorAction Stop |
            ConvertTo-Json -Depth 5 -Compress
    }
}
$title = 'Three-VM publication check'
$v1 = New-Publication 1 $null $title ('a' * 64)
$response = Invoke-WebRequest -UseBasicParsing $publishUrl -Method Post `
    -ContentType 'application/json' -Body $v1 -TimeoutSec 10
$response.StatusCode
$response.Content
Show-Catalogs $edges.Keys
Start-Sleep -Seconds 1
Show-Catalogs $edges.Keys
```

**Result — pass.** `edge-a` returned `200` with version 1 and revision 1. Both followers were still at revision 0 on the first poll. On the next poll all three showed `/media/vm-check-32dc4d5d1cef/v1` at revision 1.

## 6. Replace the catalog entry

**Purpose.** Verify that a valid replacement advances the image version and catalog revision together on every replica.

**Expected.** Publishing version 2 with `expected_version: 1` returns `200`. All three galleries eventually show the version-2 URL at revision 2.

**Steps.** Continue in the same Windows PowerShell tab.

```powershell
$v2 = New-Publication 2 1 $title ('b' * 64)
$response = Invoke-WebRequest -UseBasicParsing $publishUrl -Method Post `
    -ContentType 'application/json' -Body $v2 -TimeoutSec 10
$response.StatusCode
$response.Content
Show-Catalogs $edges.Keys
Start-Sleep -Seconds 1
Show-Catalogs $edges.Keys
```

**Result — pass.** The response was `200` with version 2, revision 2. The first poll showed both followers at version 1, revision 1. On the next poll all three showed `/media/vm-check-32dc4d5d1cef/v2` at revision 2.

## 7. Replay a stale replacement

**Purpose.** Verify that the expected-version check rejects a stale command and preserves the applied catalog.

**Expected.** Replaying the version-2 request returns `409`. All replicas remain at version 2, revision 2 and log the rejection.

**Steps.** In Windows PowerShell, resend the same request and read the galleries.

```powershell
try {
    Invoke-WebRequest -UseBasicParsing $publishUrl -Method Post `
        -ContentType 'application/json' -Body $v2 -TimeoutSec 10 -ErrorAction Stop
} catch {
    "HTTP $([int]$_.Exception.Response.StatusCode)"
    $_.ErrorDetails.Message
}
Show-Catalogs $edges.Keys
```

Check the foreground logs on each VM for the two applied events and the rejected version-2 event.

**Result — pass.** The response was `409` with `Expected version 2 and replacement version 3.` All three galleries stayed at version 2, revision 2. Each node logged the two applications and the rejection.

## 8. Send two concurrent replacements

**Purpose.** Verify that competing writes for the same next version produce only one successful catalog change.

**Expected.** Two version-3 requests with `expected_version: 2` return one `200` and one `409`. All three galleries converge on the winner’s title at version 3, revision 3. Each node logs one application and one rejection.

**Steps.** Confirm all galleries are at revision 2. In Windows PowerShell, start both HTTP requests before awaiting either response.

```powershell
Show-Catalogs $edges.Keys
$leader = Get-EdgeStatus $edges.Keys | Where-Object { $_.role -eq 'leader' }
$publishUrl = "$($edges[$leader.node_id])/admin/publish"
$v3a = New-Publication 3 2 'Concurrent replacement A' ('c' * 64)
$v3b = New-Publication 3 2 'Concurrent replacement B' ('d' * 64)
Add-Type -AssemblyName System.Net.Http
$client = [System.Net.Http.HttpClient]::new()
$client.Timeout = [TimeSpan]::FromSeconds(10)
try {
    $pending = @(foreach ($body in $v3a, $v3b) {
        $content = [System.Net.Http.StringContent]::new(
            $body, [System.Text.Encoding]::UTF8, 'application/json'
        )
        [pscustomobject]@{
            title = ($body | ConvertFrom-Json).title
            task  = $client.PostAsync($publishUrl, $content)
        }
    })
    foreach ($request in $pending) {
        $response = $request.task.GetAwaiter().GetResult()
        "$($request.title) HTTP $([int]$response.StatusCode)"
        $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    }
} finally {
    $client.Dispose()
}
Show-Catalogs $edges.Keys
```

Repeat the catalog read until all three match, then inspect the version-3 lines in the foreground logs.

**Result — pass.** A returned `200`. B returned `409` with `Expected version 3 and replacement version 4.` All three replicas showed `Concurrent replacement A` at version 3, revision 3, and logged both outcomes.

## 9. Live HTTP contract

**Purpose.** Check media version handling, request validation, and publication routing on the running VM endpoints.

**Expected.** Old version 2 returns `404` on each edge. Current version 3 returns `503` at this commit because the byte resolver is unwired. The page and peer-media route return `501`. A malformed publication returns `422`. A schema-valid request sent to a follower returns `503` with `publication_unavailable`. All revisions stay at 3.

**Steps.** In Windows PowerShell, discover the leader and a follower. Replay proposal A from test 8 as a schema-valid stale request to the follower.

```powershell
function Show-Http($Url, $Method = 'Get', $Body = $null) {
    $request = @{ Uri = $Url; Method = $Method; TimeoutSec = 10 }
    if ($Method -eq 'Post') {
        $request.Body = $Body
        $request.ContentType = 'application/json'
    }
    try {
        $response = Invoke-WebRequest -UseBasicParsing @request -ErrorAction Stop
        "HTTP $([int]$response.StatusCode) $Url"
        $response.Content
    } catch {
        if (-not $_.Exception.Response) { throw }
        "HTTP $([int]$_.Exception.Response.StatusCode) $Url"
        $_.ErrorDetails.Message
    }
}
$status = @(Get-EdgeStatus $edges.Keys)
$leader = $status | Where-Object { $_.role -eq 'leader' }
$follower = $status | Where-Object { $_.role -eq 'follower' } | Select-Object -First 1
foreach ($url in $edges.Values) {
    Show-Http "$url/media/$imageId/v2"
    Show-Http "$url/media/$imageId/v3"
}
$leaderUrl = $edges[$leader.node_id]
Show-Http "$leaderUrl/"
Show-Http "$leaderUrl/internal/media/$imageId/v3"
Show-Http "$leaderUrl/admin/publish" Post '{}'
Show-Http "$($edges[$follower.node_id])/admin/publish" Post $v3a
Get-EdgeStatus $edges.Keys | ForEach-Object { $_ | ConvertTo-Json -Compress }
```

**Result — pass.** All responses matched expectations. The current media route returned `Image bytes unavailable`. The malformed request listed missing fields, and `edge-b` returned `publication_unavailable`. All three stayed at revision 3. The `501` and media `503` responses record incomplete gallery functionality.

## 10. Leader failover with a two-node quorum

**Purpose.** Verify that the surviving majority can elect a leader and commit a write after the current leader process stops.

**Expected.** After `edge-a` stops, the two survivors retain revision 3, agree on a new leader, and accept version 4. Both survivors converge on version 4, revision 4.

**Steps.** In Windows PowerShell, confirm `edge-a` is the leader at revision 3.

```powershell
Get-EdgeStatus 'edge-a' | ConvertTo-Json -Compress
```

Press **Ctrl+C** in the `edge-a` foreground server tab and wait for the Ubuntu shell prompt. Keep `edge-b` and `edge-c` running. In Windows PowerShell, poll until the survivors agree on one leader, then send version 4.

```powershell
$survivors = 'edge-b', 'edge-c'
$status = @(Get-EdgeStatus $survivors)
$status | ForEach-Object { $_ | ConvertTo-Json -Compress }
```

```powershell
$leader = $status | Where-Object { $_.role -eq 'leader' }
$v4 = New-Publication 4 3 'Published after leader failover' ('e' * 64)
Show-Http "$($edges[$leader.node_id])/admin/publish" Post $v4
Show-Catalogs $survivors
```

Repeat the gallery read until both show version 4, revision 4. Check their role-change and application logs.

**Result — pass.** `edge-b` became leader, and `edge-c` reported `edge-b` as leader. The version-4 request to `edge-b` returned `200`. Both survivors showed version 4, revision 4 and logged the application.

## 11. Restart the former leader and verify catch-up

**Purpose.** Verify that the restarted process learns the catalog state that the surviving peers committed while it was offline.

**Expected.** `edge-a` becomes ready and reaches version 4, revision 4 without another publication. All three report one agreed leader.

**Steps.** Restart `edge-a` with the Uvicorn command in test 3 using the same IP and node ID and a new log file. Keep both surviving peers running. After startup, poll readiness, leadership, and gallery state in Windows PowerShell.

```powershell
foreach ($url in $edges.Values) {
    Invoke-RestMethod "$url/internal/status" -TimeoutSec 5 | ConvertTo-Json -Compress
    Invoke-RestMethod "$url/admin/status" -TimeoutSec 5 | ConvertTo-Json -Compress
    Invoke-RestMethod "$url/api/gallery" -TimeoutSec 5 | ConvertTo-Json -Depth 5 -Compress
}
```

**Result — pass.** On the first poll, all three were ready and showed `Published after leader failover` at version 4, revision 4. `edge-a` returned as a follower, with `edge-b` still leader. The observed recovery used live peers that retained the catalog in memory.

## 12. Reject writes without quorum and restore the cluster

**Purpose.** Verify that the lone active node steps down and refuses writes without a majority, while its local gallery remains readable.

**Expected.** With both followers paused, `edge-b` reports no leader and `ready: false`. Version 5 returns `503 publication_unavailable`, and the local catalog stays at version 4, revision 4. After resuming the followers, all three agree on one leader at revision 4.

**Steps.** In separate Ubuntu SSH sessions, pause the two follower processes. The PIDs below are from this run. Use the current Uvicorn PIDs from the foreground startup logs on a repeat run.

```bash
# edge-a
kill -STOP 1281 && ps -p 1281 -o pid,stat,args

# edge-c
kill -STOP 1179 && ps -p 1179 -o pid,stat,args
```

In Windows PowerShell, poll the lone node until it reports loss of leadership and readiness, then send the version-5 proposal.

```powershell
Get-EdgeStatus 'edge-b' | ConvertTo-Json -Compress
Invoke-RestMethod "$($edges['edge-b'])/internal/status" -TimeoutSec 5 |
    ConvertTo-Json -Compress
```

```powershell
$v5 = New-Publication 5 4 'No-quorum publication check' ('f' * 64)
Show-Http "$($edges['edge-b'])/admin/publish" Post $v5
Show-Catalogs 'edge-b'
```

Resume both processes in their respective Ubuntu SSH sessions even if the check fails.

```bash
# edge-a
kill -CONT 1281

# edge-c
kill -CONT 1179
```

Check cluster status again from Windows PowerShell.

```powershell
Get-EdgeStatus $edges.Keys | ForEach-Object { $_ | ConvertTo-Json -Compress }
```

**Result — pass.** Both paused processes reported `Tl+`. `edge-b` logged its transition from leader to follower, reported a null leader and `ready: false`, and returned `503` with `publication_unavailable`. Its gallery still showed version 4, revision 4. After resuming, all three agreed on `edge-a` as leader at revision 4.

## 13. Real HTTP origin, disk cache, and checksum verification

**Purpose.** Exercise `ImageCache` over real VM-to-VM HTTP using `prototype.png`, then verify the disk hit and rejection of bytes that fail the expected SHA-256 check.

**Expected.** The cold read tries both peer endpoints, then downloads the valid origin object. The warm read uses disk and issues no HTTP request. A separate lookup with an incorrect expected hash returns a miss and leaves no cache entry.

**Steps.** With the edge servers still running, use a second Ubuntu SSH session on `edge-a` to serve a temporary origin on port 9000.

```bash
cd ~/distributed-cdn
.venv/bin/python -u - <<'PY'
from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

data = Path("prototype.png").read_bytes()
digest = sha256(data).hexdigest()

with TemporaryDirectory(prefix="cdn-origin-test-") as root:
    key = f"cache-smoke/v1-{digest}.png"
    target = Path(root) / "objects" / key
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    handler = partial(SimpleHTTPRequestHandler, directory=root)
    with ThreadingHTTPServer(("192.168.56.102", 9000), handler) as server:
        print(f"Origin ready at http://192.168.56.102:9000/objects/{key}")
        print(f"Expected size={len(data)} SHA-256={digest}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
PY
```

After the origin is ready, use a second Ubuntu SSH session on `edge-b` to call the cache component directly.

```bash
cd ~/distributed-cdn
NODE_ID=edge-b .venv/bin/python -u - <<'PY'
from dataclasses import replace
from hashlib import sha256
import logging
from pathlib import Path
from tempfile import TemporaryDirectory

from edge.cache import ImageCache
from edge.config import load_config
from edge.models import ImageRecord

logging.basicConfig(level=logging.INFO)
data = Path("prototype.png").read_bytes()
digest = sha256(data).hexdigest()
config = load_config()
assert config.cluster.origin_base_url.rstrip("/") == "http://192.168.56.102:9000"

record = ImageRecord(
    id="cache-smoke",
    title="Cache component smoke test",
    version=1,
    content_type="image/png",
    size_bytes=len(data),
    sha256=digest,
    origin_key=f"cache-smoke/v1-{digest}.png",
)

with TemporaryDirectory(prefix="cdn-cache-test-") as root:
    cache = ImageCache.from_config(replace(config, cache_dir=Path(root)))
    try:
        for label, expected in (("Cold read", "origin"), ("Warm read", "local")):
            result = cache.resolve(record)
            assert result is not None, f"{label} returned a miss"
            cached = result.path.read_bytes()
            print(f"{label}: source={result.source} size={len(cached)} "
                  f"SHA-256={sha256(cached).hexdigest()}")
            assert result.source == expected
            assert cached == data

        bad = record.model_copy(update={"id": "cache-smoke-bad", "sha256": "0" * 64})
        assert cache.resolve(bad) is None
        assert cache.get_local_only(bad.id, bad.version) is None
        print("Wrong checksum: rejected, with no cache entry")
        print(f"Cache counters: {cache.stats}")
        assert cache.stats["origin_fetches"] == 1
        assert cache.stats["local_hits"] == 1
        assert cache.stats["verification_failures"] == 1
    finally:
        cache.close()
PY
```

Stop the temporary origin with **Ctrl+C** in its `edge-a` SSH tab.

**Result — pass at component level.** The cold read reported `origin` and the warm read reported `local`. Both yielded 61,813 bytes with SHA-256 `1b7b44d534d20fc3ed9abb30c6cb1f019220933d62013c5b82f96201956b3732`. The origin logged two HTTP `200` requests from `edge-b`, one for the cold read and one for the wrong-checksum case. The warm read generated no network requests, and the wrong-checksum case left no cache entry. Counters were `local_hits=1`, `origin_fetches=1`, `peer_fetches=0`, `verification_failures=1`, `source_errors=4`, and `misses=1`. The four source errors were the two peer endpoints returning `501` during each network attempt.

## Evidence and remaining scope

The observed checks cover the handout’s required distributed prototype behavior. The results include all six directed IP paths, readiness and logs on each node, replication of catalog state, expected-version consistency, and Raft consensus. Failover, catch-up from live peers, and write rejection without quorum provide additional fault-tolerance evidence. The live run used three VMs on one laptop. The automated suite and the [earlier rehearsal on `4c42278`](4-three-vm-catalog-rehearsal.md) are separate evidence.

The gallery page and peer media route were incomplete at this commit. End-to-end image staging and publication, browser rendering through Nginx, and public media delivery from origin, peer, and local cache with response headers and matching hashes remain pending. Full-cluster restart recovery, a separate-laptop run, and scaling and performance measurements were outside this run. See the [implementation agreements](2-implementation.md) and [Scope 1 scenarios](../scope1_scenarios.md).

The foreground log files for this run were `/tmp/cdn-edge-a-172099d.GoznMt`, `/tmp/cdn-edge-a-172099d-rejoin.PHtWuy`, `/tmp/cdn-edge-b-172099d.k83Ez0`, and `/tmp/cdn-edge-c-172099d.rJR1m4` on their respective guests.

**AI assistance.** Codex helped interpret the course handout, inspect the checkout, draft the test commands, review the outputs collected by the tester, and assemble this report. Retain the session prompts for the course AI-use report.
