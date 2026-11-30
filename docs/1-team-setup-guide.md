# Team setup guide

Use Python 3.10 and the same pinned dependencies on Windows and Linux, whether you develop on your workstation or in a local Linux VM. For the November 30 integration test and the demonstration, each participant brings their own laptop with a local Linux VM and joins the team's private hotspot. The three edge roles run on separate guests. M1 coordinates which machines serve the origin and Nginx, the reachable addresses, and who starts each service.

## 1. Prepare a checkout

Use your existing clone or clone the team repository:

```shell
git clone https://github.com/nivedharengaraj/Distributed-CDN-Project.git distributed-cdn
cd distributed-cdn
git status --short --branch
```

Start new feature work from current `main`, preserving any uncommitted changes before switching branches. Use Git to share commits between your workstation and the VM, and record `git rev-parse HEAD` before a shared test.

**Windows PowerShell** with Python 3.10 installed:

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

**Ubuntu or WSL** with Python 3.10 and `venv` installed:

```bash
python3.10 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
```

Create a separate `.venv` in each environment. The test suite checks route registration, catalog behavior and publication across three local Raft peers, while separate network checks verify the deployed cluster. The [implementation agreements](2-implementation.md) describe the shared Python and HTTP interfaces.

## 2. Prepare one local Linux VM

1. Install VirtualBox and create one guest. Ubuntu 22.04.5 Server amd64 matches the previous Linux baseline. Start with 2 vCPUs, 4 GB RAM, and a dynamically allocated disk of at least 25 GB. Other Linux guests are fine if they provide Python 3.10 and pass the same setup checks.
2. Use NAT for downloading packages during individual development. You can use the VM console or enable OpenSSH during installation. To reach SSH from Windows over NAT, forward TCP from host `127.0.0.1:2222` to guest port `22`, then run `ssh -p 2222 <ubuntu-user>@127.0.0.1` in PowerShell.
3. On Ubuntu, install the required system packages with `sudo apt update` and `sudo apt install -y git curl python3.10 python3.10-venv`. Clone the project inside the guest and run the Linux commands above. A PowerShell session after logging in via SSH runs commands inside the VM.
4. Use this one VM to verify your component. For a preliminary Raft test, run three processes with distinct loopback ports, node IDs, and state directories in the same VM. Additional local VMs are optional.

| Member | Area |
| --- | --- |
| M1 | Cluster configuration, startup, origin, and proxy in `edge/config.py`, `infra/`, and `scripts/` |
| M2 | Cache and image retrieval in `edge/cache.py` |
| M3 | Shared models and replicated catalog in `edge/models.py` and `edge/catalog.py` |
| Member 4: Ebube Onuorah | Development of application routes, gallery, dashboard, logging and metrics aggregation, application/integration tests and evaluation, including component integration and validation |

## 3. Configure the shared laptop test

Join the team hotspot and record the actual addresses for the session. Use a bridged VM adapter on the hotspot-connected interface if guests obtain reachable addresses. If Wi-Fi bridging fails and hotspot clients can reach each other, coordinate NAT port forwarding for each incoming service. Advertise the host's hotspot IP and forwarded port to other machines, and verify that Raft can use the chosen bind and advertised addresses before relying on this setup. The localhost-only SSH forwarding rule remains for development. If hotspot clients cannot reach each other, try a different team hotspot or another network approved for the test.

Use [cluster.example.json](../infra/cluster.example.json) for the schema and the ignored `infra/cluster.local.json` for actual addresses. Use `NODE_ID` to select `edge-a`, `edge-b`, or `edge-c`. Start one Uvicorn worker and one Raft participant per edge guest, with separate cache and Raft state. Keep machine-specific addresses and credentials out of Git.

| Port | Planned service |
| --- | --- |
| `8000` | Edge HTTP on each edge guest |
| `4321` | Raft on each edge guest |
| `9000` | Origin HTTP on the designated host |
| `8080` | Nginx browser entry point on the designated host |

## 4. Verify the actual test paths

1. Record one agreed commit and the node ID, HTTP URL, and Raft endpoint for each edge. Record the origin and proxy URLs and who owns each process.
2. From each edge guest, check HTTP connectivity to both peers. Use `/openapi.json` for a scaffold-only HTTP test. Use `/internal/status` once the real handler is available. Check Raft using its TCP listener and a real election and replication test.
3. From each edge guest, fetch a known staged object from the origin and compare its SHA-256 digest. Verify that Nginx can reach all three edge HTTP endpoints separately.
4. Publish through the current leader, confirm matching applied revisions and image versions on all three edges, and open the gallery through Nginx from the designated client on the hotspot. Record what worked and any blocked paths.

The [November 29 three-VM catalog rehearsal](4-three-vm-catalog-rehearsal.md) includes the host-only setup, exact commands, and observed results. Use the addresses assigned to your own guests for a new run.

The [November 25 university VM verification](3-vm-setup-verification.md) is a dated record of scaffold, internal TCP, and origin checks on the earlier testbed. It does not establish laptop-to-university API reachability or the new hotspot paths.
