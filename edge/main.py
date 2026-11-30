"""M4 owns the FastAPI routes and wiring between the edge components."""

from contextlib import asynccontextmanager
from collections.abc import Callable
from logging import getLogger
from pathlib import Path as FilePath
from time import perf_counter
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, HTTPException, Path, Request, status
from fastapi.responses import FileResponse, Response

from edge.cache import ImageCache

from edge.catalog import (
    Catalog,
    PublicationOutcomeUnknown,
    PublicationUnavailable,
    RaftCatalog,
    VersionConflict,
)
from edge.config import EdgeConfig, load_config
from edge.metrics import Metrics, RequestMetricsMiddleware, SOURCES
from edge.monitoring import collect_overview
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
FRONTEND = FilePath(__file__).resolve().parent.parent / "frontend"
logger = getLogger(__name__)


def _create_catalog(config: EdgeConfig) -> RaftCatalog:
    addresses = {node_id: node.raft_address for node_id, node in config.cluster.nodes.items()}
    return RaftCatalog(config.node_id, addresses, bind_address=config.raft_bind_address)


def _create_cache(config: EdgeConfig) -> ImageCache | None:
    """Use M2's published adapter when present; preserve the earlier stub baseline."""
    factory = getattr(ImageCache, "from_config", None)
    return factory(config) if factory is not None else None


def create_app(
    *,
    config_loader: Callable[[], EdgeConfig] = load_config,
    catalog_factory: Callable[[EdgeConfig], Catalog] = _create_catalog,
    cache_factory: Callable[[EdgeConfig], ImageCache | None] | None = _create_cache,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        config = config_loader()
        catalog = catalog_factory(config)
        app.state.config = config
        app.state.node_id = config.node_id
        app.state.catalog = catalog
        app.state.metrics = Metrics()
        app.state.cache = None
        try:
            # M2 owns construction and retrieval. Explicit None disables the
            # cache for metadata-only tests; the default uses from_config.
            app.state.cache = cache_factory(config) if cache_factory else None
            logger.info("node=%s cache_integrated=%s", config.node_id, app.state.cache is not None)
            yield
        finally:
            try:
                close_cache = getattr(app.state.cache, "close", None)
                if close_cache is not None:
                    close_cache()
            finally:
                close = getattr(catalog, "close", None)
                if close is not None:
                    close()

    app = FastAPI(title="Distributed CDN", lifespan=lifespan)
    app.state.metrics = Metrics()
    app.add_middleware(RequestMetricsMiddleware)
    app.include_router(router)
    return app


@router.get("/", response_class=FileResponse)
def gallery_page():
    """Return the gallery shell from frontend/index.html."""
    return FileResponse(FRONTEND / "index.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@router.get("/admin", response_class=FileResponse)
def admin_page():
    """Inspection UI, accessed directly on an edge rather than the public proxy."""
    return FileResponse(FRONTEND / "admin.html", media_type="text/html", headers={"Cache-Control": "no-store"})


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
    record = request.app.state.catalog.get_for_requested_version(id, version)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image version not found")
    cache = request.app.state.cache
    try:
        started = perf_counter()
        resolved = cache.resolve(record) if cache is not None else None
        if resolved is not None and resolved.source in SOURCES and resolved.path.is_file():
            request.app.state.metrics.observe_resolution(resolved.source, (perf_counter() - started) * 1000)
            # Read inside this error boundary, before sending success headers.
            # The image-only prototype buffers one response body in memory.
            content = resolved.path.read_bytes()
            return Response(
                content, media_type=record.content_type,
                headers={"X-Node-ID": request.app.state.node_id, "X-Cache-Source": resolved.source,
                         "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
    except (NotImplementedError, OSError):
        logger.warning("node=%s image=%s version=%s cache unavailable", request.app.state.node_id, id, version)
    raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Image bytes unavailable")


@router.get("/internal/media/{id}/v{version}")
def peer_media(id: str, version: ImageVersion, request: Request):
    """Serve a local cache entry directly or return a cache miss."""
    cache = request.app.state.cache
    try:
        path = cache.get_local_only(id, version) if cache is not None else None
        if path is not None and path.is_file():
            # Historical verified cache entries remain available to peers even
            # after this node's current catalog pointer advances.
            content = path.read_bytes()
            return Response(content, media_type="application/octet-stream", headers={
                "X-Node-ID": request.app.state.node_id, "X-Cache-Source": "local",
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            })
    except (NotImplementedError, OSError):
        logger.warning("node=%s image=%s version=%s local cache unavailable", request.app.state.node_id, id, version)
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Image not cached")


def _probe_cache(cache):
    """Ask M2's cache for readiness and counters; doubles without them report None."""
    ready = stats = None
    if cache is not None:
        try:
            ready = cache.ready()
        except (AttributeError, NotImplementedError, OSError):
            pass
        try:
            stats = cache.stats_snapshot()
        except (AttributeError, NotImplementedError):
            pass
    return ready, stats


@router.get("/admin/metrics")
def admin_metrics(request: Request) -> dict:
    """Process counters; successful source resolutions are not origin attempts."""
    cache = request.app.state.cache
    ready, stats = _probe_cache(cache)
    return request.app.state.metrics.snapshot(request.app.state.node_id, cache is not None, ready, stats)


@router.get("/admin/overview")
async def admin_overview(request: Request) -> dict:
    """Aggregate only observed data, with independent failures for each peer."""
    local = {
        "node_id": request.app.state.node_id, "available": True,
        "internal": peer_status(request).model_dump(),
        "admin": admin_status(request).model_dump(),
        "metrics": admin_metrics(request), "error": None,
    }
    return await collect_overview(request.app.state.config, local)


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
