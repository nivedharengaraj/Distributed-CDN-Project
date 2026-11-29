"""M3 owns the replicated image catalog and publication results."""

from dataclasses import dataclass
from threading import Lock

from edge.models import ImageRecord, PublishResponse


@dataclass(frozen=True)
class CatalogSnapshot:
    """Current records and revision read together from one local replica."""

    revision: int
    images: tuple[ImageRecord, ...]


@dataclass(frozen=True)
class RaftStatus:
    """Local readiness and leader information exposed to route handlers."""

    ready: bool
    role: str | None
    leader_node_id: str | None


class VersionConflict(Exception):
    """The requested change conflicts with the version at application time."""


class PublicationUnavailable(Exception):
    """The edge could determine that it could not submit the publication."""


class PublicationOutcomeUnknown(Exception):
    """The edge could not confirm the outcome after attempting publication."""


class CatalogState:
    """Locally applied metadata and deterministic publication rules."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._records: dict[str, ImageRecord] = {}
        self._revision = 0

    def get_snapshot(self) -> CatalogSnapshot:
        with self._lock:
            return CatalogSnapshot(
                revision=self._revision,
                images=tuple(record.model_copy() for record in self._records.values()),
            )

    def get_for_requested_version(
        self, image_id: str, version: int
    ) -> ImageRecord | None:
        with self._lock:
            record = self._records.get(image_id)
            if record is None or record.version != version:
                return None
            return record.model_copy()

    def apply_publication(
        self, record: ImageRecord, expected_version: int | None
    ) -> PublishResponse:
        with self._lock:
            current = self._records.get(record.id)
            if current is None:
                if expected_version is not None or record.version != 1:
                    raise VersionConflict("New images require version 1 and no expected version.")
            elif expected_version != current.version or record.version != current.version + 1:
                raise VersionConflict(
                    f"Expected version {current.version} and replacement version {current.version + 1}."
                )

            self._records[record.id] = record.model_copy()
            self._revision += 1
            return PublishResponse(id=record.id, version=record.version, revision=self._revision)


class Catalog:
    """Interface for local reads and replicated metadata changes."""

    def get_snapshot(self) -> CatalogSnapshot:
        """Capture the current image records and revision in one read."""
        raise NotImplementedError

    def get_for_requested_version(
        self, image_id: str, version: int
    ) -> ImageRecord | None:
        """Return the record if the requested version is current locally."""
        raise NotImplementedError

    def publish(
        self, record: ImageRecord, expected_version: int | None
    ) -> PublishResponse:
        """Return applied success or raise the corresponding publication error."""
        # Check the expected version at application time and increment the
        # catalog revision only for successful changes.
        raise NotImplementedError

    def get_raft_status(self) -> RaftStatus:
        """Provide readiness and leader information from the Raft participant."""
        raise NotImplementedError
