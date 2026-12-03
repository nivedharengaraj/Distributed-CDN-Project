"""Tests for M1's origin server, image publisher, and edge launcher."""

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from argparse import Namespace
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
JPEG = b"\xff\xd8\xffdemo-image"


def load_script(*candidates):
    """Import a script by path from the first location that exists."""
    path = next(REPO_ROOT / c for c in candidates if (REPO_ROOT / c).is_file())
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


origin = load_script("origin/origin_server.py", "scripts/origin_server.py")
publisher = load_script("scripts/publish_image.py")


@contextmanager
def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def client():
    with httpx.Client(timeout=5, trust_env=False) as value:
        yield value


# Origin server


@pytest.fixture
def origin_site(tmp_path):
    objects = tmp_path / "objects"
    (objects / "forest").mkdir(parents=True)
    (objects / "forest" / "v1.jpg").write_bytes(JPEG)
    (objects / ".upload.part").write_bytes(b"partial")
    (tmp_path / "secret.txt").write_text("secret")
    with serve(origin.make_handler(objects)) as url:
        yield url


def test_origin_serves_object(origin_site, client):
    response = client.get(f"{origin_site}/objects/forest/v1.jpg")
    assert response.status_code == 200
    assert response.content == JPEG


@pytest.mark.parametrize("path", [
    "/objects/missing.jpg",
    "/objects/",
    "/objects/forest",
    "/objects/.upload.part",
    "/objects/%2e%2e/secret.txt",
    "/objects/..%2fsecret.txt",
    "/secret.txt",
])
def test_origin_refuses_other_paths(origin_site, client, path):
    assert client.get(origin_site + path).status_code == 404


# Publisher


