"""Tests for the automatic folder publisher."""

import json
import os
from argparse import Namespace

import pytest

if os.name == "nt":
    pytest.skip("watch_publish.py targets Linux", allow_module_level=True)

from tests.test_scripts import JPEG, client, load_script, serve, setup  # noqa: F401

watcher = load_script("scripts/watch_publish.py")


@pytest.fixture
def watch(setup, tmp_path, monkeypatch):  # noqa: F811
    edge, base = setup
    # Use the same publisher module as the watcher, without real delays.
    monkeypatch.setattr(watcher.publisher.time, "sleep", lambda seconds: None)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    args = Namespace(inbox=inbox, settle=0, retry_unknown=False, config=base.config,
                     objects_dir=base.objects_dir, state=tmp_path / "state" / "state.json")

    # Let the fake leader serve the bytes of its current publication.
    original = edge.handler

    def handler():
        class Handler(original()):
            def do_GET(self):
                if self.path.startswith("/media/"):
                    record = edge.images.get(self.path.split("/")[2])
                    if record is None:
                        self.reply(404, {})
                        return
                    self.reply(200, (args.objects_dir / record["origin_key"]).read_bytes())
                else:
                    super().do_GET()

        return Handler

    with serve(handler()) as url:
        config = json.loads(args.config.read_text())
        for node in config["nodes"].values():
            node["http_url"] = url
        args.config.write_text(json.dumps(config))
        yield edge, args


@pytest.mark.parametrize("name, expected", [
    ("My Holiday (1).jpg", "my-holiday-1"),
    ("Järvi & metsä.png", "jarvi-metsa"),
    ("../#?%.jpg", None),
    ("森.jpg", None),
    ("a" * 300 + ".jpg", "a" * 100),
])
def test_ids_are_safe(name, expected):
    image_id = watcher.make_id(name, set())
    assert watcher.publisher.is_safe_image_id(image_id)
    if expected:
        assert image_id == expected


def test_colliding_names_get_distinct_ids():
    assert watcher.make_id("My Photo.jpg", {"my-photo"}).startswith("my-photo-")


def test_publishes_once_then_only_changes(watch, client):  # noqa: F811
    edge, args = watch
    photo = args.inbox / "My Forest.jpg"
    photo.write_bytes(JPEG)
    assert watcher.scan(args, client)
    assert watcher.scan(args, client)
    assert len(edge.posts) == 1
    assert (edge.posts[0]["id"], edge.posts[0]["title"]) == ("my-forest", "My Forest")

    photo.write_bytes(JPEG + b"-changed")
    assert watcher.scan(args, client)
    assert [p["version"] for p in edge.posts] == [1, 2]


def test_lost_state_does_not_republish(watch, client):  # noqa: F811
    edge, args = watch
    (args.inbox / "forest.jpg").write_bytes(JPEG)
    watcher.scan(args, client)
    args.state.unlink()
    assert watcher.scan(args, client)
    assert len(edge.posts) == 1


def test_unknown_outcome_waits_for_manual_retry(watch, client):  # noqa: F811
    edge, args = watch
    (args.inbox / "forest.jpg").write_bytes(JPEG)
    edge.failure = (503, {"code": "publication_outcome_unknown"})
    assert not watcher.scan(args, client)
    edge.failure = None
    assert not watcher.scan(args, client)
    assert len(edge.posts) == 1

    args.retry_unknown = True
    assert watcher.scan(args, client)
    assert len(edge.posts) == 2


def test_failure_is_retried_and_other_files_ignored(watch, client):  # noqa: F811
    edge, args = watch
    (args.inbox / "forest.jpg").write_bytes(JPEG)
    (args.inbox / "fake.jpg").write_bytes(b"not an image")
    (args.inbox / "notes.txt").write_text("ignore")
    (args.inbox / ".hidden.jpg").write_bytes(JPEG)
    edge.role = "follower"
    assert not watcher.scan(args, client)
    assert not edge.posts

    edge.role = "leader"
    watcher.scan(args, client)
    assert [p["id"] for p in edge.posts] == ["forest"]