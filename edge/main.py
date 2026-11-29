"""M4 owns the FastAPI routes and wiring between the edge components."""

from contextlib import asynccontextmanager
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, HTTPException, Path, Request, status

from edge.catalog import (
    Catalog,
    PublicationOutcomeUnknown,
    PublicationUnavailable,
    RaftCatalog,
    VersionConflict,
)
from edge.config import load_config
from edge.models import (
    AdminStatusResponse,
    GalleryImage,
    GalleryResponse,
    ImageRecord,
    InternalStatusResponse,
    PublishRequest,
    PublishResponse,
)

router = APIRouter()
ImageVersion = Annotated[int, Path(gt=0)]


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = load_config()
        addresses = {node_id: node.raft_address for node_id, node in config.cluster.nodes.items()}
        catalog = RaftCatalog(config.node_id, addresses, bind_address=config.raft_bind_address)
        app.state.node_id = config.node_id
        app.state.catalog = catalog
        try:
            yield
        finally:
            catalog.close()

    app = FastAPI(title="Distributed CDN", lifespan=lifespan)
    app.include_router(router)
    return app


@router.get("/")
def gallery_page():
    """Return the gallery shell from frontend/index.html."""
    raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED)


@router.get("/api/gallery", response_model=GalleryResponse)
def gallery(request: Request) -> GalleryResponse:
    """Build a gallery response from one local catalog snapshot."""
    snapshot = request.app.state.catalog.get_snapshot()
    return GalleryResponse(
        node_id=request.app.state.node_id,
        revision=snapshot.revision,
        images=[
            GalleryImage(
                id=record.id,
                title=record.title,
                version=record.version,
                url=f"/media/{quote(record.id, safe='')}/v{record.version}",
            )
            for record in snapshot.images
        ],
    )


@router.get("/media/{id}/v{version}")
def media(id: str, version: ImageVersion, request: Request):
    """Check the exact version against the catalog before resolving bytes."""
    if request.app.state.catalog.get_for_requested_version(id, version) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image version not found")
    # The byte resolver will use the catalog record when the cache is integrated.
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Image bytes unavailable")


@router.get("/internal/media/{id}/v{version}")
def peer_media(id: str, version: ImageVersion):
    """Serve a local cache entry directly or return a cache miss."""
    raise HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED)


@router.get("/internal/status", response_model=InternalStatusResponse)
def peer_status(request: Request) -> InternalStatusResponse:
    """Report local readiness and the applied catalog revision."""
    catalog: Catalog = request.app.state.catalog
    return InternalStatusResponse(
        node_id=request.app.state.node_id,
        ready=catalog.get_raft_status().ready,
        revision=catalog.get_snapshot().revision,
    )


@router.get("/admin/status", response_model=AdminStatusResponse)
def admin_status(request: Request) -> AdminStatusResponse:
    """Report the local Raft role and leader ID for publisher routing."""
    catalog: Catalog = request.app.state.catalog
    raft = catalog.get_raft_status()
    return AdminStatusResponse(
        node_id=request.app.state.node_id,
        revision=catalog.get_snapshot().revision,
        role=raft.role,
        leader_node_id=raft.leader_node_id,
    )


@router.post("/admin/publish", response_model=PublishResponse)
def publish(publication: PublishRequest, request: Request) -> PublishResponse:
    """Submit a metadata change and confirm its applied result."""
    catalog: Catalog = request.app.state.catalog
    record = ImageRecord.model_validate(publication.model_dump(exclude={"expected_version"}))
    try:
        return catalog.publish(record, publication.expected_version)
    except VersionConflict as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except PublicationUnavailable as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "publication_unavailable", "message": str(error)},
        ) from error
    except PublicationOutcomeUnknown as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "publication_outcome_unknown", "message": str(error)},
        ) from error


app = create_app()
