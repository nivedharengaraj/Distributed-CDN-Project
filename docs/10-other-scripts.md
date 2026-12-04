# Running the edge and publishing scripts

Run all commands from the repository root, on Linux, a Linux VM or WSL.

## Before you start
1. Create the environment:
   ```bash
   python3.10 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```
2. Copy `infra/cluster.example.json` to `infra/cluster.local.json` and set real addresses. All three entries are required.
3. Start the origin server (see its instructions).

## 1. Start the edges: `run_edge.sh`
On each edge machine, with its own ID:

```bash
bash scripts/run_edge.sh edge-a    # or edge-b, edge-c
```

- At least two edges must be running to publish.
- Logs: `runtime/<node-id>/logs/edge.log`
- Stop with Ctrl+C.
- Check the leader: `curl http://<edge-ip>:8000/admin/status`

## 2. Publish automatically: `setup_watcher.sh`
Run on the origin host:

```bash
bash scripts/setup_watcher.sh            # set up and start
bash scripts/setup_watcher.sh status
bash scripts/setup_watcher.sh restart    # after config or code changes
bash scripts/setup_watcher.sh stop
```

Put images (JPEG, PNG, GIF, WebP) directly in `photos/`. Log: `runtime/publisher/watch.log`. The watcher does not restart after a reboot.

## 3. Manual scan: `watch_publish.py`
```bash
.venv/bin/python scripts/watch_publish.py --once
```

No output usually means there is nothing new to publish.

For an unknown outcome, check the gallery first, then:

```bash
.venv/bin/python scripts/watch_publish.py --once --retry-unknown
```

## 4. Publish one file: `publish_image.py`
Run on the origin host:

```bash
.venv/bin/python scripts/publish_image.py "path/to/image.jpg" --id forest --title "Forest"
```

- `--title` is required only for a new image.
- Reusing an `--id` publishes a new version.
- Exit status: `0` published, `1` not published, `2` wrong arguments, `3` outcome unknown.

## 5. Measure delivery: `evaluate.py`
```bash
.venv/bin/python scripts/evaluate.py \
  --edge http://<edge-a-ip>:8000 \
  --edge http://<edge-b-ip>:8000 \
  --edge http://<edge-c-ip>:8000 \
  --requests 10 --output report.json
```

## After restarting all edges
The catalog is held in memory, so it is lost. Reset the watcher's record so images are published again:

```bash
bash scripts/setup_watcher.sh stop
rm -f runtime/publisher/state.json
bash scripts/setup_watcher.sh start
```

## Tests
```bash
.venv/bin/python -m pytest -q
```