class FakeEdge:
    """A single leader that records publications."""

    def __init__(self):
        self.images = {}
        self.posts = []
        self.role = "leader"
        self.failure = None  # (status, detail)
        self.media = None

    def handler(self):
        edge = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status, body):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/admin/status":
                    self.reply(200, {"role": edge.role, "leader_node_id": "edge-a"})
                elif self.path == "/api/gallery":
                    self.reply(200, {"images": list(edge.images.values())})
                elif self.path.startswith("/media/") and edge.media is not None:
                    self.reply(200, edge.media)
                else:
                    self.reply(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                edge.posts.append(body)
                if edge.failure:
                    status, detail = edge.failure
                    self.reply(status, {"detail": detail})
                    return
                edge.images[body["id"]] = body
                self.reply(200, {"id": body["id"], "version": body["version"],
                                 "revision": len(edge.posts)})

            def log_message(self, *args):
                pass

        return Handler


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(publisher.time, "sleep", lambda seconds: None)
    edge = FakeEdge()
    objects = tmp_path / "objects"
    objects.mkdir()
    image = tmp_path / "photo.jpg"
    image.write_bytes(JPEG)
    with serve(edge.handler()) as edge_url, serve(origin.make_handler(objects)) as origin_url:
        config = tmp_path / "cluster.json"
        config.write_text(json.dumps({
            "nodes": {
                name: {"http_url": edge_url, "raft_address": f"127.0.0.1:{port}"}
                for name, port in (("edge-a", 1), ("edge-b", 2), ("edge-c", 3))
            },
            "origin_base_url": origin_url,
        }))
        args = Namespace(file=image, id="forest", title="Forest",
                         config=config, objects_dir=objects)
        yield edge, args


def test_publish_new_then_replace(setup, client):
    edge, args = setup
    publisher.publish(args, client)
    args.title = None
    args.file.write_bytes(JPEG + b"-new")
    publisher.publish(args, client)

    first, second = edge.posts
    assert (first["version"], first["expected_version"]) == (1, None)
    assert (second["version"], second["expected_version"]) == (2, 1)
    assert second["title"] == "Forest"
    assert second["content_type"] == "image/jpeg"
    assert second["size_bytes"] == len(JPEG + b"-new")
    assert second["sha256"] == hashlib.sha256(JPEG + b"-new").hexdigest()
    assert (args.objects_dir / first["origin_key"]).read_bytes() == JPEG
    assert (args.objects_dir / second["origin_key"]).read_bytes() == JPEG + b"-new"
    assert not list(args.objects_dir.rglob("*.part"))


@pytest.mark.parametrize("change, message", [
    ({"title": None}, "--title"),
    ({"id": "../bad"}, "Invalid ID"),
])
def test_publish_rejects_bad_arguments(setup, client, change, message):
    edge, args = setup
    vars(args).update(change)
    with pytest.raises(publisher.PublishError, match=message):
        publisher.publish(args, client)
    assert not edge.posts


def test_publish_rejects_non_image(setup, client):
    edge, args = setup
    args.file.write_bytes(b"plain text")
    with pytest.raises(publisher.PublishError, match="Unsupported"):
        publisher.publish(args, client)
    assert not edge.posts


def test_publish_requires_leader(setup, client):
    edge, args = setup
    edge.role = "follower"
    with pytest.raises(publisher.PublishError, match="No Raft leader"):
        publisher.publish(args, client)
    assert not edge.posts


def test_unreadable_origin_stops_before_publication(setup, client, tmp_path):
    edge, args = setup
    args.objects_dir = tmp_path / "not-served"
    with pytest.raises(publisher.PublishError, match="not readable"):
        publisher.publish(args, client)
    assert not edge.posts


@pytest.mark.parametrize("failure", [
    (409, "version conflict"),
    (422, "bad input"),
    (503, {"code": "publication_unavailable"}),
])
def test_definite_failures_are_not_retried(setup, client, failure):
    edge, args = setup
    edge.failure = failure
    with pytest.raises(publisher.PublishError):
        publisher.publish(args, client)
    assert len(edge.posts) == 1


@pytest.mark.parametrize("media", [None, b"another publisher's bytes"])
def test_unconfirmed_publication_is_unknown(setup, client, media):
    edge, args = setup
    edge.failure = (503, {"code": "publication_outcome_unknown"})
    edge.media = media
    with pytest.raises(publisher.OutcomeUnknown):
        publisher.publish(args, client)
    assert len(edge.posts) == 1


def test_unknown_outcome_confirmed_by_reading_back(setup, client, capsys):
    edge, args = setup
    edge.failure = (503, {"code": "publication_outcome_unknown"})
    edge.media = JPEG
    publisher.publish(args, client)
    assert "confirmed by reading it back" in capsys.readouterr().out
    assert len(edge.posts) == 1


# Edge launcher

needs_bash = pytest.mark.skipif(os.name == "nt", reason="run_edge.sh targets Linux")


@pytest.fixture
def checkout(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts" / "run_edge.sh", tmp_path / "scripts")
    return tmp_path


def run_edge(checkout, *args):
    env = {key: value for key, value in os.environ.items()
           if key not in ("NODE_ID", "CLUSTER_CONFIG_PATH")}
    return subprocess.run(["bash", str(checkout / "scripts" / "run_edge.sh"), *args],
                          env=env, capture_output=True, text=True, timeout=10)


@needs_bash
@pytest.mark.parametrize("args", [(), ("edge-z",)])
def test_launcher_rejects_node_id(checkout, args):
    result = run_edge(checkout, *args)
    assert result.returncode == 1
    assert "usage" in result.stderr


@needs_bash
def test_launcher_requires_config_and_venv(checkout):
    assert "cluster.local.json" in run_edge(checkout, "edge-a").stderr
    (checkout / "infra").mkdir()
    (checkout / "infra" / "cluster.local.json").write_text("{}")
    assert ".venv/bin/python" in run_edge(checkout, "edge-a").stderr


@needs_bash
def test_launcher_starts_selected_node(checkout):
    (checkout / "infra").mkdir()
    (checkout / "infra" / "cluster.local.json").write_text("{}")
    python = checkout / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    # Stands in for Python so no server is started.
    python.write_text('#!/bin/sh\necho "node=$NODE_ID config=$CLUSTER_CONFIG_PATH"\n')
    python.chmod(0o755)

    result = run_edge(checkout, "edge-b")

    assert result.returncode == 0
    assert "node=edge-b config=infra/cluster.local.json" in result.stdout
    for name in ("cache", "raft", "logs"):
        assert (checkout / "runtime" / "edge-b" / name).is_dir()