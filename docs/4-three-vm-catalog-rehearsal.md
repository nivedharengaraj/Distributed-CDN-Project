# Three VM catalog rehearsal

On 29 November 2026, three Ubuntu VMs on one Windows computer ran CDN commit `4c42278` over a VirtualBox host-only network. Each VM ran one FastAPI worker and one Raft participant. The rehearsal verified all six directed peer HTTP paths, leader election, metadata replication, rejection of conflicting publications, and per-node logs.

The run exercised the catalog over HTTP with test metadata. The origin URL was present in the cluster configuration, but the run did not stage an image or test byte delivery. The host-only addresses below belong to this rehearsal. The team's shared run uses its own network and addresses.

## 1. Clone the existing Ubuntu VM

The source was the existing Ubuntu 22.04.5 Server guest `cdn-dev`, which already had the CDN checkout and Python 3.10 virtual environment. The earlier Ubuntu verification of commit `4c42278` returned `10 passed, 1 warning in 3.68s` under Python 3.10.12. The warning concerned Starlette's use of `httpx` in its test client.

The source guest was powered off before cloning. The Ubuntu command for this step is:

~~~bash
sudo poweroff
~~~

In VirtualBox Manager, the source VM was cloned twice. The clone names were `cdn-edge-b` and `cdn-edge-c`. The setup used **Full Clone** and **Generate New MAC Addresses For All Network Adapters**. **Current Machine State** is the clone selection when the wizard asks which snapshots to include. A full clone copies the guest environment, so each edge can start from the same software setup. Different MAC addresses let all three guests operate on the shared network. [VirtualBox cloning guide](https://docs.oracle.com/en/virtualization/virtualbox/7.2/user/working-with-vms.html)

## 2. Attach and configure host-only networking

In VirtualBox Network Manager, the host-only adapter was **VirtualBox Host-Only Ethernet Adapter**. The Windows side used `192.168.56.1/24`. The VirtualBox DHCP server for that network was enabled with a lease range of `192.168.56.101` to `192.168.56.254`.

Each VM kept **Adapter 1** in NAT mode for outbound access. **Adapter 2** used **Host-Only Adapter** and selected the same named host-only adapter. The second adapter provided a shared subnet for direct guest-to-guest communication. [VirtualBox networking guide](https://docs.oracle.com/en/virtualization/virtualbox/7.2/user/networkingdetails.html)

The first two checks were run inside each Ubuntu guest:

~~~bash
ip -br -4 addr
ip -br link
~~~

The first command showed only loopback and the NAT IPv4 address `10.0.2.15`. The second confirmed that Ubuntu detected the second interface, `enp0s8`, with a unique MAC address on each guest. It was still `DOWN` and had no IPv4 address.

The following file was opened in each Ubuntu console:

~~~bash
sudo nano /etc/netplan/99-cdn-hostonly.yaml
~~~

The second adapter used this Netplan configuration:

~~~yaml
network:
  version: 2
  ethernets:
    enp0s8:
      dhcp4: true
      dhcp-identifier: mac
      dhcp4-overrides:
        use-routes: false
~~~

The configuration requests a DHCP address for `enp0s8` and uses its MAC address as the client identifier. It leaves the default internet route on NAT. The file was saved in Nano with **Ctrl+O**, **Enter**, and **Ctrl+X**. [Netplan configuration reference](https://netplan.readthedocs.io/en/stable/netplan-yaml/)

The permissions were restricted, the configuration was applied, and the resulting IPv4 address was checked:

~~~bash
sudo chmod 600 /etc/netplan/99-cdn-hostonly.yaml
sudo netplan apply
ip -br -4 addr show dev enp0s8
~~~

Netplan printed `WARNING:root:Cannot call Open vSwitch: ovsdb-server.service is not running.`. The host-only interface still came up and received an address on every VM.

| VirtualBox VM | CDN node ID | Adapter 2 MAC | Observed host-only IPv4 |
| --- | --- | --- | --- |
| `cdn-dev` | `edge-a` | `08:00:27:7e:6e:b2` | `192.168.56.102/24` |
| `cdn-edge-b` | `edge-b` | `08:00:27:14:75:b9` | `192.168.56.101/24` |
| `cdn-edge-c` | `edge-c` | `08:00:27:df:99:db` | `192.168.56.103/24` |

The VirtualBox window titles distinguished the three guests because their Ubuntu prompts still used the same hostname.

## 3. Check basic reachability between all three guests

Two ICMP pings were sent in each direction between every pair of guests. `-I enp0s8` explicitly selected the host-only interface, and `-c 2` limited each check to two packets.

~~~bash
# cdn-dev / edge-a
ping -I enp0s8 -c 2 192.168.56.101
ping -I enp0s8 -c 2 192.168.56.103

# cdn-edge-b / edge-b
ping -I enp0s8 -c 2 192.168.56.102
ping -I enp0s8 -c 2 192.168.56.103

# cdn-edge-c / edge-c
ping -I enp0s8 -c 2 192.168.56.102
ping -I enp0s8 -c 2 192.168.56.101
~~~

All six corrected checks reported `2 packets transmitted, 2 received, 0% packet loss`. On `cdn-edge-c`, an initial entry of `ping -I enp0s8 -c 192.168.56.102` returned `invalid argument` because the packet count was missing. The corrected command succeeded.

## 4. Connect over SSH and prepare the cluster configuration

SSH connections were opened in separate Windows PowerShell tabs using the host-only addresses. This allowed the Windows host to operate each guest independently and left the VirtualBox console available for local troubleshooting.

~~~powershell
# One command per PowerShell tab
ssh oleks@192.168.56.102
ssh oleks@192.168.56.101
ssh oleks@192.168.56.103
~~~

Inside each SSH session, the checkout and commit were checked before opening the local configuration:

~~~bash
cd ~/distributed-cdn
git rev-parse --short HEAD
nano infra/cluster.local.json
~~~

All three checkouts reported `4c42278`. The same JSON was used on all three VMs so each participant had the same view of the cluster. HTTP used port `8000` and Raft used port `4321`. The origin URL satisfied the configuration schema for this metadata test.

~~~json
{
  "nodes": {
    "edge-a": {"http_url": "http://192.168.56.102:8000", "raft_address": "192.168.56.102:4321"},
    "edge-b": {"http_url": "http://192.168.56.101:8000", "raft_address": "192.168.56.101:4321"},
    "edge-c": {"http_url": "http://192.168.56.103:8000", "raft_address": "192.168.56.103:4321"}
  },
  "origin_base_url": "http://192.168.56.102:9000"
}
~~~

## 5. Start the edge servers and identify the Raft leader

One server was started in the foreground in each guest. `NODE_ID` selected its entry in the shared configuration. The explicit listener address bound HTTP to that VM's host-only interface. Python's logging configuration exposed the catalog's `INFO` events alongside the Uvicorn request logs.

~~~bash
# cdn-dev / edge-a
NODE_ID=edge-a .venv/bin/python -c 'import logging, uvicorn; logging.basicConfig(level=logging.INFO); uvicorn.run("edge.main:app", host="192.168.56.102", port=8000, workers=1)'

# cdn-edge-b / edge-b
NODE_ID=edge-b .venv/bin/python -c 'import logging, uvicorn; logging.basicConfig(level=logging.INFO); uvicorn.run("edge.main:app", host="192.168.56.101", port=8000, workers=1)'

# cdn-edge-c / edge-c
NODE_ID=edge-c .venv/bin/python -c 'import logging, uvicorn; logging.basicConfig(level=logging.INFO); uvicorn.run("edge.main:app", host="192.168.56.103", port=8000, workers=1)'
~~~

The three server sessions remained open. From a separate Windows PowerShell tab, the status of each independent edge was queried:

~~~powershell
foreach ($ip in '192.168.56.102', '192.168.56.101', '192.168.56.103') {
    Invoke-RestMethod "http://$($ip):8000/admin/status"
}
~~~

| Node | Revision | Raft role | Reported leader |
| --- | --- | --- | --- |
| `edge-a` | 0 | follower | `edge-b` |
| `edge-b` | 0 | leader | `edge-b` |
| `edge-c` | 0 | follower | `edge-b` |

The `edge-b` log showed it moving from follower to candidate to leader. The initial revision of `0` represented an empty catalog.

## 6. Check application readiness across all six peer paths

The following block was run in a second SSH session to **each** VM. It reads the local host-only IP, skips the local edge, and requests real HTTP status responses from both peers. The five-second timeout bounds each request.

~~~bash
local_ip=$(ip -4 -o addr show dev enp0s8 | awk '{split($4,a,"/"); print a[1]}')
for peer in 192.168.56.102 192.168.56.101 192.168.56.103; do
  [ "$peer" = "$local_ip" ] && continue
  printf '%s -> %s: ' "$local_ip" "$peer"
  curl -fsS --max-time 5 "http://$peer:8000/internal/status"
  printf '\n'
done
~~~

All six requests returned HTTP `200`. Each response identified the intended peer, reported `ready: true`, and showed revision `0`. The receiving Uvicorn logs showed both peer source IPs on each edge.

| Source | First successful request | Second successful request |
| --- | --- | --- |
| `edge-a` | `edge-b` at `192.168.56.101` | `edge-c` at `192.168.56.103` |
| `edge-b` | `edge-a` at `192.168.56.102` | `edge-c` at `192.168.56.103` |
| `edge-c` | `edge-a` at `192.168.56.102` | `edge-b` at `192.168.56.101` |

## 7. Publish version 1 and check all replicas

The publication commands ran from Windows PowerShell. The first status request confirmed that `edge-b` was still leader. The create request used `expected_version = $null`, the required JSON `null` for a new image. Its checksum and origin key were test metadata.

~~~powershell
$leader = 'http://192.168.56.101:8000'
Invoke-RestMethod "$leader/admin/status"

$payload = @{
    id               = 'forest-rehearsal'
    title            = 'Forest rehearsal'
    version          = 1
    expected_version = $null
    content_type     = 'image/jpeg'
    size_bytes       = 100
    sha256           = 'a' * 64
    origin_key       = "forest-rehearsal/v1-$('a' * 64).jpg"
}

Invoke-RestMethod "$leader/admin/publish" -Method Post -ContentType 'application/json' -Body ($payload | ConvertTo-Json)
~~~

The first POST returned HTTP `200` and advanced the leader's revision to `1`. The status-and-publish block was then run again with the same version 1 payload. It returned HTTP `409 Conflict` with the message `Expected version 1 and replacement version 2.` because the image already existed. Both outcomes appeared in the leader's log.

The following helper queried the actual gallery state on each edge rather than relying on the leader's response alone.

~~~powershell
function Show-Catalogs {
    foreach ($ip in '192.168.56.102', '192.168.56.101', '192.168.56.103') {
        Invoke-RestMethod "http://$($ip):8000/api/gallery" | ConvertTo-Json -Depth 5
    }
}

Show-Catalogs
~~~

All three responses showed `forest-rehearsal` at version `1`, catalog revision `1`, and URL `/media/forest-rehearsal/v1`.

## 8. Publish version 2 and observe follower catch-up

The existing payload was changed to propose version 2 while expecting version 1. A different test checksum and origin key represented different bytes for the new version.

~~~powershell
$payload.version = 2
$payload.expected_version = 1
$payload.sha256 = 'b' * 64
$payload.origin_key = "forest-rehearsal/v2-$('b' * 64).jpg"

Invoke-RestMethod "$leader/admin/publish" -Method Post -ContentType 'application/json' -Body ($payload | ConvertTo-Json)

Show-Catalogs
~~~

The leader returned HTTP `200` for `forest-rehearsal` at version `2`, revision `2`. The immediate gallery reads showed `edge-b` at version and revision `2`, and both followers still at `1`. The gallery reads each edge's local applied snapshot, so the leader's applied response and a follower's read can reflect different revisions briefly.

## 9. Replay the stale replacement and verify the final state

The same version 2 payload was sent again with `expected_version = 1`. The exception handler printed the HTTP code explicitly, then the galleries were checked again.

~~~powershell
try {
    Invoke-RestMethod "$leader/admin/publish" -Method Post -ContentType 'application/json' -Body ($payload | ConvertTo-Json) -ErrorAction Stop
} catch {
    "HTTP $([int]$_.Exception.Response.StatusCode)"
    $_.ErrorDetails.Message
}

Show-Catalogs
~~~

The replay returned:

~~~text
HTTP 409
{"detail":"Expected version 2 and replacement version 3."}
~~~

The follow-up gallery reads confirmed that **all three edges** now held version `2`, revision `2`, with URL `/media/forest-rehearsal/v2`. The stale request did not advance the revision. The message describes what a later valid replacement would require. The rehearsal ended at version 2.

For each of `edge-a`, `edge-b`, and `edge-c`, the server log showed these events:

~~~text
applied publication forest-rehearsal v1 at revision 1
rejected publication forest-rehearsal v1: Expected version 1 and replacement version 2.
applied publication forest-rehearsal v2 at revision 2
rejected publication forest-rehearsal v2: Expected version 2 and replacement version 3.
~~~

The three logs, the six readiness responses, the leader status output, and the final matching gallery responses establish the result of this rehearsal. The test captured both temporary follower lag and eventual convergence on the same accepted catalog state. The [implementation agreements](2-implementation.md) describe those publication and read semantics.
