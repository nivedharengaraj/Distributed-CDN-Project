#!/usr/bin/env bash
# M1: start one edge (one Uvicorn worker, one Raft participant).
# Usage: scripts/run_edge.sh edge-a|edge-b|edge-c
# Optional: CLUSTER_CONFIG_PATH, HTTP_BIND_HOST, HTTP_BIND_PORT, RAFT_BIND_ADDRESS
set -euo pipefail

die() {
    printf 'run_edge: %s\n' "$1" >&2
    exit 1
}

NODE_ID="${1:-${NODE_ID:-}}"
case "$NODE_ID" in
    edge-a | edge-b | edge-c) ;;
    *) die "usage: scripts/run_edge.sh edge-a|edge-b|edge-c" ;;
esac
export NODE_ID

# Runtime paths are relative, so always run from the repository root.
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export CLUSTER_CONFIG_PATH="${CLUSTER_CONFIG_PATH:-infra/cluster.local.json}"
[ -f "$CLUSTER_CONFIG_PATH" ] ||
    die "missing $CLUSTER_CONFIG_PATH (copy infra/cluster.example.json and set real addresses)"

python=.venv/bin/python
[ -x "$python" ] || die "missing $python (see docs/1-team-setup-guide.md)"

mkdir -p "runtime/$NODE_ID/cache" "runtime/$NODE_ID/raft" "runtime/$NODE_ID/logs"
log_file="runtime/$NODE_ID/logs/edge.log"

printf 'Starting %s with %s, logging to %s\n' "$NODE_ID" "$CLUSTER_CONFIG_PATH" "$log_file"
exec > >(tee -a "$log_file") 2>&1

# basicConfig makes the catalog and cache INFO events visible.
exec "$python" -u -c '
import logging
import uvicorn
from edge.config import load_config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
config = load_config()
uvicorn.run("edge.main:app", host=config.http_bind_host, port=config.http_bind_port, workers=1)
'