#!/usr/bin/env bash
# M1: set up and manage the background image watcher. Safe to run repeatedly.
# Usage: scripts/setup_watcher.sh [start|stop|restart|status]
# Existing folders, logs, images, config and publication state are kept.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
root="$(pwd -P)"
run_dir=runtime/publisher
pid_file="$run_dir/watch.pid"
log_file="$run_dir/watch.log"
config=infra/cluster.local.json
python=.venv/bin/python

say() { printf 'setup_watcher: %s\n' "$1"; }
die() {
    say "$1" >&2
    exit 1
}

# PIDs of long-running watchers belonging to this checkout, however they were started.
watcher_pids() {
    local proc args
    for proc in /proc/[0-9]*; do
        args="$(tr '\0' '\n' 2>/dev/null <"$proc/cmdline")" || continue
        grep -qE '(^|/)watch_publish\.py$' <<<"$args" || continue
        grep -qx -- '--once' <<<"$args" && continue
        [ "$(readlink "$proc/cwd" 2>/dev/null)" = "$root" ] || continue
        printf '%s\n' "${proc#/proc/}"
    done
}

ensure_dir() {
    if [ -e "$1" ] || [ -L "$1" ]; then
        [ -d "$1" ] || die "$1 exists but is not a folder; move or remove it"
    else
        mkdir -p "$1" || die "could not create $1"
        say "created $1/"
    fi
    [ -w "$1" ] || die "$1 is not writable; try: sudo chown -R \"\$USER\" $1"
}

ensure_file_slot() {
    [ ! -e "$1" ] || { [ -f "$1" ] && [ -w "$1" ]; } || die "$1 must be a writable file"
}

start() {
    local pids pid
    pids="$(watcher_pids)"
    if [ -n "$pids" ]; then
        say "already running (PID $(echo $pids)); use 'restart' to apply changes"
        [ "$(wc -l <<<"$pids")" -eq 1 ] || die "more than one watcher; use 'restart'"
        ensure_dir "$run_dir"
        echo "$pids" >"$pid_file"
        return
    fi

    [ -f scripts/watch_publish.py ] || die "missing scripts/watch_publish.py"
    [ -f scripts/publish_image.py ] || die "missing scripts/publish_image.py"
    [ -x "$python" ] || die "missing $python (see docs/1-team-setup-guide.md)"
    "$python" -c 'import httpx, pydantic' 2>/dev/null ||
        die "dependencies missing: $python -m pip install -r requirements.txt"
    [ -f "$config" ] || die "missing $config (copy infra/cluster.example.json and set real addresses)"

    for dir in runtime "$run_dir" photos origin origin/objects; do
        ensure_dir "$dir"
    done
    for file in "$pid_file" "$log_file" "$run_dir/state.json" "$run_dir/state.json.lock"; do
        ensure_file_slot "$file"
    done
    [ ! -e "$pid_file" ] || say "replacing stale $pid_file"

    # Append, so earlier log messages are kept.
    nohup "$python" -u scripts/watch_publish.py >>"$log_file" 2>&1 </dev/null &
    pid=$!
    echo "$pid" >"$pid_file"
    sleep 1
    if ! kill -0 "$pid" 2>/dev/null; then
        rm -f "$pid_file"
        tail -n 15 "$log_file" >&2
        die "watcher exited at startup; see $log_file"
    fi
    say "started (PID $pid); put images in photos/"
    say "follow the log with: tail -f $log_file"
}

stop() {
    local pids
    pids="$(watcher_pids)"
    if [ -z "$pids" ]; then
        say "not running"
    else
        kill $pids
        for _ in $(seq 50); do
            [ -n "$(watcher_pids)" ] || break
            sleep 0.2
        done
        [ -z "$(watcher_pids)" ] || die "watcher did not stop (PID $(echo $pids))"
        say "stopped (PID $(echo $pids))"
    fi
    rm -f "$pid_file"
}

status() {
    local pids
    pids="$(watcher_pids)"
    [ -n "$pids" ] || { say "not running"; return 1; }
    say "running (PID $(echo $pids))"
    [ ! -f "$log_file" ] || tail -n 5 "$log_file"
}

[ "$#" -le 1 ] || die "usage: scripts/setup_watcher.sh [start|stop|restart|status]"
case "${1:-start}" in
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    status) status ;;
    *) die "usage: scripts/setup_watcher.sh [start|stop|restart|status]" ;;
esac