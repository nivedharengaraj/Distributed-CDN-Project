"""M4 owns API wiring checks and the eventual three-edge integration tests."""

from contextlib import ExitStack
from json import dumps
from socket import socket
from time import monotonic, sleep

from fastapi.testclient import TestClient

from edge.catalog import PublicationOutcomeUnknown
from edge.main import app, create_app


def test_scaffold_registers_cdn_routes():
    # Exercise the app import and verify that FastAPI registers the agreed API.
    assert set(app.openapi()["paths"]) == {
        "/",
        "/api/gallery",
        "/media/{id}/v{version}",
        "/internal/media/{id}/v{version}",
        "/internal/status",
        "/admin/status",
        "/admin/publish",
        "/admin",
        "/admin/metrics",
        "/admin/overview",
    }


def wait_for(check, failure: str) -> None:
    deadline = monotonic() + 15
    while monotonic() < deadline:
        if check():
            return
        sleep(0.05)
    raise AssertionError(failure)


def test_http_publication_reaches_all_three_catalogs(tmp_path, monkeypatch):
    nodes = {}
    with ExitStack() as reservations:
        for node_id in ("edge-a", "edge-b", "edge-c"):
            listener = reservations.enter_context(socket())
            listener.bind(("127.0.0.1", 0))
            nodes[node_id] = {
                "http_url": "http://127.0.0.1:8000",
                "raft_address": f"127.0.0.1:{listener.getsockname()[1]}",
            }

    config = tmp_path / "cluster.json"
    config.write_text(
        dumps({"nodes": nodes, "origin_base_url": "http://127.0.0.1:9000"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLUSTER_CONFIG_PATH", str(config))
    monkeypatch.delenv("RAFT_BIND_ADDRESS", raising=False)

    with ExitStack() as stack:
        clients = {}
        app_instances = {}
        for node_id in nodes:
            monkeypatch.setenv("NODE_ID", node_id)
            # This existing test publishes metadata fixtures without staged
            # objects. Real default-cache delivery is tested separately.
            instance = create_app(cache_factory=None)
            app_instances[node_id] = instance
            clients[node_id] = stack.enter_context(TestClient(instance))

        def agreed_leader() -> str | None:
            statuses = [client.get("/admin/status").json() for client in clients.values()]
            leaders = [entry["node_id"] for entry in statuses if entry["role"] == "leader"]
            if len(leaders) == 1 and all(entry["leader_node_id"] == leaders[0] for entry in statuses):
                return leaders[0]
            return None

        wait_for(agreed_leader, "The HTTP status routes never reported an agreed leader.")
        leader_id = agreed_leader()
        leader = clients[leader_id]
        follower = next(client for node_id, client in clients.items() if node_id != leader_id)
        payload = {
            "id": "forest",
            "title": "Forest",
            "version": 1,
            "content_type": "image/jpeg",
            "size_bytes": 100,
            "sha256": "a" * 64,
            "origin_key": f"forest/v1-{'a' * 64}.jpg",
        }
        assert leader.post("/admin/publish", json=payload).status_code == 422
        payload["expected_version"] = None
        unavailable = follower.post("/admin/publish", json=payload)
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["code"] == "publication_unavailable"

        for version, expected in ((1, None), (2, 1)):
            payload.update(
                version=version,
                expected_version=expected,
                origin_key=f"forest/v{version}-{'a' * 64}.jpg",
            )
            response = leader.post("/admin/publish", json=payload)
            assert response.status_code == 200
            assert response.json() == {"id": "forest", "version": version, "revision": version}
            wait_for(
                lambda: all(
                    client.get("/api/gallery").json() == {
                        "node_id": node_id,
                        "revision": version,
                        "images": [{
                            "id": "forest",
                            "title": "Forest",
                            "version": version,
                            "url": f"/media/forest/v{version}",
                        }],
                    }
                    for node_id, client in clients.items()
                ),
                f"Gallery responses did not converge on version {version}.",
            )

        assert leader.post("/admin/publish", json=payload).status_code == 409
        for node_id, client in clients.items():
            assert client.get("/internal/status").json() == {
                "node_id": node_id, "ready": True, "revision": 2,
            }
            assert client.get("/media/forest/v1").status_code == 404
            assert client.get("/media/forest/v2").status_code == 503

        def unknown_outcome(*args):
            raise PublicationOutcomeUnknown("Raft did not confirm the outcome.")

        monkeypatch.setattr(app_instances[leader_id].state.catalog, "publish", unknown_outcome)
        unknown = leader.post("/admin/publish", json=payload)
        assert unknown.status_code == 503
        assert unknown.json()["detail"]["code"] == "publication_outcome_unknown"
