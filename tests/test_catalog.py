from contextlib import ExitStack
from socket import socket
from time import monotonic, sleep

import pytest

from edge.catalog import (
    CatalogSnapshot,
    CatalogState,
    PublicationUnavailable,
    RaftCatalog,
    VersionConflict,
)
from edge.models import ImageRecord, PublishResponse


def make_record(version: int, image_id: str = "forest", digest: str = "a" * 64) -> ImageRecord:
    return ImageRecord(
        id=image_id,
        title=image_id.title(),
        version=version,
        content_type="image/jpeg",
        size_bytes=100,
        sha256=digest,
        origin_key=f"{image_id}/v{version}-{digest}.jpg",
    )


def test_create_replace_and_reject_stale_publication() -> None:
    state = CatalogState()
    first = make_record(1)
    second = make_record(2)

    assert state.get_snapshot() == CatalogSnapshot(revision=0, images=())
    assert state.apply_publication(first, None) == PublishResponse(
        id="forest", version=1, revision=1
    )
    snapshot = state.get_snapshot()
    assert snapshot == CatalogSnapshot(revision=1, images=(first,))

    assert state.apply_publication(second, 1) == PublishResponse(
        id="forest", version=2, revision=2
    )
    with pytest.raises(VersionConflict):
        state.apply_publication(make_record(2, digest="b" * 64), 1)

    assert state.get_snapshot() == CatalogSnapshot(revision=2, images=(second,))
    assert snapshot == CatalogSnapshot(revision=1, images=(first,))
    assert state.get_for_requested_version("forest", 2) == second
    assert state.get_for_requested_version("forest", 1) is None
    assert state.get_for_requested_version("missing", 2) is None


@pytest.mark.parametrize(("version", "expected_version"), [(2, None), (1, 1)])
def test_invalid_creation_leaves_catalog_empty(
    version: int, expected_version: int | None
) -> None:
    state = CatalogState()
    with pytest.raises(VersionConflict):
        state.apply_publication(make_record(version), expected_version)
    assert state.get_snapshot() == CatalogSnapshot(revision=0, images=())


@pytest.mark.parametrize(("version", "expected_version"), [(1, 1), (3, 1), (2, None)])
def test_invalid_replacement_preserves_record_and_revision(
    version: int, expected_version: int | None
) -> None:
    state = CatalogState()
    first = make_record(1)
    state.apply_publication(first, None)

    with pytest.raises(VersionConflict):
        state.apply_publication(make_record(version), expected_version)

    assert state.get_snapshot() == CatalogSnapshot(revision=1, images=(first,))


def test_revision_is_shared_and_records_are_isolated_from_callers() -> None:
    state = CatalogState()
    first = make_record(1)
    state.apply_publication(first, None)
    state.apply_publication(make_record(1, image_id="lake"), None)

    first.title = "Changed input"
    snapshot = state.get_snapshot()
    snapshot.images[0].title = "Changed snapshot"
    record = state.get_for_requested_version("forest", 1)
    assert record is not None
    record.title = "Changed lookup"

    assert state.get_snapshot() == CatalogSnapshot(
        revision=2, images=(make_record(1), make_record(1, image_id="lake"))
    )


def wait_for(check, message: str) -> None:
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if check():
            return
        sleep(0.05)
    pytest.fail(message)


def test_publication_is_applied_on_all_three_raft_peers() -> None:
    node_ids = ("edge-a", "edge-b", "edge-c")
    with ExitStack() as sockets:
        addresses = {}
        for node_id in node_ids:
            listener = sockets.enter_context(socket())
            listener.bind(("127.0.0.1", 0))
            addresses[node_id] = f"127.0.0.1:{listener.getsockname()[1]}"

    with ExitStack() as cluster:
        catalogs = {}
        for node_id in node_ids:
            catalog = RaftCatalog(node_id, addresses)
            cluster.callback(catalog.close)
            catalogs[node_id] = catalog

        def leader_ids() -> list[str]:
            statuses = {node_id: peer.get_raft_status() for node_id, peer in catalogs.items()}
            leaders = [node_id for node_id, status in statuses.items() if status.role == "leader"]
            if len(leaders) == 1 and all(
                status.ready and status.leader_node_id == leaders[0] for status in statuses.values()
            ):
                return leaders
            return []

        wait_for(leader_ids, "The three Raft peers did not agree on a ready leader.")
        leader_id = leader_ids()[0]
        leader = catalogs[leader_id]
        follower = next(peer for node_id, peer in catalogs.items() if node_id != leader_id)
        with pytest.raises(PublicationUnavailable):
            follower.publish(make_record(1), None)

        for version, expected in ((1, None), (2, 1)):
            record = make_record(version)
            assert leader.publish(record, expected) == PublishResponse(
                id="forest", version=version, revision=version
            )
            snapshot = CatalogSnapshot(revision=version, images=(record,))
            wait_for(
                lambda: all(peer.get_snapshot() == snapshot for peer in catalogs.values()),
                f"Not all Raft peers applied version {version}.",
            )

        with pytest.raises(VersionConflict):
            leader.publish(make_record(2, digest="b" * 64), 1)
        other = make_record(1, image_id="lake")
        assert leader.publish(other, None) == PublishResponse(id="lake", version=1, revision=3)
        final = CatalogSnapshot(revision=3, images=(make_record(2), other))
        wait_for(
            lambda: all(peer.get_snapshot() == final for peer in catalogs.values()),
            "Raft peers diverged or stopped applying publications after the conflict.",
        )
