"""M3 owns the replicated image catalog and publication results."""

from collections.abc import Mapping
from dataclasses import dataclass
from logging import getLogger
from threading import Lock

from pysyncobj import (
    FAIL_REASON,
    SyncObj,
    SyncObjConf,
    SyncObjConsumer,
    SyncObjException,
    _RAFT_STATE,
    replicated,
)

from edge.models import ImageRecord, PublishResponse


logger = getLogger(__name__)
_ROLES = {
    _RAFT_STATE.FOLLOWER: "follower",
    _RAFT_STATE.CANDIDATE: "candidate",
    _RAFT_STATE.LEADER: "leader",
}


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

    def __init__(self, snapshot: CatalogSnapshot | None = None) -> None:
        self._lock = Lock()
        self._records = (
            {} if snapshot is None else {record.id: record.model_copy() for record in snapshot.images}
        )
        self._revision = 0 if snapshot is None else snapshot.revision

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


class _CatalogReplica(SyncObjConsumer):
    def __init__(self, node_id: str) -> None:
        super().__init__()
        self.node_id = node_id
        self.state = CatalogState()

    def _serialize(self) -> CatalogSnapshot:
        # PySyncObj compaction transfers the applied snapshot, without the local lock.
        return self.state.get_snapshot()

    def _deserialize(self, snapshot: CatalogSnapshot) -> None:
        self.state = CatalogState(snapshot)

    @replicated
    def apply_publication(
        self, metadata: dict, expected_version: int | None
    ) -> PublishResponse | str:
        record = ImageRecord.model_validate(metadata)
        try:
            result = self.state.apply_publication(record, expected_version)
        except VersionConflict as conflict:
            logger.info(
                "%s rejected publication %s v%s: %s",
                self.node_id, record.id, record.version, conflict,
            )
            return str(conflict)
        logger.info(
            "%s applied publication %s v%s at revision %s",
            self.node_id, result.id, result.version, result.revision,
        )
        return result


class RaftCatalog(Catalog):
    """One edge's catalog replica, with publication routed to the Raft leader."""

    def __init__(
        self,
        node_id: str,
        raft_addresses: Mapping[str, str],
        *,
        bind_address: str | None = None,
        publication_timeout: float = 5.0,
    ) -> None:
        local_address = raft_addresses[node_id]
        self._node_ids = {address: node for node, address in raft_addresses.items()}
        if len(self._node_ids) != len(raft_addresses):
            raise ValueError("Each node must have a distinct Raft address.")
        self._publication_timeout = publication_timeout
        self._replica = _CatalogReplica(node_id)
        self._raft = SyncObj(
            local_address,
            [address for address in self._node_ids if address != local_address],
            consumers=[self._replica],
            conf=SyncObjConf(
                bindAddress=bind_address,
                commandsWaitLeader=False,
                maxBindRetries=1,
                useFork=False,
                onStateChanged=lambda old, new: logger.info(
                    "%s Raft role changed from %s to %s", node_id, _ROLES[old], _ROLES[new]
                ),
            ),
        )
        try:
            self._raft.waitBinded()
        except SyncObjException:
            self.close()
            raise

    def get_snapshot(self) -> CatalogSnapshot:
        return self._replica.state.get_snapshot()

    def get_for_requested_version(
        self, image_id: str, version: int
    ) -> ImageRecord | None:
        return self._replica.state.get_for_requested_version(image_id, version)

    def publish(self, record: ImageRecord, expected_version: int | None) -> PublishResponse:
        status = self.get_raft_status()
        if not status.ready or status.role != "leader":
            raise PublicationUnavailable("Publication requires a ready Raft leader.")

        try:
            result = self._replica.apply_publication(
                record.model_dump(mode="json"),
                expected_version,
                sync=True,
                timeout=self._publication_timeout,
            )
        except SyncObjException as error:
            if error.errorCode in (FAIL_REASON.QUEUE_FULL, FAIL_REASON.MISSING_LEADER):
                raise PublicationUnavailable("Raft could not accept the publication.") from error
            raise PublicationOutcomeUnknown("Raft did not confirm the publication outcome.") from error

        if isinstance(result, str):
            raise VersionConflict(result)
        return result

    def get_raft_status(self) -> RaftStatus:
        status = self._raft.getStatus()
        leader = status["leader"]
        return RaftStatus(
            ready=self._raft.isReady() and leader is not None,
            role=_ROLES.get(status["state"]),
            leader_node_id=self._node_ids.get(str(leader)) if leader is not None else None,
        )

    def close(self) -> None:
        self._raft.destroy_synchronous()
