import pytest

from edge.catalog import CatalogSnapshot, CatalogState, VersionConflict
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
