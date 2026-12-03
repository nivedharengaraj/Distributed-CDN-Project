#!/usr/bin/env python3
"""M1: stage an image at the origin and publish its metadata through the Raft leader.

Run on the origin host. Exit status: 0 published, 1 not published, 3 outcome unknown.
"""

import argparse
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from edge.cache import is_safe_image_id  # noqa: E402
from edge.config import ClusterConfig  # noqa: E402
from edge.models import PublishRequest  # noqa: E402


class PublishError(Exception):
    """The image was not published."""


class OutcomeUnknown(Exception):
    """The publication may or may not have been applied."""


def detect_type(data: bytes) -> tuple[str, str]:
    """Return (content type, extension) from the file's leading bytes."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    raise PublishError("Unsupported file: expected a JPEG, PNG, GIF, or WebP image.")


def find_leader(client: httpx.Client, cluster: ClusterConfig) -> str:
    """Ask each edge for its status and return the leader's HTTP URL."""
    seen = []
    for node_id, node in cluster.nodes.items():
        url = node.http_url.rstrip("/")
        try:
            response = client.get(f"{url}/admin/status")
            response.raise_for_status()
            status = response.json()
        except (httpx.HTTPError, ValueError) as error:
            seen.append(f"{node_id}: {error}")
            continue
        # Only trust a node that says it is the leader itself.
        if status.get("role") == "leader" and status.get("leader_node_id") == node_id:
            return url
        seen.append(f"{node_id}: {status.get('role')}")
    raise PublishError("No Raft leader found. " + "; ".join(seen))


def current_entry(client: httpx.Client, leader: str, image_id: str) -> dict | None:
    response = client.get(f"{leader}/api/gallery")
    response.raise_for_status()
    return next((i for i in response.json()["images"] if i["id"] == image_id), None)


def stage(objects_dir: Path, origin_key: str, data: bytes) -> None:
    """Write the object under a temporary name, then move it into place."""
    target = objects_dir / origin_key
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".", suffix=".part")
    try:
        with os.fdopen(handle, "wb") as temp_file:
            temp_file.write(data)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, target)
    finally:
        Path(temp_name).unlink(missing_ok=True)


def confirm_readable(client: httpx.Client, origin_url: str, origin_key: str, sha256: str) -> None:
    url = f"{origin_url.rstrip('/')}/objects/{quote(origin_key, safe='/')}"
    try:
        response = client.get(url)
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise PublishError(f"Staged object is not readable from the origin: {error}") from error
    if hashlib.sha256(response.content).hexdigest() != sha256:
        raise PublishError(f"Origin returned different bytes for {url}.")


def was_applied(client: httpx.Client, leader: str, publication: PublishRequest) -> bool:
    """Look for the exact proposed bytes on the leader. False means still unknown."""
    url = f"{leader}/media/{quote(publication.id, safe='')}/v{publication.version}"
    for _ in range(5):
        try:
            response = client.get(url)
            if response.status_code == 200:
                return hashlib.sha256(response.content).hexdigest() == publication.sha256
        except httpx.HTTPError:
            pass
        time.sleep(1)
    return False


def submit(client: httpx.Client, leader: str, publication: PublishRequest) -> dict | None:
    """Return the publish response, or None if confirmed only by reading it back."""
    try:
        response = client.post(f"{leader}/admin/publish", json=publication.model_dump(mode="json"))
    except (httpx.ConnectError, httpx.ConnectTimeout) as error:
        raise PublishError(f"Could not connect to the leader: {error}") from error
    except httpx.HTTPError as error:
        reason = str(error) or type(error).__name__
    else:
        if response.status_code == 200:
            return response.json()
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = response.text
        code = detail.get("code") if isinstance(detail, dict) else None
        if response.status_code in (409, 422) or code == "publication_unavailable":
            raise PublishError(f"HTTP {response.status_code}: {detail}")
        reason = f"HTTP {response.status_code}: {detail}"

    if was_applied(client, leader, publication):
        return None
    raise OutcomeUnknown(reason)


def publish(args: argparse.Namespace, client: httpx.Client) -> None:
    cluster = ClusterConfig.model_validate_json(args.config.read_text(encoding="utf-8"))
    if not is_safe_image_id(args.id):
        raise PublishError("Invalid ID: use letters, digits, '.', '_' and '-'.")
    data = args.file.read_bytes()
    content_type, extension = detect_type(data)
    sha256 = hashlib.sha256(data).hexdigest()

    leader = find_leader(client, cluster)
    current = current_entry(client, leader, args.id)
    expected = current["version"] if current else None
    version = (expected or 0) + 1
    title = args.title or (current["title"] if current else None)
    if not title:
        raise PublishError("--title is required for a new image.")

    publication = PublishRequest(
        id=args.id, title=title, version=version, expected_version=expected,
        content_type=content_type, size_bytes=len(data), sha256=sha256,
        origin_key=f"{args.id}/v{version}-{sha256}{extension}",
    )
    stage(args.objects_dir, publication.origin_key, data)
    confirm_readable(client, cluster.origin_base_url, publication.origin_key, sha256)
    print(f"Staged {publication.origin_key}")

    result = submit(client, leader, publication)
    revision = f"revision {result['revision']}" if result else "confirmed by reading it back"
    print(f"Published {args.id} v{version} via {leader} ({revision})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="Image file to publish")
    parser.add_argument("--id", required=True, help="Stable image ID, e.g. forest")
    parser.add_argument("--title", help="Required for a new image; kept on replacement if omitted")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "infra" / "cluster.local.json")
    parser.add_argument("--objects-dir", type=Path, default=REPO_ROOT / "origin" / "objects",
                        help="Directory the origin server serves as /objects/")
    args = parser.parse_args()

    try:
        with httpx.Client(timeout=15, trust_env=False) as client:
            publish(args, client)
    except OutcomeUnknown as error:
        print(f"OUTCOME UNKNOWN: {error}\nCheck the gallery before publishing again.", file=sys.stderr)
        raise SystemExit(3)
    except (PublishError, OSError, ValueError, httpx.HTTPError) as error:
        print(f"Not published: {error}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()