#!/usr/bin/env python3
"""M1: publish new or changed images found in a folder. Run on the origin host (Linux).

Runs until stopped; use --once for a manual scan. Any file name is accepted:
it becomes the title, and a safe image ID is derived from it.
"""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote

import httpx

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import publish_image as publisher  # noqa: E402

REPO_ROOT = SCRIPTS.parent
EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
logger = logging.getLogger("watch_publish")


def make_id(name: str, taken: set[str]) -> str:
    """Turn any file name into a safe image ID that no other file is using."""
    stem = Path(name).stem
    ascii_stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9._-]+", "-", ascii_stem.lower())
    slug = re.sub(r"-{2,}", "-", slug)[:100].strip("._-")
    suffix = hashlib.sha256(os.fsencode(name)).hexdigest()[:8]
    if not slug:
        return f"image-{suffix}"
    return f"{slug}-{suffix}" if slug in taken else slug


def make_title(name: str) -> str:
    stem = os.fsencode(Path(name).stem).decode("utf-8", "replace")
    return "".join(c for c in stem if c.isprintable()).strip() or "Untitled"


def load_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def save_state(path: Path, state: dict) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(temp, path)


def signature(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime_ns


def stable_files(inbox: Path, settle: float) -> list[Path]:
    """Image files that did not change during the settle period (finished copying)."""
    before = {
        path: signature(path)
        for path in sorted(inbox.iterdir())
        if path.is_file() and not path.name.startswith(".") and path.suffix.lower() in EXTENSIONS
    }
    if before:
        time.sleep(settle)
    return [path for path, seen in before.items() if seen and seen[0] and signature(path) == seen]


def already_live(args, client: httpx.Client, image_id: str, sha256: str) -> bool:
    """Whether the catalog's current version of this image has exactly these bytes."""
    cluster = publisher.ClusterConfig.model_validate_json(args.config.read_text(encoding="utf-8"))
    leader = publisher.find_leader(client, cluster)
    current = publisher.current_entry(client, leader, image_id)
    if current is None:
        return False
    response = client.get(f"{leader}/media/{quote(image_id, safe='')}/v{current['version']}")
    # If the current bytes cannot be read, do not guess that they differ.
    response.raise_for_status()
    return hashlib.sha256(response.content).hexdigest() == sha256


def publish_file(args, client: httpx.Client, path: Path, state: dict) -> bool:
    """Handle one file. Return False if it still needs attention."""
    name = path.name
    data = path.read_bytes()
    sha256 = hashlib.sha256(data).hexdigest()
    entry = state.get(name)
    if entry and entry["sha256"] == sha256:
        if entry["status"] in ("published", "rejected"):
            return entry["status"] == "published"
    image_id = entry["id"] if entry else make_id(name, {e["id"] for e in state.values()})

    def record(status: str) -> None:
        state[name] = {"id": image_id, "sha256": sha256, "status": status}
        save_state(args.state, state)

    try:
        publisher.detect_type(data)
    except publisher.PublishError as error:
        logger.error("Skipping %r until it changes: %s", name, error)
        record("rejected")
        return False

    # Covers a lost state file, manual publishes, and earlier unknown outcomes.
    if already_live(args, client, image_id, sha256):
        logger.info("%r is already published as %s", name, image_id)
        record("published")
        return True

    if entry and entry["sha256"] == sha256 and entry["status"] == "unknown" and not args.retry_unknown:
        logger.warning("%r has an unknown outcome; check the gallery, then use --once --retry-unknown", name)
        return False

    # Publish a private copy, so the bytes cannot change while being published.
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "image"
        copy.write_bytes(data)
        request = argparse.Namespace(file=copy, id=image_id, title=make_title(name),
                                     config=args.config, objects_dir=args.objects_dir)
        # Recorded first, so a crash mid-publish is not blindly retried.
        record("unknown")
        try:
            publisher.publish(request, client)
        except publisher.OutcomeUnknown as error:
            logger.error("Outcome unknown for %r: %s", name, error)
            return False
        except Exception:
            record("failed")
            raise
    record("published")
    logger.info("Published %r as %s", name, image_id)
    return True


def scan(args, client: httpx.Client) -> bool:
    """Process the folder once. Return True if nothing needs attention."""
    ready = stable_files(args.inbox, args.settle)
    args.state.parent.mkdir(parents=True, exist_ok=True)
    clean = True
    # The lock stops the service and a manual scan from publishing the same file.
    with args.state.with_name(args.state.name + ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state(args.state)
        for path in ready:
            try:
                clean = publish_file(args, client, path, state) and clean
            except (publisher.PublishError, OSError, ValueError, httpx.HTTPError) as error:
                logger.error("Not published, will retry on the next scan: %r: %s", path.name, error)
                clean = False
    return clean


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inbox", type=Path, default=REPO_ROOT / "photos", help="Folder to watch")
    parser.add_argument("--once", action="store_true", help="Scan once now, then exit")
    parser.add_argument("--retry-unknown", action="store_true",
                        help="With --once: republish files whose outcome was unknown")
    parser.add_argument("--interval", type=float, default=5, help="Seconds between scans")
    parser.add_argument("--settle", type=float, default=2, help="Seconds a file must stay unchanged")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "infra" / "cluster.local.json")
    parser.add_argument("--objects-dir", type=Path, default=REPO_ROOT / "origin" / "objects")
    parser.add_argument("--state", type=Path, default=REPO_ROOT / "runtime" / "publisher" / "state.json")
    args = parser.parse_args()
    if args.retry_unknown and not args.once:
        parser.error("--retry-unknown requires --once")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    args.inbox.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=15, trust_env=False) as client:
        if args.once:
            raise SystemExit(0 if scan(args, client) else 1)
        logger.info("Watching %s", args.inbox)
        try:
            while True:
                scan(args, client)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("Stopped")


if __name__ == "__main__":
    main()