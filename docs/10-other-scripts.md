# Running the origin server

The origin serves image files from `origin/objects/` over HTTP, read-only. Edges fetch from it when neither their own cache nor a peer has an image.

## Requirements
- Python 3.10 (the server uses only the standard library)
- Port `9000` free and reachable from all edge machines
- Run it on the same machine and checkout as the publisher or watcher

## Configure
In `infra/cluster.local.json`, set `origin_base_url` to an address the edges can reach:

```json
"origin_base_url": "http://<origin-host-ip>:9000"
```

Use `http://127.0.0.1:9000` only if everything runs on one machine. Use the same config on every machine.

## Start
From the repository root:

```bash
.venv/bin/python origin/origin_server.py
```

If the file is still in `scripts/`, use `scripts/origin_server.py`.

| Option | Default | Meaning |
| --- | --- | --- |
| `--host` | `0.0.0.0` | Listen address |
| `--port` | `9000` | Listen port (must match `origin_base_url`) |
| `--root` | `origin/` | Folder that contains `objects/` |

Keep the terminal open. Stop with **Ctrl+C**. Do not use Ctrl+Z: it suspends the server and requests time out.

## Verify
From another machine:

```bash
curl -v --noproxy '*' --max-time 5 http://<origin-host-ip>:9000/objects/test
```

A `404` is expected and means the origin is reachable.

## Troubleshooting
| Problem | Check |
| --- | --- |
| `Address already in use` | `ss -ltnp '( sport = :9000 )'` |
| Connection refused | Is the server running? Is the port correct? |
| Request times out | IP address, firewall (`sudo ufw status`), VM network mode, suspended server (`fg`) |