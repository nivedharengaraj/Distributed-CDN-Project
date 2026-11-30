"""M2 owns local storage, peer and origin lookups, and byte verification."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Literal, Optional
from urllib.parse import quote

import httpx

from edge.models import ImageRecord

if TYPE_CHECKING:
    from edge.config import EdgeConfig

logger = getLogger(__name__)

CacheSource = Literal["local", "peer", "origin"]

# Image IDs become one directory name in the cache, so allow only a
# conservative character set and reject "." and "..".
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CHUNK_SIZE = 64 * 1024
DEFAULT_TIMEOUT = httpx.Timeout(5.0, connect=1.0)


@dataclass(frozen=True)
class ResolvedImage:
    """A verified local file and the source used to resolve the request."""

    path: Path
    source: CacheSource
    # Node ID of the peer that supplied the bytes, for logs and debug headers.
    peer_id: Optional[str] = None


class _VerificationFailed(Exception):
    """Received bytes do not match the record's size or SHA-256."""


def is_safe_image_id(image_id: str) -> bool:
    """Return whether an image ID can be used as a cache directory name."""
    return bool(_SAFE_ID.match(image_id)) and image_id not in (".", "..")


def is_safe_origin_key(origin_key: str) -> bool:
    """Return whether an origin key is a plain relative path under objects/."""
    if not origin_key or origin_key.startswith("/") or "\\" in origin_key:
        return False
    parts = origin_key.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def sha256_file(path: Path) -> str:
    """Return the hexadecimal SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ImageCache:
    """Interface for public image resolution and cache-only peer requests.

    Cache layout: ``<cache_dir>/<image id>/v<version>``. A file appears at that
    path only after its bytes matched the record's size and SHA-256, and it is
    moved into place atomically, so readers never see a partial file.
    """

    def __init__(
        self,
        node_id: str,
        cache_dir: Path,
        peer_urls: Mapping[str, str],
        origin_base_url: str,
        *,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.node_id = node_id
        self.cache_dir = Path(cache_dir)
        # Query peers in a stable order and never query this node itself.
        self.peer_urls = {
            peer_id: url.rstrip("/")
            for peer_id, url in sorted(peer_urls.items())
            if peer_id != node_id
        }
        self.origin_base_url = origin_base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._owns_client = client is None
        self._locks: dict[tuple[str, int], Lock] = {}
        self._locks_guard = Lock()
        self._stats_guard = Lock()
        self.stats = {
            "local_hits": 0,
            "peer_fetches": 0,
            "origin_fetches": 0,
            "verification_failures": 0,
            "source_errors": 0,
            "misses": 0,
            # Every outbound request, including 404s and failures.
            "peer_requests": 0,
            "origin_requests": 0,
        }
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_config(cls, config: EdgeConfig, **kwargs) -> ImageCache:
        """Build the cache for one edge from the cluster configuration."""
        peers = {node_id: node.http_url for node_id, node in config.cluster.nodes.items()}
        return cls(
            config.node_id,
            config.cache_dir,
            peers,
            config.cluster.origin_base_url,
            **kwargs,
        )

    def ready(self) -> bool:
        """Return whether the cache directory exists and is writable."""
        return self.cache_dir.is_dir() and os.access(self.cache_dir, os.W_OK | os.X_OK)

    def stats_snapshot(self) -> dict[str, int]:
        """Return a consistent copy of this process's cache counters."""
        with self._stats_guard:
            return dict(self.stats)

    def close(self) -> None:
        """Close the HTTP client if this cache created it."""
        if self._owns_client:
            self._client.close()

    # Public interface agreed in docs/2-implementation.md.

    def resolve(self, record: ImageRecord) -> Optional[ResolvedImage]:
        """Try the local cache, each peer, and then the origin."""
        # Verify received bytes before storing them. Return a miss if all
        # sources fail to supply a valid copy.
        if not is_safe_image_id(record.id) or not is_safe_origin_key(record.origin_key):
            logger.warning("Refusing unsafe image ID or origin key for %r", record.id)
            return None

        with self._lock_for(record.id, record.version):
            local = self._verified_local(record)
            if local is not None:
                self._count("local_hits")
                return ResolvedImage(local, "local")

            image_path = quote(record.id, safe="")
            for peer_id, base_url in self.peer_urls.items():
                url = f"{base_url}/internal/media/{image_path}/v{record.version}"
                self._count("peer_requests")
                path = self._fetch_and_store(record, url, f"peer {peer_id}")
                if path is not None:
                    self._count("peer_fetches")
                    return ResolvedImage(path, "peer", peer_id)

            origin_url = f"{self.origin_base_url}/objects/{quote(record.origin_key, safe='/')}"
            self._count("origin_requests")
            path = self._fetch_and_store(record, origin_url, "origin")
            if path is not None:
                self._count("origin_fetches")
                return ResolvedImage(path, "origin")

        self._count("misses")
        logger.warning("No source supplied valid bytes for %s v%d", record.id, record.version)
        return None

    def get_local_only(self, image_id: str, version: int) -> Optional[Path]:
        """Return a verified local copy of this exact version or a miss."""
        # Peer requests make zero outbound calls.
        if not is_safe_image_id(image_id) or version <= 0:
            return None
        path = self._entry_path(image_id, version)
        return path if path.is_file() else None

    # Internal helpers.

    def _entry_path(self, image_id: str, version: int) -> Path:
        return self.cache_dir / image_id / f"v{version}"

    def _lock_for(self, image_id: str, version: int) -> Lock:
        # One lock per exact version, so concurrent misses fetch only once.
        with self._locks_guard:
            return self._locks.setdefault((image_id, version), Lock())

    def _count(self, name: str) -> None:
        with self._stats_guard:
            self.stats[name] += 1

    def _verified_local(self, record: ImageRecord) -> Optional[Path]:
        """Return the cached file if it still matches the record."""
        path = self._entry_path(record.id, record.version)
        if not path.is_file():
            return None
        try:
            if path.stat().st_size == record.size_bytes and sha256_file(path) == record.sha256.lower():
                return path
        except OSError as error:
            logger.warning("Could not read cache entry %s: %s", path, error)
            return None
        # The entry no longer matches the catalog record, so discard it and
        # resolve the bytes again.
        self._count("verification_failures")
        logger.warning("Discarding cache entry %s that fails verification", path)
        path.unlink(missing_ok=True)
        return None

    def _fetch_and_store(self, record: ImageRecord, url: str, source: str) -> Optional[Path]:
        """Download bytes, verify them, and store them atomically."""
        target = self._entry_path(record.id, record.version)
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(dir=target.parent, prefix=f".v{record.version}-", suffix=".part")
        temp_path = Path(temp_name)
        try:
            with os.fdopen(handle, "wb") as temp_file:
                with self._client.stream("GET", url) as response:
                    if response.status_code == 404:
                        logger.info("%s does not have %s v%d", source, record.id, record.version)
                        return None
                    if response.status_code != 200:
                        self._count("source_errors")
                        logger.warning("%s returned HTTP %d for %s", source, response.status_code, url)
                        return None
                    self._receive_verified(record, response, temp_file, source)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, target)
            logger.info("Stored %s v%d from %s", record.id, record.version, source)
            return target
        except _VerificationFailed as error:
            self._count("verification_failures")
            logger.warning("Rejected bytes for %s v%d from %s: %s", record.id, record.version, source, error)
            return None
        except (httpx.HTTPError, OSError) as error:
            self._count("source_errors")
            logger.warning("Could not fetch %s from %s: %s", url, source, error)
            return None
        finally:
            temp_path.unlink(missing_ok=True)

    def _receive_verified(self, record: ImageRecord, response: httpx.Response, temp_file, source: str) -> None:
        """Write the response body while checking its size and digest."""
        digest = hashlib.sha256()
        received = 0
        for chunk in response.iter_bytes(_CHUNK_SIZE):
            received += len(chunk)
            if received > record.size_bytes:
                raise _VerificationFailed(f"more than the expected {record.size_bytes} bytes")
            digest.update(chunk)
            temp_file.write(chunk)
        if received != record.size_bytes:
            raise _VerificationFailed(f"received {received} bytes, expected {record.size_bytes}")
        actual = digest.hexdigest()
        if actual != record.sha256.lower():
            raise _VerificationFailed(f"SHA-256 {actual}, expected {record.sha256.lower()}")
