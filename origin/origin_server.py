#!/usr/bin/env python3
"""M1: read-only HTTP origin serving <root>/objects/ at /objects/."""

import argparse
import shutil
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent


def make_handler(objects_dir: Path) -> type[BaseHTTPRequestHandler]:
    objects_dir = objects_dir.resolve()

    class OriginHandler(BaseHTTPRequestHandler):
        def find_object(self) -> Path | None:
            parts = unquote(urlsplit(self.path).path).split("/")
            if len(parts) < 3 or parts[:2] != ["", "objects"]:
                return None
            # Rejects "..", empty segments, and hidden files such as partial uploads.
            if any(not p or p.startswith(".") or "\\" in p or "\0" in p for p in parts[2:]):
                return None
            path = objects_dir.joinpath(*parts[2:]).resolve()
            if objects_dir not in path.parents or not path.is_file():
                return None
            return path

        def send_object(self, include_body: bool) -> None:
            path = self.find_object()
            if path is None:
                self.send_error(HTTPStatus.NOT_FOUND, "Object not found")
                return
            with path.open("rb") as source:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(path.stat().st_size))
                self.end_headers()
                if include_body:
                    shutil.copyfileobj(source, self.wfile)

        def do_GET(self) -> None:
            self.send_object(include_body=True)

        def do_HEAD(self) -> None:
            self.send_object(include_body=False)

    return OriginHandler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0", help="Listen address")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--root", type=Path, default=REPO_ROOT / "origin",
                        help="Directory that contains objects/")
    args = parser.parse_args()

    objects_dir = args.root / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)
    with ThreadingHTTPServer((args.host, args.port), make_handler(objects_dir)) as server:
        print(f"Origin serving {objects_dir} on http://{args.host}:{args.port}/objects/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Origin stopped.")


if __name__ == "__main__":
    main()